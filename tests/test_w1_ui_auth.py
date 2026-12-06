#!/usr/bin/env python3
"""Playwright UI verification for W1 session revocation (401) and owner change (403)."""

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
COMPOSE_PROJECT = "ferrum_w1_ui_auth"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19943
IMAP_HTTP_PORT = 19980
APP_PORT = 19901

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

MBOX_EMAIL = "ui-mbox@postern.local"
PASS = "w1-ui-pass"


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


def wait_until(pred: Callable[[], Any], timeout: float, interval: float = 0.1, desc: str = "condition") -> Any:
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


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_ui_auth) ...")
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
            "app-ui",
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
                "WORKER_ID": "w-ui",
                "RUST_LOG": "info",
            },
        )
        procs.append(app_proc)
        wait_for_server_listening(APP_PORT)

        tok_rev = f"tok-ui-rev-{tag}"
        tok_own = f"tok-ui-own-{tag}"
        psql_query(
            "INSERT INTO users (email) VALUES ('user-a@postern.local'), ('user-b@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-a@postern.local') WHERE email = '{MBOX_EMAIL}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_rev}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_own}', 'UTF8')), now() + interval '1 hour');"
        )

        init_subj = f"UI-INIT-{tag}"
        deliver_email(init_subj, "sender@alpha.test", f"ui-init-{tag}@alpha.test")
        wait_until(
            lambda: int(psql_query("SELECT COUNT(*) FROM messages;")) == 1,
            timeout=10.0,
            desc="initial email synced",
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            # -------- Scenario 1: Idle session revocation (NO new email delivered) -> 401 --------
            ctx_rev = browser.new_context()
            ctx_rev.add_cookies([
                {"name": "ferrum_session", "value": tok_rev, "domain": "127.0.0.1", "path": "/"}
            ])
            page_rev = ctx_rev.new_page()
            rev_responses: list[tuple[float, str, int]] = []
            page_rev.on("response", lambda r: rev_responses.append((time.monotonic(), r.url, r.status)))

            page_rev.goto(f"http://127.0.0.1:{APP_PORT}/", wait_until="domcontentloaded")
            page_rev.locator("#sse-status.connected").wait_for(timeout=15000)
            page_rev.locator("#messages-body tr[data-message-id]", has_text=init_subj).wait_for(timeout=15000)

            t_rev_mut = time.monotonic()
            psql_query(
                f"UPDATE sessions SET revoked_at = now() WHERE token_hash = sha256(convert_to('{tok_rev}', 'UTF8'));"
            )

            # No new email delivered: idle SSE keepalive/auth check (<= 25s) closes EventSource -> syncMessages() -> 401
            page_rev.locator("#sse-status.disconnected", has_text="Сессия завершена").wait_for(timeout=40000)
            page_rev.locator("#messages-body td.empty", has_text="Сессия завершена").wait_for(timeout=5000)
            rev_elapsed = time.monotonic() - t_rev_mut

            assert page_rev.locator("#messages-body tr[data-message-id]").count() == 0, "Old email rows still in DOM after 401"
            rev_401 = [r for r in rev_responses if "/api/v1/messages" in r[1] and r[2] == 401]
            assert len(rev_401) >= 1, f"Expected 401 on /api/v1/messages, got {rev_responses}"

            count_after_401 = len(rev_responses)
            page_rev.wait_for_timeout(3000)
            assert len(rev_responses) == count_after_401, (
                f"Unexpected requests after 401 terminal state: {rev_responses[count_after_401:]}"
            )
            print(
                f"[1. Playwright idle revoke -> 401] status_401_count={len(rev_401)}, "
                f"cleared_in={rev_elapsed:.2f}s (no new email), text='Сессия завершена', extra_requests=0"
            )
            ctx_rev.close()

            # -------- Scenario 2: Owner change -> 403 --------
            ctx_own = browser.new_context()
            ctx_own.add_cookies([
                {"name": "ferrum_session", "value": tok_own, "domain": "127.0.0.1", "path": "/"}
            ])
            page_own = ctx_own.new_page()
            own_responses: list[tuple[float, str, int]] = []
            page_own.on("response", lambda r: own_responses.append((time.monotonic(), r.url, r.status)))

            page_own.goto(f"http://127.0.0.1:{APP_PORT}/", wait_until="domcontentloaded")
            page_own.locator("#sse-status.connected").wait_for(timeout=15000)
            page_own.locator("#messages-body tr[data-message-id]", has_text=init_subj).wait_for(timeout=15000)

            t_own_mut = time.monotonic()
            psql_query(
                f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-b@postern.local') WHERE email = '{MBOX_EMAIL}';"
            )
            own_second_subj = f"UI-OWN-SECOND-{tag}"
            deliver_email(own_second_subj, "other@alpha.test", f"ui-own-second-{tag}@alpha.test")

            page_own.locator("#sse-status.disconnected", has_text="Доступ к ящику закрыт").wait_for(timeout=15000)
            page_own.locator("#messages-body td.empty", has_text="Доступ к ящику закрыт").wait_for(timeout=5000)
            own_elapsed = time.monotonic() - t_own_mut

            assert page_own.locator("#messages-body tr[data-message-id]").count() == 0, "Email rows still in DOM after 403"
            assert own_second_subj not in page_own.locator("#messages-body").inner_text(), "New email leaked into DOM after 403"
            own_403 = [r for r in own_responses if "/api/v1/messages" in r[1] and r[2] == 403]
            assert len(own_403) >= 1, f"Expected 403 on /api/v1/messages, got {own_responses}"

            count_after_403 = len([r for r in own_responses if "/api/v1/messages" in r[1] or "/api/v1/events" in r[1]])
            page_own.wait_for_timeout(3000)
            mail_reqs_after_403 = len([r for r in own_responses if "/api/v1/messages" in r[1] or "/api/v1/events" in r[1]])
            assert mail_reqs_after_403 == count_after_403, (
                f"Unexpected mail requests after 403: {own_responses}"
            )
            # Active sessions section and logout remain usable while mailbox access is 403
            page_own.locator("#sessions-body tr[data-session-id]", has_text="текущая").wait_for(timeout=5000)
            assert not page_own.locator("#refresh-sessions-btn").is_disabled()
            assert not page_own.locator("#logout-btn").is_disabled()
            with page_own.expect_response(lambda r: "/api/v1/sessions" in r.url and r.status == 200):
                page_own.locator("#refresh-sessions-btn").click()
            print(
                f"[2. Playwright owner change -> 403] status_403_count={len(own_403)}, "
                f"cleared_in={own_elapsed:.2f}s, text='Доступ к ящику закрыт', extra_mail_requests=0, sessions_usable=True"
            )
            ctx_own.close()
            browser.close()

        print("\nW1_UI_AUTH_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
