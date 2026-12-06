#!/usr/bin/env python3
"""Isolated regression test for process-scoped mailbox isolation (API & SSE).

Spins up:
  - Isolated PostgreSQL (project ferrum_isolation, docker-compose.lease.yml)
  - imap-bench-server
  - app-A (acct-a@postern.local, HTTP 127.0.0.1:19601)
  - app-B (acct-b@postern.local, HTTP 127.0.0.1:19602)
sharing the same PostgreSQL DB and LISTEN/NOTIFY channel.

Verifies:
  1. GET /api/v1/messages on app-A returns only A's emails (and ignores ?mailbox_id / X-Mailbox-Id).
  2. Open SSE stream on app-A: deliver email to B, confirm B processes & receives it via B's SSE
     and API, then deliver control email to A and confirm A's same open SSE stream receives A's
     control email with zero leakage of B's subject, sender, ID, or resync.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "docker-compose.lease.yml"
COMPOSE_PROJECT = "ferrum_isolation"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19643
IMAP_HTTP_PORT = 19680
APP_A_PORT = 19601
APP_B_PORT = 19602

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

USER_A = "acct-a@postern.local"
USER_B = "acct-b@postern.local"
PASS = "iso-test-pass"


class ManagedProc:
    def __init__(self, name: str, proc: subprocess.Popen[str], logs: list[str]) -> None:
        self.name = name
        self.proc = proc
        self.logs = logs

    def tail(self, n: int = 25) -> str:
        return "\n".join(self.logs[-n:])


def run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{res.stdout}")
    return res


def start_bg(name: str, cmd: list[str], extra_env: dict[str, str]) -> ManagedProc:
    env = os.environ.copy()
    env.update(extra_env)
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    logs: list[str] = []

    def _drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            logs.append(line.rstrip("\r\n"))

    threading.Thread(target=_drain, daemon=True).start()
    return ManagedProc(name, proc, logs)


def kill_proc(mp: ManagedProc | None) -> None:
    if mp is not None and mp.proc.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(mp.proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            mp.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def http_json(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> Any:
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else None


def wait_for_server_listening(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/messages", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status in (200, 401, 403):
                    return
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return
            last_err = exc
        except Exception as exc:
            last_err = exc
        time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for server on port {port}: {last_err}")


def wait_for_http(url: str, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return http_json(url, timeout=2.0)
        except Exception as exc:
            last_err = exc
            time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for {url}: {last_err}")


def wait_until(pred: Callable[[], Any], timeout: float, interval: float = 0.05, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    last_val: Any = None
    while time.monotonic() < deadline:
        last_val = pred()
        if last_val:
            return last_val
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {desc} after {timeout}s (last={last_val!r})")


def compose_cmd(*args: str) -> list[str]:
    return ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE), *args]


def wait_for_postgres(timeout: float = 45.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = run_cmd(
            compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", PG_DB, "-t", "-A", "-c", "SELECT 1;"),
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "1":
            return
        time.sleep(1.0)
    raise TimeoutError("PostgreSQL did not become ready in time")


def psql_query(sql: str) -> str:
    res = run_cmd(
        compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", PG_DB, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql)
    )
    return res.stdout.strip()


def create_owner_session(mbox_email: str, user_email: str, token: str) -> None:
    psql_query(
        f"INSERT INTO users (email) VALUES ('{user_email}'); "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = '{user_email}') WHERE email = '{mbox_email}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = '{user_email}'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )


def start_sse_collector(
    port: int,
    cookie_token: str,
    stop_ev: threading.Event,
    connected_ev: threading.Event,
    events_out: list[tuple[str, str]],
    errors_out: list[Exception],
) -> threading.Thread:
    def _run() -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/v1/events",
            headers={"Cookie": f"ferrum_session={cookie_token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected SSE status {resp.status}")
                connected_ev.set()
                cur_event = "message"
                while not stop_ev.is_set():
                    raw = resp.readline()
                    if not raw:
                        if not stop_ev.is_set():
                            raise EOFError("Premature EOF from SSE stream")
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith("event:"):
                        cur_event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        events_out.append((cur_event, line.split(":", 1)[1].strip()))
        except Exception as exc:
            if not stop_ev.is_set():
                errors_out.append(exc)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def deliver_email(user: str, subject: str, sender: str, msg_id: str) -> dict[str, Any]:
    return http_json(
        f"http://127.0.0.1:{IMAP_HTTP_PORT}/deliver",
        method="POST",
        body={"user": user, "subject": subject, "from": sender, "message_id": msg_id},
    )


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_isolation) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        imap_proc = start_bg(
            "imap-bench",
            [str(IMAP_BENCH_EXE)],
            {
                "BENCH_IMAP_BIND": f"127.0.0.1:{IMAP_PORT}",
                "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP_HTTP_PORT}",
                "RUST_LOG": "info",
            },
        )
        procs.append(imap_proc)
        wait_for_http(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status")

        base_env = {
            "DATABASE_URL": DATABASE_URL,
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": str(IMAP_PORT),
            "IMAP_TLS": "false",
            "IMAP_PASS": PASS,
            "MAILBOX_LEASE": "false",
            "RUST_LOG": "info",
        }
        app_a = start_bg(
            "app-A",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "worker-A", "IMAP_USER": USER_A, "HTTP_BIND": f"127.0.0.1:{APP_A_PORT}"},
        )
        procs.append(app_a)
        wait_for_server_listening(APP_A_PORT)

        app_b = start_bg(
            "app-B",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "worker-B", "IMAP_USER": USER_B, "HTTP_BIND": f"127.0.0.1:{APP_B_PORT}"},
        )
        procs.append(app_b)
        wait_for_server_listening(APP_B_PORT)

        tok_a = f"tok-iso-a-{tag}"
        tok_b = f"tok-iso-b-{tag}"
        create_owner_session(USER_A, f"owner-a-{tag}@postern.local", tok_a)
        create_owner_session(USER_B, f"owner-b-{tag}@postern.local", tok_b)
        hdr_a = {"Cookie": f"ferrum_session={tok_a}"}
        hdr_b = {"Cookie": f"ferrum_session={tok_b}"}

        # 1. API isolation check
        deliver_email(USER_A, f"INIT-A-{tag}", "sender-a@alpha.test", f"init-a-{tag}@alpha.test")
        deliver_email(USER_B, f"INIT-B-{tag}", "sender-b@beta.test", f"init-b-{tag}@beta.test")

        msgs_a = wait_until(
            lambda: m if len(m := http_json(f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages", headers=hdr_a)) == 1 else None,
            timeout=10.0,
            desc="app-A syncs INIT-A",
        )
        msgs_b = wait_until(
            lambda: m if len(m := http_json(f"http://127.0.0.1:{APP_B_PORT}/api/v1/messages", headers=hdr_b)) == 1 else None,
            timeout=10.0,
            desc="app-B syncs INIT-B",
        )

        # Verify query param / client header cannot leak B into A
        msgs_a_hdr = http_json(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages?mailbox_id=2",
            headers={**hdr_a, "X-Mailbox-Id": "2"},
        )
        assert [m["subject"] for m in msgs_a] == [f"INIT-A-{tag}"]
        assert [m["subject"] for m in msgs_a_hdr] == [f"INIT-A-{tag}"]
        assert [m["subject"] for m in msgs_b] == [f"INIT-B-{tag}"]
        print(f"[1. API isolation] A={[m['subject'] for m in msgs_a]}, B={[m['subject'] for m in msgs_b]}, header/query_override_blocked=True")

        # 2. SSE isolation check (confirm B processed -> then deliver control A -> verify same stream)
        stop_a, conn_a, ev_a, err_a = threading.Event(), threading.Event(), [], []
        stop_b, conn_b, ev_b, err_b = threading.Event(), threading.Event(), [], []
        ta = start_sse_collector(APP_A_PORT, tok_a, stop_a, conn_a, ev_a, err_a)
        tb = start_sse_collector(APP_B_PORT, tok_b, stop_b, conn_b, ev_b, err_b)
        assert conn_a.wait(timeout=5.0), f"SSE A connect failed: {err_a}"
        assert conn_b.wait(timeout=5.0), f"SSE B connect failed: {err_b}"

        b_secret_subj = f"SSE-B-SECRET-{tag}"
        b_secret_sender = "secret-b@beta.test"
        deliver_email(USER_B, b_secret_subj, b_secret_sender, f"sse-b-{tag}@beta.test")

        # Confirm B actually processed and emitted B's email
        b_sse_match = wait_until(
            lambda: [e for e in list(ev_b) if e[0] == "new_message" and b_secret_subj in e[1]] or None,
            timeout=10.0,
            desc="app-B SSE receives B's new email",
        )
        b_msgs_after = http_json(f"http://127.0.0.1:{APP_B_PORT}/api/v1/messages", headers=hdr_b)
        b_secret_id = str(next(m["id"] for m in b_msgs_after if m["subject"] == b_secret_subj))

        # Deliver control email to A and wait for it in the SAME open SSE stream of A
        a_ctrl_subj = f"SSE-A-CTRL-{tag}"
        deliver_email(USER_A, a_ctrl_subj, "ctrl-a@alpha.test", f"sse-a-{tag}@alpha.test")
        a_sse_match = wait_until(
            lambda: [e for e in list(ev_a) if e[0] == "new_message" and a_ctrl_subj in e[1]] or None,
            timeout=10.0,
            desc="app-A SSE receives A's control email",
        )

        stop_a.set()
        stop_b.set()
        ta.join(timeout=2.0)
        tb.join(timeout=2.0)
        assert not err_a and not err_b, f"SSE errors: err_a={err_a}, err_b={err_b}"

        a_stream_dump = json.dumps(ev_a, ensure_ascii=False)
        assert b_secret_subj not in a_stream_dump, f"B subject leaked into A SSE: {ev_a}"
        assert b_secret_sender not in a_stream_dump, f"B sender leaked into A SSE: {ev_a}"
        assert not any(e[0] == "resync" for e in ev_a), f"Unexpected resync in A SSE: {ev_a}"
        assert not any(
            e[0] == "new_message" and str(json.loads(e[1]).get("id")) == b_secret_id
            for e in ev_a
        ), f"B message ID {b_secret_id} leaked into A SSE: {ev_a}"

        print(
            f"[2. SSE isolation] B_confirmed_id={b_secret_id} ({len(b_sse_match)} evt), "
            f"A_received_ctrl={len(a_sse_match)} evt, leaked_subject=False, leaked_sender=False, leaked_id=False, resync_count=0"
        )
        print("\nMAILBOX_ISOLATION_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
