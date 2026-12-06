#!/usr/bin/env python3
"""Isolated W1 regression test for server-side session & mailbox-owner authorization.

Verifies:
  1. Upgrade from populated 0001..0003 schema -> 0004_users_and_sessions.sql:
     existing mailbox & message are preserved with user_id=NULL, and protected
     routes (/api/v1/messages, /api/v1/events) reject even a valid session (403).
  2. Real HTTP matrix on app-A (owner user-A) and app-B (owner user-B):
     - No cookie -> 401 (API & SSE)
     - Unknown token -> 401 (API & SSE)
     - Expired session -> 401 (API & SSE)
     - Revoked session -> 401 (API & SSE)
     - Valid session A on app-A -> 200 (API returns A's mail; SSE delivers A's event)
     - Valid session A on app-B -> 403 (API & SSE, no data, no stream opened)
     - Valid session on unowned mailbox (user_id IS NULL) -> 403 (API & SSE)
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
COMPOSE_PROJECT = "ferrum_w1_auth"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19843
IMAP_HTTP_PORT = 19880
APP_A_PORT = 19801
APP_B_PORT = 19802
APP_LEG_PORT = 19803

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

USER_A_MBOX = "mbox-a@postern.local"
USER_B_MBOX = "mbox-b@postern.local"
LEGACY_MBOX = "legacy@postern.local"
PASS = "w1-auth-pass"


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
        raise RuntimeError(f"Failed applying {path}:\n{res.stdout}")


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


def http_status_and_body(url: str, cookie_token: str | None = None) -> tuple[int, str]:
    headers = {}
    if cookie_token is not None:
        headers["Cookie"] = f"ferrum_session={cookie_token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def wait_for_server_listening(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st, _ = http_status_and_body(f"http://127.0.0.1:{port}/api/v1/messages")
            if st in (200, 401, 403):
                return
        except Exception:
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


def start_sse_collector(
    port: int,
    cookie_token: str,
    stop_ev: threading.Event,
    connected_ev: threading.Event,
    events_out: list[tuple[str, str]],
    errors_out: list[Exception],
    closed_ev: threading.Event | None = None,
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
                        if closed_ev is not None:
                            closed_ev.set()
                        elif not stop_ev.is_set():
                            raise EOFError("Premature EOF")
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

        print("[0] Starting isolated PostgreSQL (ferrum_w1_auth) ...")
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
            lambda: http_status_and_body(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status")[0] == 200,
            timeout=10.0,
            desc="imap-bench ready",
        )

        # ---------------- PART 1: Pre-0004 populated DB -> 0004 upgrade & unowned mailbox ----------------
        print("\n=== PART 1: Upgrade populated 0001..0003 DB -> 0004 & unowned mailbox ===")
        base_env = {
            "DATABASE_URL": DATABASE_URL,
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": str(IMAP_PORT),
            "IMAP_TLS": "false",
            "IMAP_PASS": PASS,
            "MAILBOX_LEASE": "false",
            "RUST_LOG": "info",
        }
        # First start a bootstrap process to populate genuine _sqlx_migrations for 1..3, or apply 0001..0003
        # directly on a second DB 'postern_upgrade_w1'. Let's use postern_upgrade_w1 for Part 1!
        app_a = start_bg(
            "app-A",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "w-a", "IMAP_USER": USER_A_MBOX, "HTTP_BIND": f"127.0.0.1:{APP_A_PORT}"},
        )
        procs.append(app_a)
        wait_for_server_listening(APP_A_PORT)

        app_b = start_bg(
            "app-B",
            [str(POSTERN_EXE)],
            {**base_env, "WORKER_ID": "w-b", "IMAP_USER": USER_B_MBOX, "HTTP_BIND": f"127.0.0.1:{APP_B_PORT}"},
        )
        procs.append(app_b)
        wait_for_server_listening(APP_B_PORT)

        # Create upgrade DB at version 3
        upg_db = "postern_upgrade_w1"
        upg_url = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{upg_db}"
        psql_query(f"DROP DATABASE IF EXISTS {upg_db};")
        psql_query(f"CREATE DATABASE {upg_db};")
        for m in ("0001_init.sql", "0002_mailbox_lease.sql", "0003_mailbox_identity.sql"):
            apply_sql_file(upg_db, ROOT / "migrations" / m)
        mig_rows = psql_query(
            "SELECT version, description, encode(checksum, 'hex'), execution_time "
            "FROM _sqlx_migrations WHERE version IN (1, 2, 3) ORDER BY version;"
        )
        psql_query(
            "CREATE TABLE IF NOT EXISTS _sqlx_migrations ("
            "version BIGINT PRIMARY KEY, description TEXT NOT NULL, "
            "installed_on TIMESTAMPTZ NOT NULL DEFAULT now(), success BOOLEAN NOT NULL, "
            "checksum BYTEA NOT NULL, execution_time BIGINT NOT NULL);",
            db=upg_db,
        )
        for ln in mig_rows.splitlines():
            v_s, desc, ck, et = ln.split("|")
            psql_query(
                f"INSERT INTO _sqlx_migrations (version, description, success, checksum, execution_time) "
                f"VALUES ({v_s}, '{desc}', true, decode('{ck}', 'hex'), {et});",
                db=upg_db,
            )
        psql_query(
            f"INSERT INTO mailboxes (id, email, imap_host, imap_port) VALUES (7, '{LEGACY_MBOX}', '127.0.0.1', {IMAP_PORT}); "
            "INSERT INTO folders (id, mailbox_id, name, uidvalidity, last_synced_uid) VALUES (17, 7, 'INBOX', 1796456000, 3); "
            "INSERT INTO messages (mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at) "
            "VALUES (7, 17, 1796456000, 3, '<legacy-w1@postern.local>', 'LEGACY-W1', 'old@postern.local', now()); "
            "SELECT setval('mailboxes_id_seq', 7, true); SELECT setval('folders_id_seq', 17, true);",
            db=upg_db,
        )

        app_leg = start_bg(
            "app-legacy",
            [str(POSTERN_EXE)],
            {**base_env, "DATABASE_URL": upg_url, "WORKER_ID": "w-leg", "IMAP_USER": LEGACY_MBOX, "HTTP_BIND": f"127.0.0.1:{APP_LEG_PORT}"},
        )
        procs.append(app_leg)
        wait_for_server_listening(APP_LEG_PORT)

        leg_row = psql_query(
            f"SELECT id, COALESCE(user_id::text, 'NULL') FROM mailboxes WHERE email='{LEGACY_MBOX}';",
            db=upg_db,
        )
        leg_msg_cnt = int(psql_query("SELECT COUNT(*) FROM messages WHERE mailbox_id=7 AND message_id='<legacy-w1@postern.local>';", db=upg_db))
        assert leg_row == "7|NULL" and leg_msg_cnt == 1, f"Unexpected legacy state: {leg_row}, {leg_msg_cnt}"

        # Create a valid session in upg_db (user has NO ownership of mailbox 7)
        tok_leg = f"tok-leg-{tag}"
        psql_query(
            "INSERT INTO users (email) VALUES ('other-user@postern.local'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES (1, sha256(convert_to('{tok_leg}', 'UTF8')), now() + interval '1 hour');",
            db=upg_db,
        )
        st_leg_api, body_leg_api = http_status_and_body(f"http://127.0.0.1:{APP_LEG_PORT}/api/v1/messages", tok_leg)
        st_leg_sse, body_leg_sse = http_status_and_body(f"http://127.0.0.1:{APP_LEG_PORT}/api/v1/events", tok_leg)
        assert st_leg_api == 403 and body_leg_api == ""
        assert st_leg_sse == 403 and body_leg_sse == ""
        print(f"[1. Upgrade -> 0004] legacy mailbox={leg_row}, preserved_msgs={leg_msg_cnt}, valid_session_on_unowned=(API:{st_leg_api}, SSE:{st_leg_sse})")

        # ---------------- PART 2: Full HTTP matrix on app-A and app-B ----------------
        print("\n=== PART 2: Session x Mailbox x Route HTTP matrix ===")
        deliver_email(USER_A_MBOX, f"MAIL-A-{tag}", "a@alpha.test", f"mail-a-{tag}@alpha.test")
        deliver_email(USER_B_MBOX, f"MAIL-B-{tag}", "b@beta.test", f"mail-b-{tag}@beta.test")
        wait_until(
            lambda: int(psql_query("SELECT COUNT(*) FROM messages;")) == 2,
            timeout=10.0,
            desc="both A and B initial emails synced",
        )

        # Create users user-A and user-B, assign ownership of mbox-A and mbox-B
        tok_a_valid = f"tok-a-valid-{tag}"
        tok_a_expired = f"tok-a-expired-{tag}"
        tok_a_revoked = f"tok-a-revoked-{tag}"
        tok_unknown = f"tok-unknown-{tag}"

        psql_query(
            "INSERT INTO users (email) VALUES ('user-a@postern.local'), ('user-b@postern.local'); "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-a@postern.local') WHERE email = '{USER_A_MBOX}'; "
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-b@postern.local') WHERE email = '{USER_B_MBOX}'; "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_valid}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_expired}', 'UTF8')), now() - interval '5 minutes'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at, revoked_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_revoked}', 'UTF8')), now() + interval '1 hour', now());"
        )

        matrix_checks = [
            ("no_cookie", None, APP_A_PORT, 401),
            ("unknown_token", tok_unknown, APP_A_PORT, 401),
            ("expired_session", tok_a_expired, APP_A_PORT, 401),
            ("revoked_session", tok_a_revoked, APP_A_PORT, 401),
            ("session_A_on_mbox_B", tok_a_valid, APP_B_PORT, 403),
        ]
        for label, tok, port, expected in matrix_checks:
            st_api, b_api = http_status_and_body(f"http://127.0.0.1:{port}/api/v1/messages", tok)
            st_sse, b_sse = http_status_and_body(f"http://127.0.0.1:{port}/api/v1/events", tok)
            assert st_api == expected and b_api == "", f"{label} API: got {st_api} {b_api!r}"
            assert st_sse == expected and b_sse == "", f"{label} SSE: got {st_sse} {b_sse!r}"
            print(f"[2. Matrix] {label}: API={st_api}, SSE={st_sse}")

        # Valid session A on app-A -> 200 API & live SSE event
        st_ok, body_ok = http_status_and_body(f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages", tok_a_valid)
        assert st_ok == 200
        items_a = json.loads(body_ok)
        assert [x["subject"] for x in items_a] == [f"MAIL-A-{tag}"]

        stop_a, conn_a, ev_a, err_a = threading.Event(), threading.Event(), [], []
        ta = start_sse_collector(APP_A_PORT, tok_a_valid, stop_a, conn_a, ev_a, err_a)
        assert conn_a.wait(timeout=5.0), f"SSE A failed: {err_a}"

        sse_subj = f"MAIL-A-SSE-{tag}"
        deliver_email(USER_A_MBOX, sse_subj, "a@alpha.test", f"mail-a-sse-{tag}@alpha.test")
        ev_match = wait_until(
            lambda: [e for e in list(ev_a) if e[0] == "new_message" and sse_subj in e[1]] or None,
            timeout=10.0,
            desc="SSE A receives MAIL-A-SSE",
        )
        stop_a.set()
        ta.join(timeout=2.0)
        assert not err_a
        print(f"[2. Matrix] session_A_on_mbox_A: API=200 ({[x['subject'] for x in items_a]}), SSE=200 ({len(ev_match)} evt)")

        # ---------------- PART 3: Open SSE stream revocation, expiration & owner change ----------------
        print("\n=== PART 3: Live SSE stream termination on revoke / expire / owner change ===")
        tok_a_observer = f"tok-a-observer-{tag}"
        tok_b_observer = f"tok-b-observer-{tag}"
        tok_rev_stream = f"tok-rev-stream-{tag}"
        tok_exp_stream = f"tok-exp-stream-{tag}"
        tok_own_stream = f"tok-own-stream-{tag}"
        psql_query(
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_a_observer}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-b@postern.local'), sha256(convert_to('{tok_b_observer}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_rev_stream}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_exp_stream}', 'UTF8')), now() + interval '1 hour'); "
            f"INSERT INTO sessions (user_id, token_hash, expires_at) VALUES ((SELECT id FROM users WHERE email = 'user-a@postern.local'), sha256(convert_to('{tok_own_stream}', 'UTF8')), now() + interval '1 hour');"
        )

        def run_stream_termination_case(
            label: str,
            stream_tok: str,
            observer_tok: str,
            ctrl_subj: str,
            second_subj: str,
            db_mutation_sql: str,
            expected_reconnect_status: int,
        ) -> None:
            stop_ev = threading.Event()
            conn_ev = threading.Event()
            closed_ev = threading.Event()
            ev_out: list[tuple[str, str]] = []
            err_out: list[Exception] = []
            t_stream = start_sse_collector(
                APP_A_PORT, stream_tok, stop_ev, conn_ev, ev_out, err_out, closed_ev=closed_ev
            )
            assert conn_ev.wait(timeout=5.0), f"{label} SSE connect failed: {err_out}"

            deliver_email(USER_A_MBOX, ctrl_subj, "ctrl@alpha.test", f"{ctrl_subj.lower()}@alpha.test")
            wait_until(
                lambda: [e for e in list(ev_out) if e[0] == "new_message" and ctrl_subj in e[1]] or None,
                timeout=10.0,
                desc=f"{label} receives control email",
            )

            # Mutate session/owner in DB BEFORE delivering second email
            psql_query(db_mutation_sql)
            deliver_email(USER_A_MBOX, second_subj, "second@alpha.test", f"{second_subj.lower()}@alpha.test")

            # Confirm second email was processed via independent active owner session
            def _observer_sees_second() -> bool:
                st, body = http_status_and_body(f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages", observer_tok)
                if st != 200:
                    return False
                return any(m["subject"] == second_subj for m in json.loads(body))

            wait_until(_observer_sees_second, timeout=10.0, desc=f"{label} observer confirms second email")

            assert closed_ev.wait(timeout=10.0), f"{label} old SSE stream did not close (ev_out={ev_out}, err_out={err_out})"
            stop_ev.set()
            t_stream.join(timeout=2.0)
            assert not err_out, f"{label} stream error: {err_out}"
            assert second_subj not in json.dumps(ev_out, ensure_ascii=False), (
                f"{label} old stream leaked second email: {ev_out}"
            )

            st_re_sse, b_re_sse = http_status_and_body(f"http://127.0.0.1:{APP_A_PORT}/api/v1/events", stream_tok)
            st_re_api, b_re_api = http_status_and_body(f"http://127.0.0.1:{APP_A_PORT}/api/v1/messages", stream_tok)
            assert st_re_sse == expected_reconnect_status and b_re_sse == "", (
                f"{label} reconnect SSE: got {st_re_sse} {b_re_sse!r}"
            )
            assert st_re_api == expected_reconnect_status and b_re_api == "", (
                f"{label} reconnect API: got {st_re_api} {b_re_api!r}"
            )
            print(
                f"[3. Live SSE {label}] ctrl_received=True, observer_confirmed_second=True, "
                f"old_stream_closed_without_second=True, reconnect=(SSE:{st_re_sse}, API:{st_re_api})"
            )

        run_stream_termination_case(
            "revoke",
            tok_rev_stream,
            tok_a_observer,
            f"REV-CTRL-{tag}",
            f"REV-SECOND-{tag}",
            f"UPDATE sessions SET revoked_at = now() WHERE token_hash = sha256(convert_to('{tok_rev_stream}', 'UTF8'));",
            401,
        )
        run_stream_termination_case(
            "expire",
            tok_exp_stream,
            tok_a_observer,
            f"EXP-CTRL-{tag}",
            f"EXP-SECOND-{tag}",
            f"UPDATE sessions SET expires_at = now() - interval '1 second' WHERE token_hash = sha256(convert_to('{tok_exp_stream}', 'UTF8'));",
            401,
        )
        run_stream_termination_case(
            "owner_change",
            tok_own_stream,
            tok_b_observer,
            f"OWN-CTRL-{tag}",
            f"OWN-SECOND-{tag}",
            f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'user-b@postern.local') WHERE email = '{USER_A_MBOX}';",
            403,
        )
        print("\nW1_SESSION_AUTH_OK")
        return 0
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
