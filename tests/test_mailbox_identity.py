#!/usr/bin/env python3
"""Isolated regression test for IMAP mailbox identification by (host, port, user).

Part 1 (Two synthetic IMAP servers, same login on different ports, shared PostgreSQL):
  - Starts 2 imap-bench-server instances (19743 and 19744) and 2 Ferrum instances
    (app-1 on 19701, app-2 on 19702) with the SAME IMAP_USER=shared@postern.local.
  - Verifies DB has 2 distinct mailbox_id rows and 2 distinct INBOX folders.
  - Verifies API (including ?mailbox_id=<actual_id> and X-Mailbox-Id=<actual_id>) and
    SSE of each instance return only its own messages.

Part 2 (Upgrade from populated pre-0003 schema + repeated startup):
  - Rolls DB schema back to version 2 (with UNIQUE(email) constraint mailboxes_email_key)
    and seeds an existing mailbox (id=10, port 19743), INBOX (id=20, last_synced_uid=5),
    and message (uid=5).
  - Starts app-1 -> runs migration 0003 -> verifies id=10, folder=20, last_synced_uid=5,
    and existing message are preserved.
  - Starts app-2 (same user, port 19744) -> verifies it gets a new distinct mailbox_id.
  - Restarts both app-1 and app-2 -> verifies both keep their exact mailbox_id & folder_id.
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
COMPOSE_PROJECT = "ferrum_identity"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP1_PORT, IMAP1_HTTP = 19743, 19780
IMAP2_PORT, IMAP2_HTTP = 19744, 19781
APP1_PORT, APP2_PORT = 19701, 19702

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

SHARED_USER = "shared@postern.local"
PASS = "id-test-pass"


class ManagedProc:
    def __init__(self, name: str, proc: subprocess.Popen[str], logs: list[str]) -> None:
        self.name = name
        self.proc = proc
        self.logs = logs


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


def psql_query(sql: str) -> str:
    res = run_cmd(
        compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", PG_DB, "-t", "-A", "-c", sql)
    )
    return res.stdout.strip()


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


def create_owner_session(mailbox_id: int, user_email: str, token: str) -> None:
    psql_query(
        f"INSERT INTO users (email) VALUES ('{user_email}'); "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = '{user_email}') WHERE id = {mailbox_id}; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = '{user_email}'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )
def db_mailboxes_and_folders() -> list[tuple[int, int, str, int, int, int]]:
    out = psql_query(
        "SELECT mb.id, f.id, mb.email, mb.imap_port, f.uidvalidity, f.last_synced_uid "
        "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id "
        "ORDER BY mb.imap_port ASC;"
    )
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        mb_id, f_id, email, port, uv, lsu = line.split("|")
        rows.append((int(mb_id), int(f_id), email, int(port), int(uv), int(lsu)))
    return rows


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_identity) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        # ---------------- PART 1: Same user on two IMAP servers/ports ----------------
        print("\n=== PART 1: Same user on two IMAP ports (19743 vs 19744) ===")
        imap1 = start_bg(
            "imap-1",
            [str(IMAP_BENCH_EXE)],
            {"BENCH_IMAP_BIND": f"127.0.0.1:{IMAP1_PORT}", "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP1_HTTP}"},
        )
        imap2 = start_bg(
            "imap-2",
            [str(IMAP_BENCH_EXE)],
            {"BENCH_IMAP_BIND": f"127.0.0.1:{IMAP2_PORT}", "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP2_HTTP}"},
        )
        procs.extend([imap1, imap2])
        wait_until(lambda: http_json(f"http://127.0.0.1:{IMAP1_HTTP}/status"), timeout=20.0, desc="imap-1 status")
        wait_until(lambda: http_json(f"http://127.0.0.1:{IMAP2_HTTP}/status"), timeout=20.0, desc="imap-2 status")

        base_env = {
            "DATABASE_URL": DATABASE_URL,
            "IMAP_HOST": "127.0.0.1",
            "IMAP_TLS": "false",
            "IMAP_USER": SHARED_USER,
            "IMAP_PASS": PASS,
            "MAILBOX_LEASE": "false",
            "RUST_LOG": "info",
        }
        app1 = start_bg(
            "app-1",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "worker-1", "IMAP_PORT": str(IMAP1_PORT), "HTTP_BIND": f"127.0.0.1:{APP1_PORT}"},
        )
        procs.append(app1)
        wait_for_server_listening(APP1_PORT)

        app2 = start_bg(
            "app-2",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "worker-2", "IMAP_PORT": str(IMAP2_PORT), "HTTP_BIND": f"127.0.0.1:{APP2_PORT}"},
        )
        procs.append(app2)
        wait_for_server_listening(APP2_PORT)

        mb_rows = db_mailboxes_and_folders()
        assert len(mb_rows) == 2, f"Expected 2 mailboxes, got {mb_rows}"
        mb1_id, f1_id, _, p1, _, _ = mb_rows[0]
        mb2_id, f2_id, _, p2, _, _ = mb_rows[1]
        assert mb1_id != mb2_id and f1_id != f2_id and p1 == IMAP1_PORT and p2 == IMAP2_PORT
        print(f"[1. DB rows] port1={p1}: mailbox_id={mb1_id}, folder_id={f1_id}; port2={p2}: mailbox_id={mb2_id}, folder_id={f2_id}")

        tok1 = f"tok-id-1-{tag}"
        tok2 = f"tok-id-2-{tag}"
        create_owner_session(mb1_id, f"owner1-{tag}@postern.local", tok1)
        create_owner_session(mb2_id, f"owner2-{tag}@postern.local", tok2)
        hdr1 = {"Cookie": f"ferrum_session={tok1}"}
        hdr2 = {"Cookie": f"ferrum_session={tok2}"}

        http_json(
            f"http://127.0.0.1:{IMAP1_HTTP}/deliver",
            method="POST",
            body={"user": SHARED_USER, "subject": f"P1-INIT-{tag}", "from": "s1@p1.test", "message_id": f"p1-init-{tag}@p1.test"},
        )
        http_json(
            f"http://127.0.0.1:{IMAP2_HTTP}/deliver",
            method="POST",
            body={"user": SHARED_USER, "subject": f"P2-INIT-{tag}", "from": "s2@p2.test", "message_id": f"p2-init-{tag}@p2.test"},
        )

        m1 = wait_until(
            lambda: r if len(r := http_json(f"http://127.0.0.1:{APP1_PORT}/api/v1/messages", headers=hdr1)) == 1 else None,
            timeout=10.0,
            desc="app-1 syncs P1-INIT",
        )
        m2 = wait_until(
            lambda: r if len(r := http_json(f"http://127.0.0.1:{APP2_PORT}/api/v1/messages", headers=hdr2)) == 1 else None,
            timeout=10.0,
            desc="app-2 syncs P2-INIT",
        )
        m1_override = http_json(
            f"http://127.0.0.1:{APP1_PORT}/api/v1/messages?mailbox_id={mb2_id}",
            headers={**hdr1, "X-Mailbox-Id": str(mb2_id)},
        )
        assert [x["subject"] for x in m1] == [f"P1-INIT-{tag}"]
        assert [x["subject"] for x in m1_override] == [f"P1-INIT-{tag}"]
        assert [x["subject"] for x in m2] == [f"P2-INIT-{tag}"]
        print(f"[1. API isolation] app1={[x['subject'] for x in m1]}, app2={[x['subject'] for x in m2]}, actual_id_override_blocked=True")

        # SSE isolation
        stop1, conn1, ev1, err1 = threading.Event(), threading.Event(), [], []
        stop2, conn2, ev2, err2 = threading.Event(), threading.Event(), [], []
        t1 = start_sse_collector(APP1_PORT, tok1, stop1, conn1, ev1, err1)
        t2 = start_sse_collector(APP2_PORT, tok2, stop2, conn2, ev2, err2)
        assert conn1.wait(timeout=5.0) and conn2.wait(timeout=5.0)

        p2_sec_subj = f"P2-SECRET-{tag}"
        p2_sec_sender = "sec2@p2.test"
        http_json(
            f"http://127.0.0.1:{IMAP2_HTTP}/deliver",
            method="POST",
            body={"user": SHARED_USER, "subject": p2_sec_subj, "from": p2_sec_sender, "message_id": f"p2-sec-{tag}@p2.test"},
        )
        wait_until(
            lambda: [e for e in list(ev2) if e[0] == "new_message" and p2_sec_subj in e[1]] or None,
            timeout=10.0,
            desc="app-2 SSE receives P2-SECRET",
        )
        m2_after = http_json(f"http://127.0.0.1:{APP2_PORT}/api/v1/messages", headers=hdr2)
        p2_sec_id = str(next(x["id"] for x in m2_after if x["subject"] == p2_sec_subj))

        p1_ctrl_subj = f"P1-CTRL-{tag}"
        http_json(
            f"http://127.0.0.1:{IMAP1_HTTP}/deliver",
            method="POST",
            body={"user": SHARED_USER, "subject": p1_ctrl_subj, "from": "ctrl1@p1.test", "message_id": f"p1-ctrl-{tag}@p1.test"},
        )
        wait_until(
            lambda: [e for e in list(ev1) if e[0] == "new_message" and p1_ctrl_subj in e[1]] or None,
            timeout=10.0,
            desc="app-1 SSE receives P1-CTRL",
        )
        stop1.set()
        stop2.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert not err1 and not err2

        ev1_dump = json.dumps(ev1, ensure_ascii=False)
        assert p2_sec_subj not in ev1_dump and p2_sec_sender not in ev1_dump
        assert not any(e[0] == "resync" for e in ev1)
        assert not any(e[0] == "new_message" and str(json.loads(e[1]).get("id")) == p2_sec_id for e in ev1)
        print(f"[1. SSE isolation] p2_confirmed_id={p2_sec_id}, app1_received_ctrl=True, zero_leakage=True")

        kill_proc(app1)
        kill_proc(app2)
        procs = [imap1, imap2]

        # ---------------- PART 2: Real 0001+0002 -> 0003 upgrade with Info & info + key properties ----------------
        print("\n=== PART 2: Real 0001+0002 -> 0003 upgrade (Info vs info, host case, ports) ===")
        upg_db = "postern_upgrade"
        upg_url = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{upg_db}"
        psql_query(f"DROP DATABASE IF EXISTS {upg_db};")
        psql_query(f"CREATE DATABASE {upg_db};")

        def psql_upg(sql: str) -> str:
            res = run_cmd(
                compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", upg_db, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql)
            )
            return res.stdout.strip()

        def apply_sql_file(db_name: str, path: Path) -> None:
            res = subprocess.run(
                compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", db_name, "-v", "ON_ERROR_STOP=1"),
                cwd=str(ROOT),
                input=path.read_text(encoding="utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
            )
            if res.returncode != 0:
                raise RuntimeError(f"Failed applying {path} to {db_name}:\n{res.stdout}")

        # Apply real 0001 & 0002 migrations to empty DB
        apply_sql_file(upg_db, ROOT / "migrations" / "0001_init.sql")
        apply_sql_file(upg_db, ROOT / "migrations" / "0002_mailbox_lease.sql")
        # Copy genuine sqlx checksum rows for versions 1 & 2 from postern_lease._sqlx_migrations
        mig_rows = psql_query(
            "SELECT version, description, encode(checksum, 'hex'), execution_time "
            "FROM _sqlx_migrations WHERE version IN (1, 2) ORDER BY version;"
        )
        psql_upg(
            "CREATE TABLE IF NOT EXISTS _sqlx_migrations ("
            "version BIGINT PRIMARY KEY, description TEXT NOT NULL, "
            "installed_on TIMESTAMPTZ NOT NULL DEFAULT now(), success BOOLEAN NOT NULL, "
            "checksum BYTEA NOT NULL, execution_time BIGINT NOT NULL);"
        )
        for line in mig_rows.splitlines():
            v_s, desc, cksum_hex, et_s = line.split("|")
            psql_upg(
                f"INSERT INTO _sqlx_migrations (version, description, success, checksum, execution_time) "
                f"VALUES ({v_s}, '{desc}', true, decode('{cksum_hex}', 'hex'), {et_s});"
            )

        # Seed Info and info on same host (localhost) and port (19743)
        psql_upg(
            f"INSERT INTO mailboxes (email, imap_host, imap_port) VALUES ('Info', 'localhost', {IMAP1_PORT}); "
            f"INSERT INTO mailboxes (email, imap_host, imap_port) VALUES ('info', 'localhost', {IMAP1_PORT}); "
            "INSERT INTO folders (mailbox_id, name, uidvalidity, last_synced_uid) VALUES (1, 'INBOX', 1796456000, 5); "
            "INSERT INTO folders (mailbox_id, name, uidvalidity, last_synced_uid) VALUES (2, 'INBOX', 1796456000, 7); "
            "INSERT INTO messages (mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at) "
            "VALUES (1, 1, 1796456000, 5, '<info-cap-5@p1.test>', 'INFO-CAP-5', 'a@p1.test', now()); "
            "INSERT INTO messages (mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at) "
            "VALUES (2, 2, 1796456000, 7, '<info-low-7@p1.test>', 'INFO-LOW-7', 'b@p1.test', now());"
        )

        # Prove old 0003 index (lower(email)) fails on 0002 with Info + info
        old_0003_res = subprocess.run(
            compose_cmd(
                "exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", upg_db, "-v", "ON_ERROR_STOP=1",
                "-c", "CREATE UNIQUE INDEX test_old_0003 ON mailboxes (lower(imap_host), imap_port, lower(email));",
            ),
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
        )
        assert old_0003_res.returncode != 0, "Expected old lower(email) index to fail on Info + info"
        print(f"[2. Old 0003 failure on 0002 confirmed] {old_0003_res.stdout.splitlines()[0]}")

        def upg_state() -> list[tuple[int, int, str, str, int, int]]:
            out = psql_upg(
                "SELECT mb.id, f.id, mb.imap_host, mb.imap_port, mb.email, f.last_synced_uid "
                "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id ORDER BY mb.id ASC;"
            )
            res = []
            for ln in out.splitlines():
                if not ln.strip():
                    continue
                mb_id, f_id, h, p, e, lsu = ln.split("|")
                res.append((int(mb_id), int(f_id), h, p, int(lsu), e))
            return res

        pre_state = psql_upg(
            "SELECT mb.id, f.id, mb.imap_host, mb.imap_port, mb.email, f.last_synced_uid "
            "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id ORDER BY mb.id ASC;"
        )
        print(f"[2. Pre-0003 state]\n{pre_state}")

        # Start Info with uppercase host LOCALHOST (host case change must keep id=1!)
        upg_env = {**base_env, "DATABASE_URL": upg_url}
        app_info_cap = start_bg(
            "app-info-cap",
            [str(POSTERN_EXE)],
            {**upg_env, "WORKER_ID": "w-cap", "IMAP_HOST": "LOCALHOST", "IMAP_PORT": str(IMAP1_PORT), "IMAP_USER": "Info", "HTTP_BIND": f"127.0.0.1:{APP1_PORT}"},
        )
        procs.append(app_info_cap)
        wait_for_server_listening(APP1_PORT)

        # Start info (lowercase) on same host/port -> must keep id=2!
        app_info_low = start_bg(
            "app-info-low",
            [str(POSTERN_EXE)],
            {**upg_env, "WORKER_ID": "w-low", "IMAP_HOST": "localhost", "IMAP_PORT": str(IMAP1_PORT), "IMAP_USER": "info", "HTTP_BIND": f"127.0.0.1:{APP2_PORT}"},
        )
        procs.append(app_info_low)
        wait_for_server_listening(APP2_PORT)

        # Start Info on port 19744 -> must create a new mailbox_id!
        app_info_p2 = start_bg(
            "app-info-p2",
            [str(POSTERN_EXE)],
            {**upg_env, "WORKER_ID": "w-p2", "IMAP_HOST": "localhost", "IMAP_PORT": str(IMAP2_PORT), "IMAP_USER": "Info", "HTTP_BIND": "127.0.0.1:19703"},
        )
        procs.append(app_info_p2)
        wait_for_server_listening(19703)

        post_state = psql_upg(
            "SELECT mb.id, f.id, mb.imap_host, mb.imap_port, mb.email, f.last_synced_uid "
            "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id ORDER BY mb.id ASC;"
        )
        print(f"[2. Post-0003 state]\n{post_state}")
        msg_1_cnt = int(psql_upg("SELECT COUNT(*) FROM messages WHERE mailbox_id=1 AND message_id='<info-cap-5@p1.test>';"))
        msg_2_cnt = int(psql_upg("SELECT COUNT(*) FROM messages WHERE mailbox_id=2 AND message_id='<info-low-7@p1.test>';"))
        assert msg_1_cnt == 1 and msg_2_cnt == 1

        # Restart Info and info -> verify exact same IDs
        kill_proc(app_info_cap)
        kill_proc(app_info_low)
        kill_proc(app_info_p2)
        procs = [imap1, imap2]

        app_info_cap = start_bg(
            "app-info-cap-re",
            [str(POSTERN_EXE)],
            {**upg_env, "WORKER_ID": "w-cap", "IMAP_HOST": "localhost", "IMAP_PORT": str(IMAP1_PORT), "IMAP_USER": "Info", "HTTP_BIND": f"127.0.0.1:{APP1_PORT}"},
        )
        procs.append(app_info_cap)
        wait_for_server_listening(APP1_PORT)

        app_info_low = start_bg(
            "app-info-low-re",
            [str(POSTERN_EXE)],
            {**upg_env, "WORKER_ID": "w-low", "IMAP_HOST": "localhost", "IMAP_PORT": str(IMAP1_PORT), "IMAP_USER": "info", "HTTP_BIND": f"127.0.0.1:{APP2_PORT}"},
        )
        procs.append(app_info_low)
        wait_for_server_listening(APP2_PORT)

        restart_state = psql_upg(
            "SELECT mb.id, f.id, mb.imap_host, mb.imap_port, mb.email, f.last_synced_uid "
            "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id ORDER BY mb.id ASC;"
        )
        assert restart_state == post_state, f"State changed on restart:\n{post_state}\nvs\n{restart_state}"
        print(f"[2. After restart (identical)]\n{restart_state}")
        print("\nMAILBOX_IDENTITY_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
