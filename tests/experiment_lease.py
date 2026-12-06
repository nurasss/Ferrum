#!/usr/bin/env python3
"""Isolated ADR-W1 / FR-SYN-W02 experiment: two Ferrum workers competing for one INBOX.

Phases:
  0. Build binaries into target/test-lease and start isolated PostgreSQL (ferrum_lease).
  1. Baseline (MAILBOX_LEASE=false): verify both workers connect simultaneously to IMAP
     (per_user_max_sessions == 2).
  2. Coordinated (MAILBOX_LEASE=1, TTL=2000ms, renew=500ms):
     - Scenario 1: Simultaneous start -> 1 owner_idle, 1 standby, max_concurrent_sessions == 1,
       deliver 1 email and verify UID + Message-ID in DB.
     - Scenario 2: Crash/kill active owner -> standby takes over, deliver 1 email during failover
       and 1 after recovery, measure takeover time, verify all expected messages in DB.
     - Scenario 3: Pause heartbeat on active owner while it remains alive -> standby acquires
       lease, check simultaneous IMAP sessions window, probe stale write (rows_affected == 0),
       deliver final email and verify new owner syncs it.
"""

from __future__ import annotations

import argparse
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
COMPOSE_PROJECT = "ferrum_lease"

PG_PORT = 19432
PG_DB = "postern_lease"
PG_USER = "postern"
PG_PASS = "postern_dev_password"
DATABASE_URL = f"postgres://{PG_USER}:{PG_PASS}@127.0.0.1:{PG_PORT}/{PG_DB}"

IMAP_PORT = 19143
IMAP_HTTP_PORT = 19180
WORKER_A_PORT = 19301
WORKER_B_PORT = 19302

TARGET_DIR = ROOT / "target" / "test-lease"
IMAP_BENCH_EXE = TARGET_DIR / "debug" / "imap-bench-server.exe"
POSTERN_EXE = TARGET_DIR / "debug" / "postern-w0.exe"

TEST_USER = "test@postern.local"
TEST_PASS = "lease-test-pass"


class ManagedProc:
    def __init__(self, name: str, proc: subprocess.Popen[str], logs: list[str]) -> None:
        self.name = name
        self.proc = proc
        self.logs = logs

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def tail(self, n: int = 25) -> str:
        return "\n".join(self.logs[-n:])


def run_cmd(cmd: list[str], env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{res.stdout}")
    return res


def start_bg(name: str, cmd: list[str], extra_env: dict[str, str] | None = None) -> ManagedProc:
    env = os.environ.copy()
    if extra_env:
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

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    return ManagedProc(name, proc, logs)


def kill_proc(mp: ManagedProc | None) -> None:
    if mp is None:
        return
    if mp.proc.poll() is None:
        subprocess.run(
            ["taskkill", "/PID", str(mp.proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            mp.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def http_json(url: str, method: str = "GET", body: dict[str, Any] | None = None, timeout: float = 5.0) -> Any:
    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        if not raw.strip():
            return None
        return json.loads(raw)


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
        except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as exc:
            last_err = exc
        time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for server on port {port}: {last_err}")


def wait_for_http(url: str, timeout: float = 20.0) -> Any:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return http_json(url, timeout=2.0)
        except (urllib.error.URLError, TimeoutError, ConnectionResetError, OSError) as exc:
            last_err = exc
            time.sleep(0.15)
    raise TimeoutError(f"Timed out waiting for {url}: {last_err}")


def wait_until(pred: Callable[[], Any], timeout: float, interval: float = 0.1, desc: str = "condition") -> Any:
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


def start_imap_bench() -> ManagedProc:
    mp = start_bg(
        "imap-bench",
        [str(IMAP_BENCH_EXE)],
        {
            "BENCH_IMAP_BIND": f"127.0.0.1:{IMAP_PORT}",
            "BENCH_HTTP_BIND": f"127.0.0.1:{IMAP_HTTP_PORT}",
            "RUST_LOG": "info",
        },
    )
    wait_for_http(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status", timeout=15.0)
    return mp


def start_worker(
    worker_id: str,
    port: int,
    lease_enabled: bool,
    lease_ttl_ms: int = 2000,
    hold_before_reconcile: bool = False,
) -> ManagedProc:
    env = {
        "DATABASE_URL": DATABASE_URL,
        "HTTP_BIND": f"127.0.0.1:{port}",
        "IMAP_HOST": "127.0.0.1",
        "IMAP_PORT": str(IMAP_PORT),
        "IMAP_TLS": "false",
        "IMAP_USER": TEST_USER,
        "IMAP_PASS": TEST_PASS,
        "WORKER_ID": worker_id,
        "MAILBOX_LEASE": "1" if lease_enabled else "false",
        "LEASE_TTL_MS": str(lease_ttl_ms),
        "LEASE_RENEW_MS": "500",
        "LEASE_TEST_ENDPOINTS": "1",
        "HOLD_BEFORE_RECONCILE": "1" if hold_before_reconcile else "0",
        "RUST_LOG": "info",
    }
    mp = start_bg(worker_id, [str(POSTERN_EXE)], env)
    wait_for_server_listening(port, timeout=20.0)
    return mp


def ensure_lease_session(token: str) -> None:
    psql_query(
        "INSERT INTO users (email) VALUES ('lease-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'lease-owner@postern.local') WHERE email = '{TEST_USER}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'lease-owner@postern.local'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )


def imap_status() -> dict[str, Any]:
    return http_json(f"http://127.0.0.1:{IMAP_HTTP_PORT}/status")


def reset_imap_metrics() -> None:
    http_json(f"http://127.0.0.1:{IMAP_HTTP_PORT}/reset_metrics", method="POST")


def deliver_email(tag: str, subject_prefix: str) -> dict[str, Any]:
    msg_id = f"{subject_prefix.lower()}-{tag}@postern.local"
    res = http_json(
        f"http://127.0.0.1:{IMAP_HTTP_PORT}/deliver",
        method="POST",
        body={
            "user": TEST_USER,
            "subject": f"{subject_prefix}-{tag}",
            "from": "sender@postern.local",
            "message_id": msg_id,
        },
    )
    return {"uid": res["uid"], "message_id": msg_id, "notified_sessions": res["notified_sessions"]}


def worker_lease_status(port: int) -> dict[str, Any]:
    return http_json(f"http://127.0.0.1:{port}/_lease/status")


def db_messages() -> list[tuple[int, str, str]]:
    out = psql_query(
        "SELECT m.uid, m.message_id, m.subject FROM messages m "
        "JOIN mailboxes mb ON mb.id = m.mailbox_id "
        f"WHERE mb.email = '{TEST_USER}' ORDER BY m.uid ASC;"
    )
    rows: list[tuple[int, str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        uid_s, msg_id, subj = line.split("|", 2)
        rows.append((int(uid_s), msg_id, subj))
    return rows


def db_mailbox_lease_row() -> str:
    return psql_query(
        "SELECT COALESCE(mb.lease_owner, ''), mb.lease_generation, f.last_synced_uid "
        "FROM mailboxes mb JOIN folders f ON f.mailbox_id = mb.id "
        f"WHERE mb.email = '{TEST_USER}' LIMIT 1;"
    )


def db_folder_state() -> tuple[int, int]:
    out = psql_query(
        "SELECT f.uidvalidity, f.last_synced_uid "
        "FROM folders f JOIN mailboxes mb ON mb.id = f.mailbox_id "
        f"WHERE mb.email = '{TEST_USER}' LIMIT 1;"
    )
    uv_s, uid_s = out.strip().split("|", 1)
    return (int(uv_s), int(uid_s))


def db_messages_for_uv(uidvalidity: int) -> list[tuple[int, str, str]]:
    out = psql_query(
        "SELECT m.uid, m.message_id, m.subject FROM messages m "
        "JOIN mailboxes mb ON mb.id = m.mailbox_id "
        f"WHERE mb.email = '{TEST_USER}' AND m.uidvalidity = {uidvalidity} ORDER BY m.uid ASC;"
    )
    rows: list[tuple[int, str, str]] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        uid_s, msg_id, subj = line.split("|", 2)
        rows.append((int(uid_s), msg_id, subj))
    return rows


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
            with urllib.request.urlopen(req, timeout=12.0) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Unexpected SSE HTTP status: {resp.status}")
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
                        data = line.split(":", 1)[1].strip()
                        events_out.append((cur_event, data))
        except Exception as exc:
            if not stop_ev.is_set():
                errors_out.append(exc)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-bug", action="store_true", help="Reproduce pre-fix reconcile_uidvalidity race")
    args = parser.parse_args()
    run_tag = str(int(time.time()))
    procs: list[ManagedProc] = []
    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_lease) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        # ---------------- BASELINE PHASE ----------------
        print("\n=== PHASE 1: BASELINE (MAILBOX_LEASE=false) ===")
        imap_proc = start_imap_bench()
        procs.append(imap_proc)
        worker_a = start_worker("worker-A", WORKER_A_PORT, lease_enabled=False)
        procs.append(worker_a)
        worker_b = start_worker("worker-B", WORKER_B_PORT, lease_enabled=False)
        procs.append(worker_b)

        st = wait_until(
            lambda: (
                s
                if (s := imap_status()).get("per_user_max_sessions", {}).get(TEST_USER, 0) >= 2
                and s.get("in_idle_count", 0) >= 1
                else None
            ),
            timeout=15.0,
            desc="baseline 2 concurrent IMAP sessions",
        )
        baseline_max = st["per_user_max_sessions"][TEST_USER]
        baseline_active = st["per_user_sessions"][TEST_USER]
        baseline_logins = st["total_logins"]
        print(
            f"[BASELINE] active_sessions={baseline_active}, "
            f"per_user_max_sessions[{TEST_USER}]={baseline_max}, "
            f"total_logins={baseline_logins}, in_idle_count={st['in_idle_count']}"
        )
        assert baseline_max == 2, f"Expected baseline max_concurrent_sessions == 2, got {baseline_max}"

        base_msg = deliver_email(run_tag, "BASELINE")
        wait_until(
            lambda: len(db_messages()) == 1,
            timeout=10.0,
            desc="baseline message synced to DB",
        )
        base_rows = db_messages()
        print(f"[BASELINE] delivered uid={base_msg['uid']}, db_rows={len(base_rows)}, row={base_rows[0]}")

        kill_proc(worker_a)
        kill_proc(worker_b)
        kill_proc(imap_proc)
        procs.clear()

        psql_query("TRUNCATE TABLE messages, mailboxes RESTART IDENTITY CASCADE;")

        # ---------------- COORDINATED PHASE ----------------
        print("\n=== PHASE 2: COORDINATED (MAILBOX_LEASE=1) ===")
        imap_proc = start_imap_bench()
        procs.append(imap_proc)

        # Scenario 1: Simultaneous start
        print("\n--- Scenario 1: Simultaneous start ---")
        worker_a = start_worker("worker-A", WORKER_A_PORT, lease_enabled=True)
        worker_b = start_worker("worker-B", WORKER_B_PORT, lease_enabled=True)
        procs.extend([worker_a, worker_b])

        def _s1_ready() -> tuple[str, int, dict[str, Any], dict[str, Any]] | None:
            sa = worker_lease_status(WORKER_A_PORT)
            sb = worker_lease_status(WORKER_B_PORT)
            if sa["status"] == "owner_idle" and sb["status"] == "standby":
                return ("A", WORKER_A_PORT, sa, sb)
            if sb["status"] == "owner_idle" and sa["status"] == "standby":
                return ("B", WORKER_B_PORT, sb, sa)
            return None

        active_name, active_port, active_st, standby_st = wait_until(
            _s1_ready, timeout=15.0, desc="one owner_idle and one standby"
        )
        standby_name = "B" if active_name == "A" else "A"
        standby_port = WORKER_B_PORT if active_name == "A" else WORKER_A_PORT
        standby_proc = worker_b if active_name == "A" else worker_a
        active_proc = worker_a if active_name == "A" else worker_b

        st1 = imap_status()
        s1_max = st1["per_user_max_sessions"].get(TEST_USER, 0)
        print(
            f"[S1] active=worker-{active_name} (gen={active_st['current_generation']}), "
            f"standby=worker-{standby_name} (status={standby_st['status']}), "
            f"per_user_max_sessions={s1_max}"
        )
        assert s1_max == 1, f"Expected S1 max_concurrent_sessions == 1, got {s1_max}"

        m1 = deliver_email(run_tag, "LEASE-S1")
        wait_until(lambda: len(db_messages()) == 1, timeout=10.0, desc="S1 message in DB")
        rows1 = db_messages()
        assert rows1[0][0] == m1["uid"] and m1["message_id"] in rows1[0][1], rows1
        print(f"[S1] DB synced: {rows1[0]}")

        # Scenario 2: Crash/kill active process
        print("\n--- Scenario 2: Kill active owner & failover ---")
        reset_imap_metrics()
        t_kill = time.monotonic()
        kill_proc(active_proc)
        m2_during = deliver_email(run_tag, "LEASE-S2-DURING")

        sb_takeover = wait_until(
            lambda: (
                s
                if (s := worker_lease_status(standby_port))["status"] == "owner_idle"
                else None
            ),
            timeout=15.0,
            desc="standby becomes owner_idle after kill",
        )
        takeover_sec = time.monotonic() - t_kill
        m2_after = deliver_email(run_tag, "LEASE-S2-AFTER")

        wait_until(lambda: len(db_messages()) == 3, timeout=10.0, desc="S2 3 messages in DB")
        rows2 = db_messages()
        st2 = imap_status()
        s2_max = st2["per_user_max_sessions"].get(TEST_USER, 0)
        s2_overlap_ms = st2.get("per_user_overlap_ms", {}).get(TEST_USER, 0.0)
        print(
            f"[S2] new_owner=worker-{standby_name} (gen={sb_takeover['current_generation']}), "
            f"takeover_sec={takeover_sec:.3f}s, imap_overlap_ms={s2_overlap_ms:.3f}ms, "
            f"per_user_max_sessions={s2_max}, db_count={len(rows2)}"
        )
        assert s2_max == 1, f"Expected S2 max_concurrent_sessions == 1, got {s2_max}"
        assert s2_overlap_ms == 0.0, f"Expected S2 imap_overlap_ms == 0.0, got {s2_overlap_ms}"

        # Scenario 3: Lease loss while old owner is still alive
        print("\n--- Scenario 3: Pause heartbeat on active owner (split-brain fencing) ---")
        restarted_name = active_name
        restarted_port = active_port
        restarted_proc = start_worker(f"worker-{restarted_name}", restarted_port, lease_enabled=True)
        procs.append(restarted_proc)

        wait_until(
            lambda: worker_lease_status(restarted_port)["status"] == "standby",
            timeout=10.0,
            desc="restarted worker enters standby",
        )
        reset_imap_metrics()

        old_owner_port = standby_port
        old_owner_name = standby_name
        new_owner_port = restarted_port
        new_owner_name = restarted_name

        http_json(f"http://127.0.0.1:{old_owner_port}/_lease/pause_heartbeat", method="POST")
        t_pause = time.monotonic()
        new_st = wait_until(
            lambda: (
                s
                if (s := worker_lease_status(new_owner_port))["status"] == "owner_idle"
                else None
            ),
            timeout=15.0,
            desc="standby acquires lease after heartbeat paused",
        )
        s3_takeover_sec = time.monotonic() - t_pause

        st3_mid = imap_status()
        s3_max_concurrent = st3_mid["per_user_max_sessions"].get(TEST_USER, 0)

        probe = http_json(f"http://127.0.0.1:{old_owner_port}/_lease/probe_stale_write", method="POST")
        print(
            f"[S3] old_owner=worker-{old_owner_name}, new_owner=worker-{new_owner_name} "
            f"(gen={new_st['current_generation']}), takeover_sec={s3_takeover_sec:.3f}s, "
            f"max_concurrent_sessions_window={s3_max_concurrent}, "
            f"stale_write_probe={probe}"
        )
        assert probe["rows_affected"] == 0, f"Expected fenced stale write rows_affected == 0, got {probe}"

        m3 = deliver_email(run_tag, "LEASE-S3-AFTER")
        wait_until(lambda: len(db_messages()) == 4, timeout=10.0, desc="S3 final message synced to DB")
        st3_final = wait_until(
            lambda: (
                s
                if (s := imap_status()).get("per_user_sessions", {}).get(TEST_USER, 0) == 1
                else None
            ),
            timeout=10.0,
            desc="per_user_sessions returns to 1 after old owner drops",
        )
        rows3 = db_messages()
        expected_uids = [m1["uid"], m2_during["uid"], m2_after["uid"], m3["uid"]]
        actual_uids = [r[0] for r in rows3]
        assert actual_uids == expected_uids, f"Expected UIDs {expected_uids}, got {actual_uids}"
        lease_row = db_mailbox_lease_row()
        s3_overlap_ms = st3_final.get("per_user_overlap_ms", {}).get(TEST_USER, 0.0)
        print(
            f"[S3] expected_uids={expected_uids}, actual_uids={actual_uids}, "
            f"imap_overlap_ms={s3_overlap_ms:.3f}ms, "
            f"final_active_sessions={st3_final['per_user_sessions'][TEST_USER]}, mailbox_row={lease_row}"
        )

        # Scenario 4: Deterministic reconcile_uidvalidity race
        print("\n--- Scenario 4: Deterministic reconcile_uidvalidity race ---")
        for mp in procs:
            kill_proc(mp)
        procs.clear()
        psql_query("TRUNCATE TABLE messages, mailboxes RESTART IDENTITY CASCADE;")

        imap_proc = start_imap_bench()
        procs.append(imap_proc)
        worker_a = start_worker("worker-A", WORKER_A_PORT, lease_enabled=True)
        procs.append(worker_a)
        wait_until(
            lambda: worker_lease_status(WORKER_A_PORT)["status"] == "owner_idle",
            timeout=15.0,
            desc="worker-A becomes initial owner_idle for S4",
        )
        m_gen1 = deliver_email(run_tag, "GEN1-INIT")
        wait_until(lambda: len(db_messages_for_uv(1796456000)) == 1, timeout=10.0, desc="GEN1-INIT synced")
        assert db_folder_state() == (1796456000, 1)

        kill_proc(worker_a)
        procs.remove(worker_a)
        reset_imap_metrics()

        worker_a = start_worker(
            "worker-A",
            WORKER_A_PORT,
            lease_enabled=True,
            hold_before_reconcile=True,
        )
        procs.append(worker_a)
        wait_until(
            lambda: worker_lease_status(WORKER_A_PORT).get("waiting_before_reconcile") is True,
            timeout=15.0,
            desc="worker-A paused right before reconcile_uidvalidity",
        )

        worker_b = start_worker("worker-B", WORKER_B_PORT, lease_enabled=True)
        procs.append(worker_b)
        wait_until(
            lambda: worker_lease_status(WORKER_B_PORT)["status"] == "standby",
            timeout=15.0,
            desc="worker-B enters standby for S4",
        )

        http_json(f"http://127.0.0.1:{WORKER_A_PORT}/_lease/pause_heartbeat", method="POST")
        t_s4_takeover = time.monotonic()

        new_uv = 1796457000
        http_json(
            f"http://127.0.0.1:{IMAP_HTTP_PORT}/recreate_mailbox",
            method="POST",
            body={"user": TEST_USER, "uidvalidity": new_uv},
        )
        m_gen2_b = deliver_email(run_tag, "GEN2-B")

        b_st = wait_until(
            lambda: (
                s
                if (s := worker_lease_status(WORKER_B_PORT))["status"] == "owner_idle"
                and db_folder_state() == (new_uv, 1)
                else None
            ),
            timeout=15.0,
            desc="worker-B takes over and commits new UIDVALIDITY=1796457000 and cursor=1",
        )
        s4_takeover_sec = time.monotonic() - t_s4_takeover
        folder_after_b = db_folder_state()
        msgs_gen2_after_b = db_messages_for_uv(new_uv)
        print(
            f"[S4] After B commit (gen={b_st['current_generation']}, takeover={s4_takeover_sec:.3f}s): "
            f"folder={folder_after_b}, gen2_msgs={msgs_gen2_after_b}"
        )

        sse_stop = threading.Event()
        sse_connected = threading.Event()
        sse_events_a: list[tuple[str, str]] = []
        sse_errors_a: list[Exception] = []
        lease_tok = f"tok-lease-{int(time.time())}"
        ensure_lease_session(lease_tok)
        sse_thread = start_sse_collector(
            WORKER_A_PORT, lease_tok, sse_stop, sse_connected, sse_events_a, sse_errors_a
        )
        assert sse_connected.wait(timeout=5.0), f"SSE subscription to A failed to connect: {sse_errors_a}"
        assert not sse_errors_a, f"SSE collector error before barrier release: {sse_errors_a}"

        http_json(f"http://127.0.0.1:{WORKER_A_PORT}/_lease/release_reconcile", method="POST")

        if args.expect_bug:
            time.sleep(1.5)
            sse_stop.set()
            sse_thread.join(timeout=2.0)
            assert not sse_errors_a, f"SSE collector failed: {sse_errors_a}"
            folder_after_a = db_folder_state()
            resync_a = [e for e in sse_events_a if e[0] == "resync"]
            print(
                f"[S4-BUG-REPRODUCED] After A resumed: folder={folder_after_a}, "
                f"sse_resync_from_A={resync_a}"
            )
            assert folder_after_a == (1796456000, 0), f"Expected bug to reset folder to (1796456000, 0), got {folder_after_a}"
            print("\nEXPERIMENT_LEASE_BUG_REPRODUCED")
            return 0

        st4_final = wait_until(
            lambda: (
                s
                if (s := imap_status()).get("per_user_sessions", {}).get(TEST_USER, 0) == 1
                else None
            ),
            timeout=10.0,
            desc="worker-A drops old IMAP session after losing lease in reconcile_uidvalidity",
        )
        time.sleep(0.3)
        assert not sse_errors_a, f"SSE collector failed during barrier release: {sse_errors_a}"

        folder_after_a = db_folder_state()
        resync_a = [e for e in sse_events_a if e[0] == "resync"]
        gen1_msgs_after_a = db_messages_for_uv(1796456000)
        s4_overlap_ms = st4_final.get("per_user_overlap_ms", {}).get(TEST_USER, 0.0)
        print(
            f"[S4] After A resumed: folder={folder_after_a}, sse_resync_from_A={resync_a}, "
            f"gen1_msg_count={len(gen1_msgs_after_a)}, imap_overlap_ms={s4_overlap_ms:.3f}ms"
        )
        assert folder_after_a == (new_uv, 1), f"Expected folder (1796457000, 1) preserved, got {folder_after_a}"
        assert len(resync_a) == 0, f"Expected no false resync from A, got {resync_a}"
        assert len(gen1_msgs_after_a) == 1, f"Expected A not to insert extra gen1 msgs, got {gen1_msgs_after_a}"

        m_gen2_final = deliver_email(run_tag, "GEN2-FINAL")
        wait_until(
            lambda: len(db_messages_for_uv(new_uv)) == 2,
            timeout=10.0,
            desc="worker-B syncs GEN2-FINAL",
        )
        ctrl_events = wait_until(
            lambda: (
                ev
                if (
                    ev := [
                        e
                        for e in list(sse_events_a)
                        if e[0] == "resync" and "cross_process_sync" in e[1]
                    ]
                )
                else None
            ),
            timeout=10.0,
            desc="SSE collector on A receives positive control event after GEN2-FINAL",
        )
        sse_stop.set()
        sse_thread.join(timeout=2.0)
        assert not sse_errors_a, f"SSE collector failed before positive control event: {sse_errors_a}"
        print(f"[S4] SSE positive control event confirmed: {ctrl_events}")
        gen2_rows = db_messages_for_uv(new_uv)
        expected_pairs = [
            (m_gen2_b["uid"], m_gen2_b["message_id"]),
            (m_gen2_final["uid"], m_gen2_final["message_id"]),
        ]
        actual_pairs = [(r[0], r[1].strip("<>")) for r in gen2_rows]
        assert actual_pairs == expected_pairs, f"Expected (UID, Message-ID) pairs {expected_pairs}, got {actual_pairs}"
        assert db_folder_state() == (new_uv, 2)
        print(
            f"[S4] Verified Gen2 (UID, Message-ID) pairs={actual_pairs}, "
            f"final_folder={db_folder_state()}, takeover_sec={s4_takeover_sec:.3f}s, "
            f"imap_overlap_ms={s4_overlap_ms:.3f}ms"
        )

        print("\nEXPERIMENT_LEASE_OK")
        return 0
    except Exception:
        for mp in procs:
            print(f"\n--- TAIL {mp.name} (alive={mp.is_alive()}) ---")
            print(mp.tail(30))
        raise
    finally:
        for mp in procs:
            kill_proc(mp)
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
