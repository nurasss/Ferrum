#!/usr/bin/env python3
"""E2E upgrade test for 0004 -> 0005 on populated PostgreSQL (clean upgrade & case-conflict guard)."""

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
COMPOSE_PROJECT = "ferrum_w1_upg0005"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
BASE_DB_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}"

IMAP_PORT = 19975
IMAP_HTTP_PORT = 20001
APP_BOOT_PORT = 19935
APP_UPG_PORT = 19936

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"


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


def psql_query(sql: str, db: str = PG_DB) -> str:
    res = run_cmd(
        compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", db, "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql)
    )
    return res.stdout.strip()


def apply_sql_file(db: str, path: Path) -> None:
    res = subprocess.run(
        compose_cmd("exec", "-T", "postgres", "psql", "-U", PG_USER, "-d", db, "-v", "ON_ERROR_STOP=1"),
        cwd=str(ROOT),
        input=path.read_text(encoding="utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    if res.returncode != 0:
        raise RuntimeError(f"Failed applying {path} to {db}:\n{res.stdout}")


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


def http_req(url: str, method: str = "GET", body_bytes: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body_bytes, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def seed_0004_schema(db_name: str, mig_rows_1_to_4: str) -> None:
    psql_query(f"DROP DATABASE IF EXISTS {db_name};")
    psql_query(f"CREATE DATABASE {db_name};")
    for m in ("0001_init.sql", "0002_mailbox_lease.sql", "0003_mailbox_identity.sql", "0004_users_and_sessions.sql"):
        apply_sql_file(db_name, ROOT / "migrations" / m)
    psql_query(
        "CREATE TABLE IF NOT EXISTS _sqlx_migrations ("
        "version BIGINT PRIMARY KEY, description TEXT NOT NULL, "
        "installed_on TIMESTAMPTZ NOT NULL DEFAULT now(), success BOOLEAN NOT NULL, "
        "checksum BYTEA NOT NULL, execution_time BIGINT NOT NULL);",
        db=db_name,
    )
    for ln in mig_rows_1_to_4.splitlines():
        v_s, desc, ck, et = ln.split("|")
        psql_query(
            f"INSERT INTO _sqlx_migrations (version, description, success, checksum, execution_time) "
            f"VALUES ({v_s}, '{desc}', true, decode('{ck}', 'hex'), {et});",
            db=db_name,
        )


def main() -> int:
    tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_w1_upg0005) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        imap_proc = start_bg(
            "imap-bench",
            [str(IMAP_BENCH_EXE)],
            {"BENCH_IMAP_BIND": f"127.0.0.1:{IMAP_PORT}", "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP_HTTP_PORT}"},
        )
        procs.append(imap_proc)
        wait_until(lambda: http_req(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status")[0] == 200, timeout=10.0, desc="imap ready")

        base_env = {
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": str(IMAP_PORT),
            "IMAP_TLS": "false",
            "IMAP_PASS": "upg-pass",
            "MAILBOX_LEASE": "false",
            "RUST_LOG": "info",
        }

        # Bootstrap genuine SQLx migration checksums for versions 1..4
        app_boot = start_bg(
            "app-boot",
            [str(POSTERN_EXE)],
            {**base_env, "DATABASE_URL": f"{BASE_DB_URL}/{PG_DB}", "IMAP_USER": "boot@postern.local", "HTTP_BIND": f"127.0.0.1:{APP_BOOT_PORT}"},
        )
        procs.append(app_boot)
        wait_for_server_listening(APP_BOOT_PORT)
        kill_proc(app_boot)
        procs.remove(app_boot)

        mig_rows = psql_query(
            "SELECT version, description, encode(checksum, 'hex'), execution_time "
            "FROM _sqlx_migrations WHERE version BETWEEN 1 AND 4 ORDER BY version;"
        )

        # ---------------- SCENARIO 1: Clean 0004 -> 0005 upgrade ----------------
        db_ok = "postern_upg0005_ok"
        seed_0004_schema(db_ok, mig_rows)
        tok_pre = f"tok-pre-0005-{tag}"
        psql_query(
            "INSERT INTO users (id, email) VALUES (10, 'existing@postern.local'); "
            f"INSERT INTO mailboxes (id, email, imap_host, imap_port, user_id) VALUES (20, 'existing@postern.local', '127.0.0.1', {IMAP_PORT}, 10); "
            "INSERT INTO folders (id, mailbox_id, name, uidvalidity, last_synced_uid) VALUES (30, 20, 'INBOX', 1796456000, 5); "
            "INSERT INTO messages (id, mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at) "
            "VALUES (40, 20, 30, 1796456000, 5, '<pre-0005@postern.local>', 'PRE-0005-MSG', 's@postern.local', now()); "
            f"INSERT INTO sessions (id, user_id, token_hash, expires_at) VALUES (50, 10, sha256(convert_to('{tok_pre}', 'UTF8')), now() + interval '1 hour'); "
            "SELECT setval('users_id_seq', 10, true); SELECT setval('mailboxes_id_seq', 20, true); "
            "SELECT setval('folders_id_seq', 30, true); SELECT setval('messages_id_seq', 40, true); SELECT setval('sessions_id_seq', 50, true);",
            db=db_ok,
        )

        app_upg = start_bg(
            "app-upg-ok",
            [str(POSTERN_EXE)],
            {**base_env, "DATABASE_URL": f"{BASE_DB_URL}/{db_ok}", "IMAP_USER": "existing@postern.local", "HTTP_BIND": f"127.0.0.1:{APP_UPG_PORT}"},
        )
        procs.append(app_upg)
        wait_for_server_listening(APP_UPG_PORT)

        mig5_ok = psql_query("SELECT version || '|' || success FROM _sqlx_migrations WHERE version = 5;", db=db_ok)
        assert mig5_ok == "5|true", f"Expected migration 5 applied, got {mig5_ok!r}"

        ids_after = psql_query(
            "SELECT u.id || '|' || mb.id || '|' || f.id || '|' || m.id || '|' || s.id "
            "FROM users u JOIN mailboxes mb ON mb.user_id = u.id "
            "JOIN folders f ON f.mailbox_id = mb.id "
            "JOIN messages m ON m.folder_id = f.id "
            "JOIN sessions s ON s.user_id = u.id "
            "WHERE u.email = 'existing@postern.local';",
            db=db_ok,
        )
        assert ids_after == "10|20|30|40|50", f"IDs changed after 0005 upgrade: {ids_after!r}"

        st_msg, body_msg = http_req(
            f"http://127.0.0.1:{APP_UPG_PORT}/api/v1/messages",
            headers={"Cookie": f"ferrum_session={tok_pre}"},
        )
        msgs = json.loads(body_msg)
        assert st_msg == 200 and len(msgs) == 1 and msgs[0]["id"] == 40 and msgs[0]["subject"] == "PRE-0005-MSG"

        # Duplicate registration of existing@postern.local must NOT set a password
        st_dup, _ = http_req(
            f"http://127.0.0.1:{APP_UPG_PORT}/api/v1/auth/register",
            method="POST",
            body_bytes=json.dumps({"email": "existing@postern.local", "password": "NewAttemptPassword123!"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert st_dup == 202
        pw_after_dup = psql_query("SELECT COALESCE(password_hash, 'NULL') FROM users WHERE id = 10;", db=db_ok)
        assert pw_after_dup == "NULL", f"Duplicate register overwrote password_hash: {pw_after_dup!r}"
        kill_proc(app_upg)
        procs.remove(app_upg)
        print(f"[1. Clean 0004->0005] ids_preserved=10|20|30|40|50, old_cookie_msg={st_msg} ('{msgs[0]['subject']}'), dup_reg_pw_preserved=NULL")

        # ---------------- SCENARIO 2: Case-conflict 0004 -> 0005 ----------------
        db_conf = "postern_upg0005_conflict"
        seed_0004_schema(db_conf, mig_rows)
        psql_query(
            "INSERT INTO users (id, email) VALUES (101, 'Alice@example.test'), (102, 'alice@example.test'); "
            f"INSERT INTO mailboxes (id, email, imap_host, imap_port, user_id) VALUES "
            f"(201, 'mbox-alice@postern.local', '127.0.0.1', {IMAP_PORT}, 101), "
            f"(202, 'mbox-alice-low@postern.local', '127.0.0.1', {IMAP_PORT}, 102); "
            f"INSERT INTO sessions (id, user_id, token_hash, expires_at) VALUES "
            f"(301, 101, sha256(convert_to('tok-c1-{tag}', 'UTF8')), now() + interval '1 hour'), "
            f"(302, 102, sha256(convert_to('tok-c2-{tag}', 'UTF8')), now() + interval '1 hour');",
            db=db_conf,
        )

        app_conf = start_bg(
            "app-upg-conflict",
            [str(POSTERN_EXE)],
            {**base_env, "DATABASE_URL": f"{BASE_DB_URL}/{db_conf}", "IMAP_USER": "mbox-alice@postern.local", "HTTP_BIND": f"127.0.0.1:{APP_UPG_PORT}"},
        )
        procs.append(app_conf)
        rc_conf = app_conf.proc.wait(timeout=15)
        time.sleep(0.1)
        conf_logs = "\n".join(app_conf.logs)
        assert rc_conf != 0, "Expected non-zero exit when case-insensitive user email conflict exists"
        assert "Migration 0005 blocked" in conf_logs and "[101, 102]" in conf_logs, (
            f"Missing clear ID-based diagnostic in logs:\n{conf_logs}"
        )
        assert "alice@example.test" not in conf_logs and "Alice@example.test" not in conf_logs, (
            f"Email leaked into 0005 conflict diagnostic:\n{conf_logs}"
        )

        max_ver = int(psql_query("SELECT MAX(version) FROM _sqlx_migrations;", db=db_conf))
        assert max_ver == 4, f"Expected schema to remain at version 4, got {max_ver}"
        users_preserved = psql_query("SELECT id || '|' || email FROM users ORDER BY id;", db=db_conf).splitlines()
        mboxes_preserved = psql_query("SELECT id || '|' || user_id FROM mailboxes ORDER BY id;", db=db_conf).splitlines()
        sess_preserved = psql_query("SELECT id || '|' || user_id FROM sessions ORDER BY id;", db=db_conf).splitlines()
        assert users_preserved == ["101|Alice@example.test", "102|alice@example.test"]
        assert mboxes_preserved == ["201|101", "202|102"]
        assert sess_preserved == ["301|101", "302|102"]
        print(f"[2. Case-conflict 0004->0005] rc={rc_conf}, schema_version={max_ver}, users={users_preserved}, mboxes={mboxes_preserved}, sessions={sess_preserved}")

        print("\nW1_UPGRADE_0005_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
