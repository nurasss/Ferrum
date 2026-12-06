#!/usr/bin/env python3
"""Playwright E2E test for active sessions list and selective session revocation."""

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
COMPOSE_PROJECT = "ferrum_w1_sessions"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19973
IMAP_HTTP_PORT = 19998
APP_A_PORT = 19931
APP_B_PORT = 19932

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

MBOX_A = "sess-a@postern.local"
MBOX_B = "sess-b@postern.local"
PASS = "w1-sess-pass"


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


def http_req(url: str, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", errors="replace")


def deliver_email(user: str, subject: str, sender: str, msg_id: str) -> None:
    data = json.dumps({"user": user, "subject": subject, "from": sender, "message_id": msg_id}).encode("utf-8")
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

        print("[0] Starting isolated PostgreSQL (ferrum_w1_sessions) ...")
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
            {**base_env, "WORKER_ID": "w-sess-a", "IMAP_USER": MBOX_A, "HTTP_BIND": f"127.0.0.1:{APP_A_PORT}"},
        )
        procs.append(app_a)
        wait_for_server_listening(APP_A_PORT)

        app_b = start_bg(
            "app-B",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "w-sess-b", "IMAP_USER": MBOX_B, "HTTP_BIND": f"127.0.0.1:{APP_B_PORT}"},
        )
        procs.append(app_b)
        wait_for_server_listening(APP_B_PORT)

        tok_a1 = f"tok-sess-a1-{tag}"
        tok_a2 = f"tok-sess-a2-{tag}"
        tok_a_exp = f"tok-sess-a-exp-{tag}"
        tok_a_rev = f"tok-sess-a-rev-{tag}"
        tok_b = f"tok-sess-b-{tag}"
        tok_nombox = f"tok-sess-nombox-{tag}"

        psql_query(
            "INSERT INTO users (email) VALUES ('user-a@postern.local'), ('user-b@postern.local'), ('user-nombox@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-a@postern.local') WHERE email = '{MBOX_A}'; "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-b@postern.local') WHERE email = '{MBOX_B}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a1}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a2}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_exp}', 'UTF8')), now() - interval '1 minute'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at, revoked_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_rev}', 'UTF8')), now() + interval '1 hour', now()); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-b@postern.local'), sha256(convert_to('{tok_b}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-nombox@postern.local'), sha256(convert_to('{tok_nombox}', 'UTF8')), now() + interval '1 hour');"
        )

        id_a1 = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_a1}', 'UTF8'));"))
        id_a2 = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_a2}', 'UTF8'));"))
        id_b = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_b}', 'UTF8'));"))
        id_nombox = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_nombox}', 'UTF8'));"))

        # 1. API checks: no cookie, user without mailbox, active-only list, no token/hash fields, foreign/missing 404, origin 403, self-revoke
        st_nocookie, _, _ = http_req(f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions")
        assert st_nocookie == 401

        st_nm_sess, _, body_nm = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions",
            headers={"Cookie": f"ferrum_session={tok_nombox}"},
        )
        st_nm_msg, _, _ = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages",
            headers={"Cookie": f"ferrum_session={tok_nombox}"},
        )
        nm_list = json.loads(body_nm)
        assert st_nm_sess == 200 and st_nm_msg == 403
        assert len(nm_list) == 1 and nm_list[0]["id"] == id_nombox and nm_list[0]["is_current"] is True
        assert set(nm_list[0].keys()) == {"id", "created_at", "expires_at", "is_current"}
        print(f"[1. No-mailbox user] GET /api/v1/sessions={st_nm_sess} (ids={[x['id'] for x in nm_list]}), GET /api/v1/messages={st_nm_msg}")

        # Self-revoke behaves like logout (deletes cookie & revokes session)
        st_self, hdrs_self, _ = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions/{id_nombox}/revoke",
            method="POST",
            headers={"Cookie": f"ferrum_session={tok_nombox}", "Origin": f"http://127.0.0.1:{APP_A_PORT}"},
        )
        sc_self = hdrs_self.get("Set-Cookie") or hdrs_self.get("set-cookie") or ""
        st_nm_after, _, _ = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions",
            headers={"Cookie": f"ferrum_session={tok_nombox}"},
        )
        assert st_self == 200 and "Max-Age=0" in sc_self and "Path=/" in sc_self and st_nm_after == 401
        print(f"[1. Self-revoke] status={st_self}, Set-Cookie_cleared=True, post_revoke_sessions={st_nm_after}")

        # User A active sessions list (only a1, a2)
        st_a_list, _, body_a_list = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions",
            headers={"Cookie": f"ferrum_session={tok_a1}"},
        )
        a_list = json.loads(body_a_list)
        assert st_a_list == 200
        assert [(x["id"], x["is_current"]) for x in a_list] == [(id_a1, True), (id_a2, False)]
        assert all(set(x.keys()) == {"id", "created_at", "expires_at", "is_current"} for x in a_list)

        # User B foreign vs non-existent ID -> identical 404; foreign origin -> 403
        st_b_foreign, _, b_foreign_body = http_req(
            f"http://127.0.0.1:{APP_B_PORT}/api/v1/sessions/{id_a1}/revoke",
            method="POST",
            headers={"Cookie": f"ferrum_session={tok_b}", "Origin": f"http://127.0.0.1:{APP_B_PORT}"},
        )
        st_b_missing, _, b_missing_body = http_req(
            f"http://127.0.0.1:{APP_B_PORT}/api/v1/sessions/999999/revoke",
            method="POST",
            headers={"Cookie": f"ferrum_session={tok_b}", "Origin": f"http://127.0.0.1:{APP_B_PORT}"},
        )
        st_bad_origin, _, _ = http_req(
            f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions/{id_a2}/revoke",
            method="POST",
            headers={"Cookie": f"ferrum_session={tok_a1}", "Origin": "https://evil.example"},
        )
        assert st_b_foreign == 404 and st_b_missing == 404 and b_foreign_body == b_missing_body == ""
        assert st_bad_origin == 403
        print(f"[1. Isolation & origin] foreign_id={st_b_foreign}, missing_id={st_b_missing}, foreign_origin={st_bad_origin}")

        init_a = f"SESS-INIT-A-{tag}"
        init_b = f"SESS-INIT-B-{tag}"
        deliver_email(MBOX_A, init_a, "a@alpha.test", f"sess-init-a-{tag}@alpha.test")
        deliver_email(MBOX_B, init_b, "b@beta.test", f"sess-init-b-{tag}@beta.test")
        wait_until(lambda: int(psql_query("SELECT COUNT(*) FROM messages;")) == 2, timeout=10.0, desc="both emails synced")

        # 2. Playwright: 2 sessions of User A + 1 session of User B
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            ctx_a1 = browser.new_context()
            ctx_a1.add_cookies([{"name": "ferrum_session", "value": tok_a1, "domain": "127.0.0.1", "path": "/"}])
            page_a1 = ctx_a1.new_page()

            ctx_a2 = browser.new_context()
            ctx_a2.add_cookies([{"name": "ferrum_session", "value": tok_a2, "domain": "127.0.0.1", "path": "/"}])
            page_a2 = ctx_a2.new_page()

            ctx_b = browser.new_context()
            ctx_b.add_cookies([{"name": "ferrum_session", "value": tok_b, "domain": "127.0.0.1", "path": "/"}])
            page_b = ctx_b.new_page()

            page_a1.goto(f"http://127.0.0.1:{APP_A_PORT}/", wait_until="domcontentloaded")
            page_a2.goto(f"http://127.0.0.1:{APP_A_PORT}/", wait_until="domcontentloaded")
            page_b.goto(f"http://127.0.0.1:{APP_B_PORT}/", wait_until="domcontentloaded")

            for pg, subj in ((page_a1, init_a), (page_a2, init_a), (page_b, init_b)):
                pg.locator("#sse-status.connected").wait_for(timeout=15000)
                pg.locator("#messages-body tr[data-message-id]", has_text=subj).wait_for(timeout=15000)

            # Verify User A sees id_a1 & id_a2 (not id_b); User B sees only id_b (not id_a1/id_a2)
            page_a1.locator(f"#sessions-body tr[data-session-id='{id_a1}']", has_text="текущая").wait_for(timeout=10000)
            page_a1.locator(f"#sessions-body tr[data-session-id='{id_a2}']", has_text="Отозвать").wait_for(timeout=10000)
            assert page_a1.locator(f"#sessions-body tr[data-session-id='{id_b}']").count() == 0

            page_b.locator(f"#sessions-body tr[data-session-id='{id_b}']", has_text="текущая").wait_for(timeout=10000)
            assert page_b.locator(f"#sessions-body tr[data-session-id='{id_a1}']").count() == 0
            assert page_b.locator(f"#sessions-body tr[data-session-id='{id_a2}']").count() == 0

            # Revoke session a2 from session a1
            t_revoke = time.monotonic()
            with page_a1.expect_response(lambda r: f"/api/v1/sessions/{id_a2}/revoke" in r.url and r.request.method == "POST") as rev_info:
                page_a1.locator(f"#sessions-body tr[data-session-id='{id_a2}'] button.revoke-session-btn").click()
            assert rev_info.value.status == 200

            # Wait for a1's session table to remove a2
            page_a1.locator(f"#sessions-body tr[data-session-id='{id_a2}']").wait_for(state="detached", timeout=10000)
            assert page_a1.locator("#sse-status.connected").count() == 1

            # Wait for a2's tab to lose access without reload
            page_a2.locator("#sse-status.disconnected", has_text="Сессия завершена").wait_for(timeout=40000)
            page_a2.locator("#messages-body td.empty", has_text="Сессия завершена").wait_for(timeout=5000)
            t_a2_cleared = time.monotonic() - t_revoke
            assert page_a2.locator("#messages-body tr[data-message-id]").count() == 0

            # Verify a1 remains functional and receives a new email via SSE
            alive_subj = f"SESS-ALIVE-A-{tag}"
            deliver_email(MBOX_A, alive_subj, "a@alpha.test", f"sess-alive-a-{tag}@alpha.test")
            page_a1.locator("#messages-body tr[data-message-id]", has_text=alive_subj).wait_for(timeout=10000)

            st_a2_after, _, _ = http_req(
                f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages",
                headers={"Cookie": f"ferrum_session={tok_a2}"},
            )
            assert st_a2_after == 401
            print(
                f"[2. Playwright selective revoke] revoked_id={id_a2}, a1_stayed_active=True (received '{alive_subj}'), "
                f"a2_cleared_in={t_a2_cleared:.2f}s (401)"
            )

            ctx_a1.close()
            ctx_a2.close()
            ctx_b.close()

            # 3. User without mailbox with 2 active sessions: both response orders + refresh + revoke + logout + late response guard
            tok_nm1 = f"tok-nm1-{tag}"
            tok_nm2 = f"tok-nm2-{tag}"
            psql_query(
                f"INSERT INTO users (email) VALUES ('user-nm2-{tag}@postern.local'); "
                f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-nm2-{tag}@postern.local'), sha256(convert_to('{tok_nm1}', 'UTF8')), now() + interval '1 hour'); "
                f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-nm2-{tag}@postern.local'), sha256(convert_to('{tok_nm2}', 'UTF8')), now() + interval '1 hour');"
            )
            id_nm1 = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_nm1}', 'UTF8'));"))
            id_nm2 = int(psql_query(f"SELECT id FROM sessions WHERE token_hash = sha256(convert_to('{tok_nm2}', 'UTF8'));"))

            # Order 1: hold /sessions until /messages -> 403 completes and updates UI, then release /sessions -> 200
            ctx_nm1 = browser.new_context()
            ctx_nm1.add_cookies([{"name": "ferrum_session", "value": tok_nm1, "domain": "127.0.0.1", "path": "/"}])
            page_nm1 = ctx_nm1.new_page()
            held_sess: list[Any] = []

            def _hold_sessions_once(route: Any) -> None:
                if not held_sess:
                    held_sess.append(route)
                else:
                    route.continue_()

            page_nm1.route("**/api/v1/sessions", _hold_sessions_once)
            page_nm1.goto(f"http://127.0.0.1:{APP_A_PORT}/", wait_until="domcontentloaded")
            page_nm1.locator("#sse-status.disconnected", has_text="Доступ к ящику закрыт").wait_for(timeout=10000)
            page_nm1.locator("#messages-body td.empty", has_text="Доступ к ящику закрыт").wait_for(timeout=5000)
            assert len(held_sess) == 1, f"Expected 1 held /api/v1/sessions route, got {len(held_sess)}"
            held_sess.pop(0).continue_()
            page_nm1.unroute("**/api/v1/sessions", _hold_sessions_once)

            page_nm1.locator(f"#sessions-body tr[data-session-id='{id_nm1}']", has_text="текущая").wait_for(timeout=10000)
            page_nm1.locator(f"#sessions-body tr[data-session-id='{id_nm2}']", has_text="Отозвать").wait_for(timeout=10000)
            assert page_nm1.locator("#sessions-body tr[data-session-id]").count() == 2
            page_nm1.locator("#refresh-sessions-btn").click()
            page_nm1.locator(f"#sessions-body tr[data-session-id='{id_nm1}']").wait_for(timeout=5000)
            ctx_nm1.close()

            # Order 2: hold /messages until /sessions -> 200 renders, then release /messages -> 403
            ctx_nm2 = browser.new_context()
            ctx_nm2.add_cookies([{"name": "ferrum_session", "value": tok_nm1, "domain": "127.0.0.1", "path": "/"}])
            page_nm2 = ctx_nm2.new_page()
            held_msgs: list[Any] = []

            def _hold_messages_once(route: Any) -> None:
                if not held_msgs:
                    held_msgs.append(route)
                else:
                    route.continue_()

            page_nm2.route("**/api/v1/messages", _hold_messages_once)
            page_nm2.goto(f"http://127.0.0.1:{APP_A_PORT}/", wait_until="domcontentloaded")
            page_nm2.locator(f"#sessions-body tr[data-session-id='{id_nm1}']", has_text="текущая").wait_for(timeout=10000)
            page_nm2.locator(f"#sessions-body tr[data-session-id='{id_nm2}']", has_text="Отозвать").wait_for(timeout=10000)
            assert len(held_msgs) == 1, f"Expected 1 held /api/v1/messages route, got {len(held_msgs)}"
            held_msgs.pop(0).continue_()
            page_nm2.unroute("**/api/v1/messages", _hold_messages_once)

            page_nm2.locator("#sse-status.disconnected", has_text="Доступ к ящику закрыт").wait_for(timeout=10000)
            page_nm2.locator("#messages-body td.empty", has_text="Доступ к ящику закрыт").wait_for(timeout=5000)

            # Refresh sessions, revoke id_nm2, then hold a late /sessions request across logout
            with page_nm2.expect_response(lambda r: "/api/v1/sessions" in r.url and r.status == 200):
                page_nm2.locator("#refresh-sessions-btn").click()
            page_nm2.locator(f"#sessions-body tr[data-session-id='{id_nm2}'] button.revoke-session-btn").click()
            page_nm2.locator(f"#sessions-body tr[data-session-id='{id_nm2}']").wait_for(state="detached", timeout=10000)
            st_nm2_rev, _, _ = http_req(
                f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions",
                headers={"Cookie": f"ferrum_session={tok_nm2}"},
            )
            assert st_nm2_rev == 401

            held_late: list[Any] = []
            page_nm2.route("**/api/v1/sessions", lambda route: held_late.append(route))
            page_nm2.locator("#refresh-sessions-btn").click()
            deadline = time.monotonic() + 5.0
            while not held_late and time.monotonic() < deadline:
                page_nm2.wait_for_timeout(25)
            assert len(held_late) == 1, f"Expected 1 held late /api/v1/sessions request, got {len(held_late)}"

            page_nm2.locator("#logout-btn").click()
            page_nm2.locator("#sse-status.disconnected", has_text="Вы вышли").wait_for(timeout=5000)
            try:
                held_late[0].fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps([{"id": id_nm1, "created_at": "2026-12-06T00:00:00Z", "expires_at": "2026-12-07T00:00:00Z", "is_current": True}]),
                )
                late_outcome = "released_after_logout"
            except Exception:
                late_outcome = "request_aborted_by_client"
            page_nm2.wait_for_timeout(150)
            assert page_nm2.locator("#sessions-body tr[data-session-id]").count() == 0, "Late sessions 200 leaked rows after logout"
            assert page_nm2.locator("#messages-body tr[data-message-id]").count() == 0

            st_nm1_after, _, _ = http_req(
                f"http://127.0.0.1:{APP_A_PORT}/api/v1/sessions",
                headers={"Cookie": f"ferrum_session={tok_nm1}"},
            )
            st_nm1_msg_after, _, _ = http_req(
                f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages",
                headers={"Cookie": f"ferrum_session={tok_nm1}"},
            )
            assert st_nm1_after == 401 and st_nm1_msg_after == 401
            print(
                f"[3. No-mailbox 2 sessions] controlled_orders_ok=True, revoked_nm2=401, "
                f"late_sessions_outcome={late_outcome}, sessions_empty=True, post_logout=(sessions:{st_nm1_after}, messages:{st_nm1_msg_after})"
            )
            ctx_nm2.close()
            browser.close()

        print("\nW1_SESSIONS_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
