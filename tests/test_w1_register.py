#!/usr/bin/env python3
"""E2E test for FR-AUTH-01: async outbox, hung SMTP timeout, restart recovery, and verify."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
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
COMPOSE_PROJECT = "ferrum_w1_register"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19974
IMAP_HTTP_PORT = 19999
APP_PORT = 19933
SMTP_PORT = 19925
APP_ORIGIN = f"http://127.0.0.1:{APP_PORT}"

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

MBOX_EMAIL = "reg-mbox@postern.local"
PASS = "w1-reg-pass"


class ManagedProc:
    def __init__(self, name: str, proc: subprocess.Popen[str], logs: list[str]) -> None:
        self.name = name
        self.proc = proc
        self.logs = logs


class HangingSmtpServer:
    """Accepts TCP connections on SMTP port and stays completely silent."""

    def __init__(self, host: str, port: int) -> None:
        self.accepted = threading.Event()
        self._stop = threading.Event()
        self._conns: list[socket.socket] = []
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._conns.append(conn)
            self.accepted.set()

    def close(self) -> None:
        self._stop.set()
        for c in self._conns:
            try:
                c.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass


class LocalSmtpSink:
    """Minimal local plain-SMTP receiver capturing delivered messages in memory."""

    def __init__(self, host: str, port: int) -> None:
        self.messages: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind((host, port))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(5.0)
            f = conn.makefile("rwb")
            f.write(b"220 ferrum-test-smtp ESMTP\r\n")
            f.flush()
            mail_from = ""
            rcpt_to: list[str] = []
            while True:
                raw = f.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                upper = line.upper()
                if upper.startswith("EHLO") or upper.startswith("HELO"):
                    f.write(b"250-ferrum-test-smtp\r\n250 OK\r\n")
                    f.flush()
                elif upper.startswith("MAIL FROM:"):
                    mail_from = line[10:].strip()
                    f.write(b"250 OK\r\n")
                    f.flush()
                elif upper.startswith("RCPT TO:"):
                    rcpt_to.append(line[8:].strip().strip("<>"))
                    f.write(b"250 OK\r\n")
                    f.flush()
                elif upper == "DATA":
                    f.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    f.flush()
                    body_lines: list[str] = []
                    while True:
                        dline = f.readline()
                        if not dline:
                            break
                        text = dline.decode("utf-8", errors="replace").rstrip("\r\n")
                        if text == ".":
                            break
                        body_lines.append(text)
                    with self._lock:
                        self.messages.append({
                            "mail_from": mail_from,
                            "rcpt_to": list(rcpt_to),
                            "body": "\n".join(body_lines),
                        })
                    f.write(b"250 Queued\r\n")
                    f.flush()
                elif upper == "QUIT":
                    f.write(b"221 Bye\r\n")
                    f.flush()
                    break
                else:
                    f.write(b"250 OK\r\n")
                    f.flush()

    def get_for(self, rcpt: str) -> dict[str, Any] | None:
        with self._lock:
            for m in self.messages:
                if rcpt in m["rcpt_to"]:
                    return m
            return None

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass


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


def http_req(
    url: str,
    method: str = "GET",
    body_bytes: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, data=body_bytes, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8", errors="replace")


def register_http(email: str, password: str) -> tuple[int, dict[str, str], str]:
    return http_req(
        f"{APP_ORIGIN}/api/v1/auth/register",
        method="POST",
        body_bytes=json.dumps({"email": email, "password": password}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    hang_smtp: HangingSmtpServer | None = None
    smtp_sink: LocalSmtpSink | None = None
    secrets_to_guard: list[str] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_register) ...")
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

        auth_secret = secrets.token_hex(32)
        secrets_to_guard.append(auth_secret)
        app_env = {
            "DATABASE_URL": DATABASE_URL,
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": str(IMAP_PORT),
            "IMAP_TLS": "false",
            "IMAP_USER": MBOX_EMAIL,
            "IMAP_PASS": PASS,
            "HTTP_BIND": f"127.0.0.1:{APP_PORT}",
            "APP_ORIGIN": APP_ORIGIN,
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": str(SMTP_PORT),
            "SMTP_FROM": "noreply@ferrum.local",
            "SMTP_TIMEOUT_MS": "1500",
            "OUTBOX_RETRY_DELAY_MS": "1000",
            "AUTH_TOKEN_SECRET": auth_secret,
            "MAILBOX_LEASE": "false",
            "WORKER_ID": "w-reg",
            "RUST_LOG": "info",
        }
        app_proc = start_bg("app-reg", [str(POSTERN_EXE)], app_env)
        procs.append(app_proc)
        wait_for_server_listening(APP_PORT)

        # Seed existing user + mailbox owner + active session
        tok_existing = f"tok-existing-{tag}"
        psql_query(
            "INSERT INTO users (email) VALUES ('existing@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'existing@postern.local') WHERE email = '{MBOX_EMAIL}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'existing@postern.local'), sha256(convert_to('{tok_existing}', 'UTF8')), now() + interval '1 hour');"
        )

        # 1. Validation & SMTP unreachable (port closed): register returns 202 and queues outbox job
        assert register_http("bad-email", "ValidPass123!")[0] == 400
        assert register_http(f"short-{tag}@example.com", "short")[0] == 400

        unavail_email = f"unavail-{tag}@example.com"
        unavail_pass = f"UnavailPass-{tag}!"
        secrets_to_guard.append(unavail_pass)
        st_unavail, hdrs_unavail, body_unavail = register_http(unavail_email, unavail_pass)
        assert st_unavail == 202 and "set-cookie" not in hdrs_unavail
        wait_until(
            lambda: int(psql_query(
                f"SELECT attempts FROM email_verification_outbox o JOIN users u ON u.id = o.user_id "
                f"WHERE u.email = '{unavail_email}' AND o.sent_at IS NULL;"
            )) >= 1,
            timeout=5.0,
            desc="outbox records failed attempt when SMTP unreachable",
        )
        print(f"[1. SMTP unreachable] register={st_unavail}, outbox=pending_retry")

        # 2. Hung SMTP: accepts TCP and stays silent -> register returns 202 immediately, 0 idle-in-tx in PG
        hang_smtp = HangingSmtpServer("127.0.0.1", SMTP_PORT)
        alice_email = f"alice-{tag}@example.com"
        alice_pass = f"AliceSecret-{tag}!"
        secrets_to_guard.append(alice_pass)

        t0 = time.monotonic()
        st_reg, hdrs_reg, body_reg = register_http(alice_email, alice_pass)
        reg_elapsed = time.monotonic() - t0
        assert st_reg == 202 and reg_elapsed < 1.0, f"Expected fast 202, got {st_reg} in {reg_elapsed:.2f}s"
        assert "set-cookie" not in hdrs_reg

        assert hang_smtp.accepted.wait(timeout=5.0), "Outbox worker did not connect to hung SMTP"
        idle_in_tx = int(psql_query(
            "SELECT COUNT(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid() "
            "AND state LIKE 'idle in transaction%';"
        ))
        assert idle_in_tx == 0, f"Found {idle_in_tx} idle-in-transaction connections while SMTP hung!"

        # Wait for 1500ms SMTP timeout to record retry in outbox
        wait_until(
            lambda: "timed out" in psql_query(
                f"SELECT COALESCE(last_error, '') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id "
                f"WHERE u.email = '{alice_email}' AND o.sent_at IS NULL;"
            ),
            timeout=6.0,
            desc="outbox records SMTP timeout",
        )
        alice_id = int(psql_query(f"SELECT id FROM users WHERE email = '{alice_email}';"))
        print(f"[2. Hung SMTP] register={st_reg} ({reg_elapsed:.2f}s), pg_idle_in_tx={idle_in_tx}, outbox_timeout_recorded=True")

        # 3. Restart Ferrum + start working SMTP -> outbox delivers email without re-registration
        logs_before_restart = list(app_proc.logs)
        kill_proc(app_proc)
        procs.remove(app_proc)
        hang_smtp.close()
        hang_smtp = None

        smtp_sink = LocalSmtpSink("127.0.0.1", SMTP_PORT)
        app_proc = start_bg("app-reg-restarted", [str(POSTERN_EXE)], app_env)
        procs.append(app_proc)
        wait_for_server_listening(APP_PORT)

        msg = wait_until(lambda: smtp_sink.get_for(alice_email), timeout=10.0, desc="restarted Ferrum delivers Alice email")
        wait_until(
            lambda: psql_query(f"SELECT COALESCE(sent_at::text, 'NULL') FROM email_verification_outbox WHERE user_id = {alice_id};") != "NULL",
            timeout=5.0,
            desc="outbox marked sent_at",
        )

        m_link = re.search(rf"({re.escape(APP_ORIGIN)}/auth/verify\?token=([0-9a-f]+))", msg["body"])
        assert m_link is not None
        verify_url = m_link.group(1)
        verify_token = m_link.group(2)
        secrets_to_guard.append(verify_token)

        # Ensure raw token is NOT stored in PostgreSQL
        assert int(psql_query(f"SELECT COUNT(*) FROM email_verification_tokens WHERE encode(token_hash, 'hex') = '{verify_token}';")) == 0
        assert int(psql_query(f"SELECT COUNT(*) FROM email_verification_outbox WHERE encode(token_nonce, 'hex') = '{verify_token}';")) == 0

        # 4. Scanner GET + Playwright click POST /auth/verify -> confirmed, no session cookie
        st_get, hdrs_get, body_get = http_req(verify_url, method="GET")
        assert st_get == 200 and "set-cookie" not in hdrs_get and "Подтвердить почту" in body_get
        assert psql_query(f"SELECT COALESCE(email_verified_at::text, 'NULL') FROM users WHERE id = {alice_id};") == "NULL"

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            ctx = browser.new_context()
            page = ctx.new_page()
            page.goto(verify_url, wait_until="domcontentloaded")
            with page.expect_response(lambda r: "/auth/verify" in r.url and r.request.method == "POST") as post_info:
                page.locator("button[type='submit']", has_text="Подтвердить почту").click()
            post_resp = post_info.value
            assert post_resp.status == 200 and post_resp.header_value("set-cookie") is None
            page.locator("h1", has_text="Почта подтверждена").wait_for(timeout=5000)
            assert len(ctx.cookies()) == 0
            ctx.close()
            browser.close()

        assert psql_query(f"SELECT COALESCE(email_verified_at::text, 'NULL') FROM users WHERE id = {alice_id};") != "NULL"
        assert psql_query(f"SELECT COALESCE(used_at::text, 'NULL') FROM email_verification_tokens WHERE user_id = {alice_id};") != "NULL"

        # 5. Reuse & duplicate registration
        st_reuse, hdrs_reuse, _ = http_req(
            f"{APP_ORIGIN}/auth/verify",
            method="POST",
            body_bytes=f"token={verify_token}".encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": APP_ORIGIN},
        )
        assert st_reuse == 400 and "set-cookie" not in hdrs_reuse

        alice_hash_before = psql_query(f"SELECT password_hash FROM users WHERE id = {alice_id};")
        dup_pass = f"OtherPass-{tag}-999!"
        secrets_to_guard.append(dup_pass)
        st_dup, hdrs_dup, body_dup = register_http(alice_email.upper(), dup_pass)
        assert st_dup == st_reg and body_dup == body_reg and "set-cookie" not in hdrs_dup
        assert psql_query(f"SELECT password_hash FROM users WHERE id = {alice_id};") == alice_hash_before
        assert int(psql_query(f"SELECT COUNT(*) FROM email_verification_outbox WHERE user_id = {alice_id};")) == 1
        print(f"[3. Restart + SMTP recovery + verify] delivered=True, get={st_get}, post=200, reuse={st_reuse}, dup={st_dup} (no_dup_job=True)")

        all_logs = "\n".join(logs_before_restart + app_proc.logs)
        for sec in secrets_to_guard:
            assert sec not in all_logs, "Password or full verification token leaked into logs!"

        print("\nW1_REGISTER_OK")
        return 0
    finally:
        if hang_smtp is not None:
            hang_smtp.close()
        if smtp_sink is not None:
            smtp_sink.close()
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
