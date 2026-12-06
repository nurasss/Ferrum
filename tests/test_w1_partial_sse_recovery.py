#!/usr/bin/env python3
"""Playwright test for partial failure: GET /api/v1/messages=200 while /api/v1/events=503."""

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

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "docker-compose.lease.yml"
COMPOSE_PROJECT = "ferrum_w1_partial"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19953
IMAP_HTTP_PORT = 19990
APP_PORT = 19911

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

MBOX_EMAIL = "partial-mbox@postern.local"
PASS = "w1-partial-pass"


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


def compose_cmd(*args: str) -> list[str]:
    return ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE), *args]


def psql_query(sql: str) -> str:
    res = run_cmd(
        compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", PG_DB, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql)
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


def wait_for_server_listening(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/messages", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                if resp.status in (200, 401, 403):
                    return
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return
        except Exception:
            pass
        time.sleep(0.15)
    raise TimeoutError(f"Server on port {port} did not become ready")


def wait_until(pred: Callable[[], Any], timeout: float, interval: float = 0.05, desc: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    last_val: Any = None
    while time.monotonic() < deadline:
        last_val = pred()
        if last_val:
            return last_val
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {desc} after {timeout}s (last={last_val!r})")


def deliver_email(subject: str, sender: str, msg_id: str) -> None:
    data = json.dumps({"user": MBOX_EMAIL, "subject": subject, "from": sender, "message_id": msg_id}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{IMAP_HTTP_PORT}/deliver",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        assert resp.status == 200


def api_messages(token: str) -> list[dict[str, Any]]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{APP_PORT}/api/v1/messages",
        headers={"Cookie": f"ferrum_session={token}"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_partial) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        imap_proc = start_bg(
            "imap-bench",
            [str(IMAP_BENCH_EXE)],
            {"BENCH_IMAP_BIND": f"127.0.0.1:{IMAP_PORT}", "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP_HTTP_PORT}"},
        )
        procs.append(imap_proc)
        wait_until(
            lambda: urllib.request.urlopen(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status", timeout=2.0).status == 200,
            timeout=10.0,
            desc="imap-bench ready",
        )

        app_proc = start_bg(
            "app-partial",
            [str(POSTERN_EXE)],
            {
                "DATABASE_URL": DATABASE_URL,
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(IMAP_PORT),
                "IMAP_TLS": "false",
                "IMAP_USER": MBOX_EMAIL,
                "IMAP_PASS": PASS,
                "HTTP_BIND": f"127.0.0.1:{APP_PORT}",
                "MAILBOX_LEASE": "false",
                "WORKER_ID": "w-partial",
                "RUST_LOG": "info",
            },
        )
        procs.append(app_proc)
        wait_for_server_listening(APP_PORT)

        tok_main = f"tok-part-main-{tag}"
        tok_rev = f"tok-part-rev-{tag}"
        psql_query(
            "INSERT INTO users (email) VALUES ('user-part@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-part@postern.local') WHERE email = '{MBOX_EMAIL}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-part@postern.local'), sha256(convert_to('{tok_main}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-part@postern.local'), sha256(convert_to('{tok_rev}', 'UTF8')), now() + interval '1 hour');"
        )

        init_subj = f"PARTIAL-INIT-{tag}"
        deliver_email(init_subj, "init@alpha.test", f"part-init-{tag}@alpha.test")
        wait_until(
            lambda: len(api_messages(tok_main)) == 1,
            timeout=10.0,
            desc="initial email synced",
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # -------- Part 1 & 2: Real /api/v1/messages=200 + 4x /api/v1/events=503 -> real SSE + delivery --------
            ctx = browser.new_context()
            ctx.add_cookies([
                {"name": "ferrum_session", "value": tok_main, "domain": "127.0.0.1", "path": "/"}
            ])
            page = ctx.new_page()

            events_req_times: list[float] = []
            messages_req_times: list[float] = []
            messages_statuses: list[int] = []

            def on_request(req: Any) -> None:
                now = time.monotonic()
                if "/api/v1/events" in req.url:
                    events_req_times.append(now)
                elif "/api/v1/messages" in req.url:
                    messages_req_times.append(now)

            def on_response(resp: Any) -> None:
                if "/api/v1/messages" in resp.url:
                    messages_statuses.append(resp.status)

            page.on("request", on_request)
            page.on("response", on_response)

            sse_fail_budget = {"remaining": 4}

            def handle_events(route: Any) -> None:
                if sse_fail_budget["remaining"] > 0:
                    sse_fail_budget["remaining"] -= 1
                    route.fulfill(status=503, content_type="text/plain", body="Simulated SSE 503")
                else:
                    route.continue_()

            page.route("**/api/v1/events", handle_events)
            page.goto(f"http://127.0.0.1:{APP_PORT}/", wait_until="domcontentloaded")
            page.locator("#messages-body tr[data-message-id]", has_text=init_subj).wait_for(timeout=10000)

            # Wait for 5th /api/v1/events (after 4x 503) to connect to real SSE
            page.locator("#sse-status.connected").wait_for(timeout=20000)
            assert len(events_req_times) == 5, f"Expected 5 SSE attempts (4x503 + 1x200), got {len(events_req_times)}"
            intervals = [round(events_req_times[i] - events_req_times[i - 1], 3) for i in range(1, 5)]
            assert intervals[0] >= 0.35, f"Interval 1 too short: {intervals}"
            assert intervals[1] > intervals[0] * 1.4 and intervals[1] >= 0.75, f"Interval 2 did not grow: {intervals}"
            assert intervals[2] > intervals[1] * 1.4 and intervals[2] >= 1.5, f"Interval 3 did not grow: {intervals}"
            assert intervals[3] > intervals[2] * 1.4 and intervals[3] >= 3.0, f"Interval 4 did not grow: {intervals}"
            assert all(st == 200 for st in messages_statuses), f"Expected all /api/v1/messages to be 200, got {messages_statuses}"
            print(f"[1. Partial 503 backoff] sse_attempts=5 (4x503 + 1x200), intervals_s={intervals}, msg_200_count={len(messages_statuses)}")

            # Deliver synthetic email after real SSE connects -> verify appears once and DOM IDs == API IDs
            live_subj = f"PARTIAL-LIVE-{tag}"
            deliver_email(live_subj, "live@alpha.test", f"part-live-{tag}@alpha.test")
            page.locator("#messages-body tr[data-message-id]", has_text=live_subj).wait_for(timeout=10000)
            assert page.locator("#messages-body tr[data-message-id]", has_text=live_subj).count() == 1

            dom_ids = [
                int(el.get_attribute("data-message-id"))
                for el in page.locator("#messages-body tr[data-message-id]").all()
            ]
            api_ids = [m["id"] for m in api_messages(tok_main)]
            assert dom_ids == api_ids, f"DOM IDs {dom_ids} != API IDs {api_ids}"
            print(f"[2. Post-503 live delivery] subject={live_subj}, count=1, dom_ids==api_ids={dom_ids}")
            ctx.close()

            # -------- Part 3: Revoke session while waiting for next SSE retry --------
            ctx2 = browser.new_context()
            ctx2.add_cookies([
                {"name": "ferrum_session", "value": tok_rev, "domain": "127.0.0.1", "path": "/"}
            ])
            page2 = ctx2.new_page()

            ev2_reqs: list[float] = []
            msg2_reqs: list[float] = []
            page2.on("request", lambda req: (
                ev2_reqs.append(time.monotonic()) if "/api/v1/events" in req.url
                else msg2_reqs.append(time.monotonic()) if "/api/v1/messages" in req.url
                else None
            ))

            fail_budget2 = {"remaining": 3}

            def handle_events2(route: Any) -> None:
                if fail_budget2["remaining"] > 0:
                    fail_budget2["remaining"] -= 1
                    route.fulfill(status=503, content_type="text/plain", body="Simulated SSE 503")
                else:
                    route.continue_()

            page2.route("**/api/v1/events", handle_events2)
            page2.goto(f"http://127.0.0.1:{APP_PORT}/", wait_until="domcontentloaded")
            page2.locator("#messages-body tr[data-message-id]", has_text=live_subj).wait_for(timeout=10000)

            # Wait until 3rd 503 attempt has been made (pumping Playwright event loop)
            deadline = time.monotonic() + 10.0
            while len(ev2_reqs) < 3 and time.monotonic() < deadline:
                page2.wait_for_timeout(50)
            assert len(ev2_reqs) >= 3, f"Expected >= 3 SSE 503 attempts, got {len(ev2_reqs)}"
            psql_query(
                f"UPDATE sessions SET revoked_at = now() WHERE token_hash = sha256(convert_to('{tok_rev}', 'UTF8'));"
            )

            page2.locator("#sse-status.disconnected", has_text="Сессия завершена").wait_for(timeout=15000)
            page2.locator("#messages-body td.empty", has_text="Сессия завершена").wait_for(timeout=5000)
            assert page2.locator("#messages-body tr[data-message-id]").count() == 0

            ev_at_term = len(ev2_reqs)
            msg_at_term = len(msg2_reqs)
            # Observe for 5.5s (> 4.0s backoff delay) to confirm retry timer was cancelled & no further requests occur
            page2.wait_for_timeout(5500)
            ev_after = len(ev2_reqs) - ev_at_term
            msg_after = len(msg2_reqs) - msg_at_term
            assert ev_after == 0 and msg_after == 0, (
                f"Requests continued after 401: events+={ev_after}, messages+={msg_after}"
            )
            print(
                f"[3. Revoke during SSE wait] events_reqs_before_term={ev_at_term}, "
                f"messages_reqs_before_term={msg_at_term}, post_term_5.5s=(events:{ev_after}, messages:{msg_after})"
            )
            ctx2.close()
            browser.close()

        print("\nW1_PARTIAL_SSE_RECOVERY_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
