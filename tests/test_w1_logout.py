#!/usr/bin/env python3
"""Playwright E2E test for POST /api/v1/logout behind a local Caddy HTTPS proxy."""

from __future__ import annotations

import json
import os
import ssl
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
COMPOSE_PROJECT = "ferrum_w1_logout"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19963
IMAP_HTTP_PORT = 19995
APP_PORT = 19921
HTTPS_PORT = 19941
APP_ORIGIN = f"https://127.0.0.1:{HTTPS_PORT}"
CADDY_CONTAINER = "ferrum_w1_logout_caddy"

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

MBOX_EMAIL = "logout-mbox@postern.local"
PASS = "w1-logout-pass"
TLS_CTX = ssl._create_unverified_context()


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


def wait_for_server_listening(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=2.0, context=TLS_CTX) as resp:
                if resp.status in (200, 401, 403):
                    return
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return
            last_err = exc
        except Exception as exc:
            last_err = exc
        time.sleep(0.15)
    raise TimeoutError(f"Server at {url} did not become ready: {last_err}")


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
        with urllib.request.urlopen(req, timeout=5.0, context=TLS_CTX) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8", errors="replace")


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
    caddy_started = False
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_logout) ...")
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
            "app-logout",
            [str(POSTERN_EXE)],
            {
                "DATABASE_URL": DATABASE_URL,
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(IMAP_PORT),
                "IMAP_TLS": "false",
                "IMAP_USER": MBOX_EMAIL,
                "IMAP_PASS": PASS,
                "HTTP_BIND": f"0.0.0.0:{APP_PORT}",
                "APP_ORIGIN": APP_ORIGIN,
                "MAILBOX_LEASE": "false",
                "WORKER_ID": "w-logout",
                "RUST_LOG": "info",
            },
        )
        procs.append(app_proc)
        wait_for_server_listening(f"http://127.0.0.1:{APP_PORT}/api/v1/messages")

        # Start local Caddy HTTPS reverse proxy terminating TLS on https://127.0.0.1:19941 -> http://host.docker.internal:19921
        run_cmd(["docker", "rm", "-f", CADDY_CONTAINER], check=False)
        caddyfile = (
            f":{HTTPS_PORT} {{\n"
            f"  tls internal {{\n"
            f"    on_demand\n"
            f"  }}\n"
            f"  reverse_proxy host.docker.internal:{APP_PORT}\n"
            f"}}\n"
        )
        run_cmd([
            "docker", "run", "-d", "--name", CADDY_CONTAINER,
            "-p", f"127.0.0.1:{HTTPS_PORT}:{HTTPS_PORT}",
            "--add-host=host.docker.internal:host-gateway",
            "caddy:2.11.4-alpine",
            "sh", "-c", f"printf '%s' '{caddyfile}' > /etc/caddy/Caddyfile && caddy run --config /etc/caddy/Caddyfile",
        ])
        caddy_started = True
        try:
            wait_for_server_listening(f"{APP_ORIGIN}/api/v1/messages")
        except Exception:
            logs = run_cmd(["docker", "logs", CADDY_CONTAINER], check=False).stdout
            raise RuntimeError(f"Caddy HTTPS proxy failed to become ready:\n{logs}")

        tok_a = f"tok-logout-a-{tag}"
        tok_b = f"tok-logout-b-{tag}"
        tok_ref = f"tok-logout-ref-{tag}"
        psql_query(
            "INSERT INTO users (email) VALUES ('user-a@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-a@postern.local') WHERE email = '{MBOX_EMAIL}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_b}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_ref}', 'UTF8')), now() + interval '1 hour');"
        )

        init_subj = f"LOGOUT-INIT-{tag}"
        deliver_email(init_subj, "init@alpha.test", f"logout-init-{tag}@alpha.test")
        wait_until(
            lambda: int(psql_query("SELECT COUNT(*) FROM messages;")) == 1,
            timeout=10.0,
            desc="initial email synced",
        )

        # 1. Origin rejection matrix against HTTPS proxy (tok_b must remain valid=200 after every 403)
        origin_cases = [
            ("foreign_host", {"Origin": "https://evil.example"}),
            ("different_scheme", {"Origin": f"http://127.0.0.1:{HTTPS_PORT}"}),
            ("different_port", {"Origin": f"https://127.0.0.1:{HTTPS_PORT + 1}"}),
            ("origin_null", {"Origin": "null"}),
            ("missing_both", {}),
        ]
        for name, extra_hdrs in origin_cases:
            st_rej, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/logout",
                method="POST",
                headers={"Cookie": f"ferrum_session={tok_b}", **extra_hdrs},
            )
            st_list, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/messages",
                headers={"Cookie": f"ferrum_session={tok_b}"},
            )
            assert st_rej == 403, f"{name}: expected 403, got {st_rej}"
            assert st_list == 200, f"{name}: expected tok_b list 200 after 403, got {st_list}"
            print(f"[1. Origin matrix] {name}: logout={st_rej}, messages_after={st_list}")

        # Valid Referer without Origin -> 200 and revokes tok_ref
        st_ref_ok, _, _ = http_req(
            f"{APP_ORIGIN}/api/v1/logout",
            method="POST",
            headers={"Cookie": f"ferrum_session={tok_ref}", "Referer": f"{APP_ORIGIN}/"},
        )
        st_ref_after, _, _ = http_req(
            f"{APP_ORIGIN}/api/v1/messages",
            headers={"Cookie": f"ferrum_session={tok_ref}"},
        )
        assert st_ref_ok == 200 and st_ref_after == 401
        print(f"[1. Origin matrix] valid_referer_without_origin: logout={st_ref_ok}, messages_after={st_ref_after}")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)

            ctx_a = browser.new_context(ignore_https_errors=True)
            ctx_a.add_cookies([{"name": "ferrum_session", "value": tok_a, "domain": "127.0.0.1", "path": "/"}])
            page1 = ctx_a.new_page()
            page2 = ctx_a.new_page()

            ctx_b = browser.new_context(ignore_https_errors=True)
            ctx_b.add_cookies([{"name": "ferrum_session", "value": tok_b, "domain": "127.0.0.1", "path": "/"}])
            page_b = ctx_b.new_page()

            p1_sse_reqs: list[float] = []
            p1_logout_reqs: list[float] = []
            page1.on("request", lambda req: (
                p1_sse_reqs.append(time.monotonic()) if "/api/v1/events" in req.url
                else p1_logout_reqs.append(time.monotonic()) if "/api/v1/logout" in req.url and req.method == "POST"
                else None
            ))

            # Put page1 through at least one SSE reconnect (1st /api/v1/events = 503 -> 2nd = real 200)
            p1_sse_fail = {"remaining": 1}
            page1.route("**/api/v1/events", lambda route: (
                (p1_sse_fail.__setitem__("remaining", 0), route.fulfill(status=503, body="Sim 503"))
                if p1_sse_fail["remaining"] > 0 else route.continue_()
            ))

            for pg in (page1, page2, page_b):
                pg.goto(f"{APP_ORIGIN}/", wait_until="domcontentloaded")
                pg.locator("#sse-status.connected").wait_for(timeout=15000)
                pg.locator("#messages-body tr[data-message-id]", has_text=init_subj).wait_for(timeout=15000)

            assert len(p1_sse_reqs) >= 2, f"Expected >=2 SSE attempts on page1 before logout, got {len(p1_sse_reqs)}"

            # 2. First click with simulated network abort -> exactly 1 POST, error shown, retry allowed
            page1.route("**/api/v1/logout", lambda route: route.abort())
            page1.locator("#logout-btn").click()
            page1.locator("#sse-status", has_text="повторите").wait_for(timeout=5000)
            assert len(p1_logout_reqs) == 1, f"Expected 1 POST on first click, got {len(p1_logout_reqs)}"
            assert page1.locator("#messages-body tr[data-message-id]", has_text=init_subj).count() == 1
            assert not page1.locator("#logout-btn").is_disabled()
            page1.unroute("**/api/v1/logout")

            # 3. Second click -> exactly 1 new POST (total 2), tab1 & tab2 cleared, saved cookie 401
            p2_401_seen: list[int] = []
            page2.on("response", lambda r: p2_401_seen.append(r.status) if "/api/v1/messages" in r.url and r.status == 401 else None)

            t_click = time.monotonic()
            with page1.expect_response(lambda r: "/api/v1/logout" in r.url and r.request.method == "POST") as resp_info:
                page1.locator("#logout-btn").click()
            logout_resp = resp_info.value
            assert logout_resp.status == 200
            assert len(p1_logout_reqs) == 2, f"Expected 2 total POSTs after retry click, got {len(p1_logout_reqs)}"
            set_cookie_hdr = logout_resp.header_value("set-cookie") or ""
            assert "ferrum_session=" in set_cookie_hdr and "Max-Age=0" in set_cookie_hdr and "Path=/" in set_cookie_hdr

            page1.locator("#sse-status.disconnected", has_text="Вы вышли").wait_for(timeout=5000)
            page1.locator("#messages-body td.empty", has_text="Вы вышли").wait_for(timeout=5000)
            t_p1 = time.monotonic() - t_click
            assert page1.locator("#messages-body tr[data-message-id]").count() == 0

            page2.locator("#sse-status.disconnected", has_text="Сессия завершена").wait_for(timeout=40000)
            page2.locator("#messages-body td.empty", has_text="Сессия завершена").wait_for(timeout=5000)
            t_p2 = time.monotonic() - t_click
            assert page2.locator("#messages-body tr[data-message-id]").count() == 0
            assert len(p2_401_seen) >= 1
            print(
                f"[2. HTTPS Playwright logout] sse_reqs_before={len(p1_sse_reqs)}, "
                f"post_click1=1, post_click2=1 (total={len(p1_logout_reqs)}), "
                f"tab1_cleared_in={t_p1:.2f}s, tab2_cleared_in={t_p2:.2f}s"
            )

            # Saved pre-logout cookie tok_a -> 401 on API & SSE, 200 on repeat logout
            st_api_saved, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/messages",
                headers={"Cookie": f"ferrum_session={tok_a}"},
            )
            st_sse_saved, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/events",
                headers={"Cookie": f"ferrum_session={tok_a}"},
            )
            st_repeat_logout, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/logout",
                method="POST",
                headers={"Cookie": f"ferrum_session={tok_a}", "Origin": APP_ORIGIN},
            )
            assert st_api_saved == 401 and st_sse_saved == 401 and st_repeat_logout == 200
            print(f"[3. Saved cookie tok_a] API={st_api_saved}, SSE={st_sse_saved}, repeat_logout={st_repeat_logout}")

            # Independent session tok_b -> 200 and live SSE delivery
            st_b_api, _, _ = http_req(
                f"{APP_ORIGIN}/api/v1/messages",
                headers={"Cookie": f"ferrum_session={tok_b}"},
            )
            assert st_b_api == 200
            after_subj = f"LOGOUT-AFTER-{tag}"
            deliver_email(after_subj, "after@alpha.test", f"logout-after-{tag}@alpha.test")
            page_b.locator("#messages-body tr[data-message-id]", has_text=after_subj).wait_for(timeout=10000)
            print(f"[4. Independent session tok_b] API={st_b_api}, SSE delivered '{after_subj}'=True")

            ctx_a.close()
            ctx_b.close()
            browser.close()

        all_logs = "\n".join(app_proc.logs)
        assert tok_a not in all_logs and tok_b not in all_logs and tok_ref not in all_logs
        print("\nW1_LOGOUT_OK")
        return 0
    finally:
        if caddy_started:
            run_cmd(["docker", "rm", "-f", CADDY_CONTAINER], check=False)
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
