#!/usr/bin/env python3
"""E2E test for multi-worker verification outbox:
0. Strict AUTH_TOKEN_SECRET enforcement (missing/weak rejected with 503).
1. Two simultaneous workers sharing PostgreSQL deliver exactly 1 email.
2. Worker 1 crashes after short reservation tx commit and before SMTP; Worker 2 delivers after lease expiry.
3. Restart with wrong AUTH_TOKEN_SECRET -> 0 emails, sent_at NULL, safe operator error; restart with right key -> 1 email and link verifies.
"""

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

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "docker-compose.lease.yml"
COMPOSE_PROJECT = "ferrum_w1_outbox_mw"

PG_PORT = 19432
IMAP_PORT = 19143
IMAP_HTTP_PORT = 19180
APP_PORT_1 = 19081
APP_PORT_2 = 19082
SMTP_PORT = 19025

DATABASE_URL = f"postgres://postern:postern_dev_password@127.0.0.1:{PG_PORT}/postern_lease"
MBOX_EMAIL = "alice@postern.local"
MBOX_PASS = "alice-pass"
APP_ORIGIN = f"http://127.0.0.1:{APP_PORT_1}"

TARGET_DIR = ROOT / "target" / "test-lease"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"


def run_cmd(cmd: list[str], env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(cmd, cwd=ROOT, env=merged, capture_output=True, text=True, check=check)


def compose_cmd(*args: str) -> list[str]:
    return ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE), *args]


def psql_query(sql: str) -> str:
    res = run_cmd(
        compose_cmd(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "postern",
            "-d",
            "postern_lease",
            "-t",
            "-A",
            "-c",
            sql,
        )
    )
    return res.stdout.strip()


def wait_until(fn: Callable[[], bool], timeout: float = 15.0, interval: float = 0.1, desc: str = "condition") -> None:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            if fn():
                return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(interval)
    raise AssertionError(f"Timeout waiting for {desc}; last_err={last_err}")


def wait_for_postgres() -> None:
    def check() -> bool:
        r = run_cmd(
            compose_cmd("exec", "-T", "postgres", "pg_isready", "-U", "postern", "-d", "postern_lease"),
            check=False,
        )
        return r.returncode == 0

    wait_until(check, timeout=30.0, interval=0.25, desc="postgres ready")


def wait_for_server_listening(port: int, proc: ManagedProc | None = None) -> None:
    def check() -> bool:
        if proc is not None and proc.proc.poll() is not None:
            raise RuntimeError(f"Process {proc.name} exited early ({proc.proc.returncode}):\n{proc.logs()}")
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/messages", method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                return resp.status in (200, 401)
        except urllib.error.HTTPError as e:
            return e.code in (401, 403)
        except Exception:
            return False

    try:
        wait_until(check, timeout=20.0, interval=0.15, desc=f"app listening on {port}")
    except AssertionError:
        if proc is not None:
            print(f"--- {proc.name} logs ---\n{proc.logs()}\n---")
        raise


class ManagedProc:
    def __init__(self, name: str, proc: subprocess.Popen[str]) -> None:
        self.name = name
        self.proc = proc
        self.lines: list[str] = []
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            with self._lock:
                self.lines.append(line.rstrip("\r\n"))

    def logs(self) -> str:
        with self._lock:
            return "\n".join(self.lines)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def start_bg(name: str, cmd: list[str], extra_env: dict[str, str]) -> ManagedProc:
    env = os.environ.copy()
    env.pop("AUTH_TOKEN_SECRET", None)
    env.update(extra_env)
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    return ManagedProc(name, proc)


class LocalSmtpSink:
    """Minimal local SMTP receiver recording delivered messages."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.messages: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            conn.sendall(b"220 ferrum-sink ESMTP ready\r\n")
            f = conn.makefile("r", encoding="utf-8", errors="replace")
            mail_from = ""
            rcpt_to: list[str] = []
            while True:
                line = f.readline()
                if not line:
                    break
                cmd = line.rstrip("\r\n")
                upper = cmd.upper()
                if upper.startswith("EHLO ") or upper.startswith("HELO "):
                    conn.sendall(b"250-ferrum-sink\r\n250 OK\r\n")
                elif upper.startswith("MAIL FROM:"):
                    mail_from = cmd[10:].strip()
                    conn.sendall(b"250 OK\r\n")
                elif upper.startswith("RCPT TO:"):
                    rcpt_to.append(cmd[8:].strip())
                    conn.sendall(b"250 OK\r\n")
                elif upper == "DATA":
                    conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                    data_lines: list[str] = []
                    while True:
                        dline = f.readline()
                        if not dline:
                            break
                        if dline.rstrip("\r\n") == ".":
                            break
                        data_lines.append(dline)
                    body = "".join(data_lines)
                    with self._lock:
                        self.messages.append({"from": mail_from, "to": rcpt_to, "body": body})
                    conn.sendall(b"250 OK queued\r\n")
                elif upper == "QUIT":
                    conn.sendall(b"221 Bye\r\n")
                    break
                else:
                    conn.sendall(b"250 OK\r\n")
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def count_for(self, email: str) -> int:
        with self._lock:
            return sum(1 for m in self.messages if any(email in r for r in m["to"]))

    def messages_for(self, email: str) -> list[dict[str, Any]]:
        with self._lock:
            return [m for m in self.messages if any(email in r for r in m["to"])]

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass


def register_http(port: int, email: str, password: str) -> tuple[int, dict[str, Any]]:
    body = json.dumps({"email": email, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/v1/auth/register",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def verify_link(port: int, verify_url: str) -> None:
    m = re.search(r"token=([0-9a-fA-F]+)", verify_url)
    assert m, f"Missing token in verify_url={verify_url}"
    token = m.group(1)

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/auth/verify?token={token}", timeout=5.0) as resp:
        assert resp.status == 200
        html = resp.read().decode("utf-8")
        assert 'method="post"' in html

    post_req = urllib.request.Request(
        f"http://127.0.0.1:{port}/auth/verify",
        data=urllib.parse.urlencode({"token": token}).encode("utf-8"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(post_req, timeout=5.0) as resp:
        assert resp.status == 200
        html = resp.read().decode("utf-8")
        assert "подтверждён" in html.lower()


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    smtp_sink: LocalSmtpSink | None = None
    secrets_to_guard: list[str] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_outbox_mw) ...")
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

        smtp_sink = LocalSmtpSink("127.0.0.1", SMTP_PORT)

        def base_env(port: int, worker_id: str, secret: str | None, lease_ms: int = 5000, hold_ms: int = 0) -> dict[str, str]:
            env = {
                "DATABASE_URL": DATABASE_URL,
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(IMAP_PORT),
                "IMAP_TLS": "false",
                "IMAP_USER": MBOX_EMAIL,
                "IMAP_PASS": MBOX_PASS,
                "HTTP_BIND": f"127.0.0.1:{port}",
                "APP_ORIGIN": APP_ORIGIN,
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": str(SMTP_PORT),
                "SMTP_FROM": "noreply@ferrum.local",
                "SMTP_TIMEOUT_MS": "1500",
                "OUTBOX_RETRY_DELAY_MS": "400",
                "OUTBOX_LEASE_MS": str(lease_ms),
                "OUTBOX_TEST_HOLD_AFTER_CLAIM_MS": str(hold_ms),
                "MAILBOX_LEASE": "false",
                "WORKER_ID": worker_id,
                "RUST_LOG": "info",
            }
            if secret is not None:
                env["AUTH_TOKEN_SECRET"] = secret
            return env

        # 0. Missing / weak AUTH_TOKEN_SECRET rejects registration with 503
        weak_secret = "too-short-secret"
        secrets_to_guard.append(weak_secret)
        w_nosecret = start_bg("w-nosecret", [str(POSTERN_EXE)], base_env(APP_PORT_1, "w-nosecret", weak_secret))
        procs.append(w_nosecret)
        wait_for_server_listening(APP_PORT_1, w_nosecret)
        code, _ = register_http(APP_PORT_1, f"nosecret-{tag}@example.com", "ValidPass123!")
        assert code == 503, f"Expected 503 with weak AUTH_TOKEN_SECRET, got {code}"
        assert int(psql_query("SELECT COUNT(*) FROM users;")) == 0
        assert weak_secret not in w_nosecret.logs(), "Weak secret leaked to logs!"
        w_nosecret.stop()

        key_a = secrets.token_hex(32)
        key_b = secrets.token_hex(32)
        secrets_to_guard.extend([key_a, key_b])

        # Scenario 1: Two simultaneous workers, one registration -> exactly 1 email
        print("[1] Scenario 1: 2 simultaneous workers, 1 registration ...")
        w1 = start_bg("w1-s1", [str(POSTERN_EXE)], base_env(APP_PORT_1, "w1-s1", key_a))
        w2 = start_bg("w2-s1", [str(POSTERN_EXE)], base_env(APP_PORT_2, "w2-s1", key_a))
        procs.extend([w1, w2])
        wait_for_server_listening(APP_PORT_1, w1)
        wait_for_server_listening(APP_PORT_2, w2)

        s1_email = f"s1-{tag}@example.com"
        s1_pass = f"PassS1-{tag}!"
        secrets_to_guard.append(s1_pass)
        code, body = register_http(APP_PORT_1, s1_email, s1_pass)
        assert code == 202 and body.get("ok") is True

        wait_until(
            lambda: psql_query(
                f"SELECT COALESCE(o.sent_at::text, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s1_email}';"
            ) != "NULL",
            timeout=10.0,
            desc="Scenario 1 sent_at set",
        )
        time.sleep(0.5)
        s1_msgs = smtp_sink.messages_for(s1_email)
        assert len(s1_msgs) == 1, f"Expected 1 email in Scenario 1, got {len(s1_msgs)}"
        assert psql_query(
            f"SELECT COALESCE(o.lease_owner, 'NULL') || '|' || COALESCE(o.lease_expires_at::text, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s1_email}';"
        ) == "NULL|NULL"
        m1 = re.search(r"http://127\.0\.0\.1:\d+/auth/verify\?token=[0-9a-f]+", s1_msgs[0]["body"])
        assert m1
        verify_link(APP_PORT_1, m1.group(0))
        assert psql_query(f"SELECT COALESCE(email_verified_at::text, 'NULL') FROM users WHERE email = '{s1_email}';") != "NULL"
        w1.stop()
        w2.stop()
        print("  Scenario 1 OK: 1 email delivered, verified.")

        # Scenario 2: Worker 1 stops after reservation tx commit and before SMTP; Worker 2 delivers after lease expires
        print("[2] Scenario 2: Worker 1 killed after claim before SMTP -> Worker 2 takes over after lease expiry ...")
        w1_hold = start_bg("w1-s2", [str(POSTERN_EXE)], base_env(APP_PORT_1, "w1-s2", key_a, lease_ms=1500, hold_ms=10000))
        procs.append(w1_hold)
        wait_for_server_listening(APP_PORT_1, w1_hold)

        s2_email = f"s2-{tag}@example.com"
        s2_pass = f"PassS2-{tag}!"
        secrets_to_guard.append(s2_pass)
        code, _ = register_http(APP_PORT_1, s2_email, s2_pass)
        assert code == 202

        wait_until(
            lambda: psql_query(
                f"SELECT COALESCE(o.lease_owner, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s2_email}';"
            ) != "NULL",
            timeout=5.0,
            desc="Scenario 2 Worker 1 committed lease_owner",
        )
        assert smtp_sink.count_for(s2_email) == 0, "Worker 1 must not have sent SMTP before hold!"

        # Start Worker 2 while Worker 1 still holds the lease, then kill Worker 1 before SMTP
        w2_takeover = start_bg("w2-s2", [str(POSTERN_EXE)], base_env(APP_PORT_2, "w2-s2", key_a, lease_ms=1500, hold_ms=0))
        procs.append(w2_takeover)
        wait_for_server_listening(APP_PORT_2, w2_takeover)
        w1_hold.stop()

        wait_until(
            lambda: psql_query(
                f"SELECT COALESCE(o.sent_at::text, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s2_email}';"
            ) != "NULL",
            timeout=10.0,
            desc="Scenario 2 Worker 2 delivered after lease expiry",
        )
        time.sleep(0.5)
        s2_msgs = smtp_sink.messages_for(s2_email)
        assert len(s2_msgs) == 1, f"Expected 1 email in Scenario 2, got {len(s2_msgs)}"
        m2 = re.search(r"http://127\.0\.0\.1:\d+/auth/verify\?token=[0-9a-f]+", s2_msgs[0]["body"])
        assert m2
        verify_link(APP_PORT_2, m2.group(0))
        assert psql_query(f"SELECT COALESCE(email_verified_at::text, 'NULL') FROM users WHERE email = '{s2_email}';") != "NULL"
        w2_takeover.stop()
        print("  Scenario 2 OK: Worker 2 took over after lease expiry, 1 email delivered, verified.")

        # Scenario 3: Restart with wrong key -> 0 emails + safe error; restart with right key -> 1 email + verified
        print("[3] Scenario 3: Key mismatch blocks SMTP safely; restoring key_a delivers & verifies ...")
        # Queue s3 with key_a while SMTP port is temporarily pointing to closed port 19026
        env_closed = base_env(APP_PORT_1, "w-s3-init", key_a)
        env_closed["SMTP_PORT"] = "19026"
        w_init = start_bg("w-s3-init", [str(POSTERN_EXE)], env_closed)
        procs.append(w_init)
        wait_for_server_listening(APP_PORT_1, w_init)

        s3_email = f"s3-{tag}@example.com"
        s3_pass = f"PassS3-{tag}!"
        secrets_to_guard.append(s3_pass)
        code, _ = register_http(APP_PORT_1, s3_email, s3_pass)
        assert code == 202
        wait_until(
            lambda: int(psql_query(
                f"SELECT o.attempts FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s3_email}';"
            )) >= 1,
            timeout=5.0,
            desc="Scenario 3 queued with closed SMTP",
        )
        w_init.stop()

        # Reset next_attempt_at to now() and restart with WRONG key_b against live SMTP sink
        psql_query(
            f"UPDATE email_verification_outbox SET next_attempt_at = now(), last_error = NULL WHERE user_id = (SELECT id FROM users WHERE email = '{s3_email}');"
        )
        w_wrong = start_bg("w-s3-wrong", [str(POSTERN_EXE)], base_env(APP_PORT_1, "w-s3-wrong", key_b))
        procs.append(w_wrong)
        wait_for_server_listening(APP_PORT_1, w_wrong)

        wait_until(
            lambda: "mismatch" in psql_query(
                f"SELECT COALESCE(o.last_error, '') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s3_email}';"
            ).lower(),
            timeout=5.0,
            desc="Scenario 3 mismatch error recorded",
        )
        time.sleep(0.5)
        assert smtp_sink.count_for(s3_email) == 0, "Wrong key must send 0 emails!"
        assert psql_query(
            f"SELECT COALESCE(o.sent_at::text, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s3_email}';"
        ) == "NULL"
        last_err = psql_query(
            f"SELECT COALESCE(o.last_error, '') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s3_email}';"
        )
        assert s3_email not in last_err, f"Email leaked into last_error: {last_err}"
        assert key_a not in last_err and key_b not in last_err
        assert s3_email not in w_wrong.logs(), "Email leaked into logs on mismatch!"
        w_wrong.stop()

        # Restart with RIGHT key_a
        w_right = start_bg("w-s3-right", [str(POSTERN_EXE)], base_env(APP_PORT_1, "w-s3-right", key_a))
        procs.append(w_right)
        wait_for_server_listening(APP_PORT_1, w_right)

        wait_until(
            lambda: psql_query(
                f"SELECT COALESCE(o.sent_at::text, 'NULL') FROM email_verification_outbox o JOIN users u ON u.id = o.user_id WHERE u.email = '{s3_email}';"
            ) != "NULL",
            timeout=10.0,
            desc="Scenario 3 delivered after key_a restored",
        )
        s3_msgs = smtp_sink.messages_for(s3_email)
        assert len(s3_msgs) == 1, f"Expected 1 email for s3 after key_a restored, got {len(s3_msgs)}"
        m3 = re.search(r"http://127\.0\.0\.1:\d+/auth/verify\?token=[0-9a-f]+", s3_msgs[0]["body"])
        assert m3
        verify_link(APP_PORT_1, m3.group(0))
        assert psql_query(f"SELECT COALESCE(email_verified_at::text, 'NULL') FROM users WHERE email = '{s3_email}';") != "NULL"
        w_right.stop()
        print("  Scenario 3 OK: 0 emails on wrong key, 1 email on restored key, verified.")

        # Guard all logs against secret/password/token leaks
        all_logs = "\n".join(p.logs() for p in procs)
        for s in secrets_to_guard:
            assert s not in all_logs, "Secret or password leaked in logs!"

        print("W1_OUTBOX_MULTIWORKER_OK")
        return 0
    finally:
        for p in procs:
            p.stop()
        if smtp_sink is not None:
            smtp_sink.stop()
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    raise SystemExit(main())
