#!/usr/bin/env python3
"""Isolated cross-process SSE delivery & recovery test (ADR-W3 / ADR-W5).

Scenario:
  1. Start PostgreSQL (ferrum_lease), imap-bench-server, worker-B (acquires lease -> owner_idle)
     and worker-A (standby, HTTP/SSE on 19301).
  2. Open Playwright tab on worker-A (http://127.0.0.1:19301/), wait for "SSE: подключено".
     Do NOT reload page or poll from browser.
  3. Deliver unique email #1 -> worker-B syncs to PostgreSQL.
     - With --expect-miss (pre-fix): verify DB & A's GET /api/v1/messages have email #1,
       while the already-open tab on A misses it.
     - Without --expect-miss (post-fix): verify open tab on A updates automatically via SSE,
       measure delivery latency, and verify exact IDs & order in DOM == API(A) == DB.
  4. Failure 1 (rolled-back transaction): execute BEGIN; INSERT INTO messages ...;
     SELECT pg_notify('ferrum_mailbox_events', ...); ROLLBACK;
     Verify neither DB nor DOM has the rolled-back email and A's SSE resyncCount did not change.
  5. Failure 2 (disconnect ONLY A's PG LISTEN connection):
     Terminate A's PgListener backend PID in pg_stat_activity (keeping A's HTTP/SSE and tab alive).
     Deliver email #2 while listener is down -> B syncs it to DB.
     Wait for A's listener to reconnect and reconcile the open tab automatically without extra delivery.
     Measure recovery time after listener reconnect and verify exact IDs & order in DOM == API(A) == DB.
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

from playwright.sync_api import Page, sync_playwright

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

    def tail(self, n: int = 30) -> str:
        return "\n".join(self.logs[-n:])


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

    threading.Thread(target=_drain, daemon=True).start()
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


def http_json(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> Any:
    data = None
    hdrs: dict[str, str] = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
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


def start_worker(worker_id: str, port: int) -> ManagedProc:
    env = {
        "DATABASE_URL": DATABASE_URL,
        "HTTP_BIND": f"127.0.0.1:{port}",
        "IMAP_HOST": "127.0.0.1",
        "IMAP_PORT": str(IMAP_PORT),
        "IMAP_TLS": "false",
        "IMAP_USER": TEST_USER,
        "IMAP_PASS": TEST_PASS,
        "WORKER_ID": worker_id,
        "MAILBOX_LEASE": "1",
        "LEASE_TTL_MS": "2000",
        "LEASE_RENEW_MS": "500",
        "LEASE_TEST_ENDPOINTS": "1",
        "RUST_LOG": "info",
    }
    mp = start_bg(worker_id, [str(POSTERN_EXE)], env)
    wait_for_server_listening(port, timeout=20.0)
    return mp


def ensure_sse_session(token: str) -> None:
    psql_query(
        "INSERT INTO users (email) VALUES ('sse-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'sse-owner@postern.local') WHERE email = '{TEST_USER}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'sse-owner@postern.local'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )


def deliver_email(tag: str, prefix: str) -> dict[str, Any]:
    msg_id = f"{prefix.lower()}-{tag}@postern.local"
    res = http_json(
        f"http://127.0.0.1:{IMAP_HTTP_PORT}/deliver",
        method="POST",
        body={
            "user": TEST_USER,
            "subject": f"{prefix}-{tag}",
            "from": "sender@postern.local",
            "message_id": msg_id,
        },
    )
    return {"uid": res["uid"], "message_id": msg_id, "subject": f"{prefix}-{tag}"}


def worker_lease_status(port: int) -> dict[str, Any]:
    return http_json(f"http://127.0.0.1:{port}/_lease/status")


def db_message_ids_desc() -> list[int]:
    out = psql_query(
        "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id "
        "JOIN mailboxes mb ON mb.id = m.mailbox_id "
        f"WHERE mb.email = '{TEST_USER}' AND m.uidvalidity = f.uidvalidity "
        "ORDER BY m.id DESC LIMIT 200;"
    )
    return [int(line.strip()) for line in out.splitlines() if line.strip()]


def api_message_ids_desc(port: int, token: str) -> list[int]:
    rows = http_json(f"http://127.0.0.1:{port}/api/v1/messages", headers={"Cookie": f"ferrum_session={token}"})
    return [int(r["id"]) for r in rows]


def dom_message_ids_desc(page: Page) -> list[int]:
    return page.locator("#messages-body tr[data-message-id]").evaluate_all(
        "els => els.map(el => Number(el.dataset.messageId))"
    )


def dom_resync_count(page: Page) -> int:
    val = page.locator("#sse-status").get_attribute("data-resync-count")
    return int(val) if val else 0


def dom_last_resync_reason(page: Page) -> str:
    return page.locator("#sse-status").get_attribute("data-last-resync-reason") or ""


def dom_sse_open_count(page: Page) -> int:
    val = page.locator("#sse-status").get_attribute("data-sse-open-count")
    return int(val) if val else 0


def db_mailbox_folder_ids() -> tuple[int, int]:
    out = psql_query(
        "SELECT f.mailbox_id, f.id FROM folders f "
        "JOIN mailboxes mb ON mb.id = f.mailbox_id "
        f"WHERE mb.email = '{TEST_USER}' LIMIT 1;"
    )
    m_s, f_s = out.strip().split("|", 1)
    return (int(m_s), int(f_s))


def find_listener_pids() -> list[int]:
    out = psql_query(
        "SELECT pid FROM pg_stat_activity "
        "WHERE datname = current_database() AND pid <> pg_backend_pid() "
        "AND application_name = 'ferrum-listen-worker-A';"
    )
    return [int(line.strip()) for line in out.splitlines() if line.strip()]


def run_once(run_idx: int, expect_miss: bool, expect_listener_gap: bool = False) -> dict[str, Any]:
    run_tag = f"{int(time.time())}-r{run_idx}"
    procs: list[ManagedProc] = []
    try:
        imap_proc = start_imap_bench()
        procs.append(imap_proc)

        # Start B first so B acquires lease (owner_idle), then A (standby, HTTP on 19301)
        worker_b = start_worker("worker-B", WORKER_B_PORT)
        procs.append(worker_b)
        wait_until(
            lambda: worker_lease_status(WORKER_B_PORT)["status"] == "owner_idle",
            timeout=15.0,
            desc="worker-B acquires lease and enters owner_idle",
        )

        worker_a = start_worker("worker-A", WORKER_A_PORT)
        procs.append(worker_a)
        wait_until(
            lambda: worker_lease_status(WORKER_A_PORT)["status"] == "standby",
            timeout=15.0,
            desc="worker-A enters standby",
        )

        sess_tok = f"tok-cross-sse-{run_tag}"
        ensure_sse_session(sess_tok)

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            context.add_cookies([{"name": "ferrum_session", "value": sess_tok, "domain": "127.0.0.1", "path": "/"}])
            page = context.new_page()
            page.goto(f"http://127.0.0.1:{WORKER_A_PORT}/", wait_until="domcontentloaded")
            wait_until(
                lambda: "подключено" in (page.locator("#sse-status").text_content() or ""),
                timeout=10.0,
                desc="Playwright SSE connected on worker-A",
            )
            assert dom_message_ids_desc(page) == []

            # Normal cross-process delivery via B
            t0 = time.monotonic()
            m1 = deliver_email(run_tag, "CROSS-PROC-1")
            db_ids_1 = wait_until(
                lambda: ids if len(ids := db_message_ids_desc()) == 1 else None,
                timeout=10.0,
                desc="email #1 in DB",
            )
            t_db = time.monotonic() - t0
            api_ids_1 = api_message_ids_desc(WORKER_A_PORT, sess_tok)

            if expect_miss:
                time.sleep(2.5)
                dom_ids_miss = dom_message_ids_desc(page)
                print(
                    f"[MISS-REPRODUCED] db_ids={db_ids_1} (in {t_db:.3f}s), "
                    f"api_A_ids={api_ids_1}, open_tab_dom_ids={dom_ids_miss}"
                )
                assert api_ids_1 == db_ids_1 and len(api_ids_1) == 1
                assert dom_ids_miss == [], f"Expected open tab on A to miss update before fix, got {dom_ids_miss}"
                browser.close()
                return {"miss_reproduced": True}

            dom_ids_1 = wait_until(
                lambda: ids if (ids := dom_message_ids_desc(page)) == db_ids_1 else None,
                timeout=10.0,
                desc="open tab on worker-A receives email #1 via cross-process SSE",
            )
            delivery_latency_s = time.monotonic() - t0
            assert api_ids_1 == db_ids_1 == dom_ids_1, (
                f"ID mismatch after normal delivery: db={db_ids_1}, api={api_ids_1}, dom={dom_ids_1}"
            )
            assert m1["subject"] in (page.locator("#messages-body").text_content() or "")
            print(
                f"[Run {run_idx}][1. Normal cross-process] latency={delivery_latency_s:.3f}s "
                f"(db={t_db:.3f}s), ids={dom_ids_1} (DB == API(A) == DOM)"
            )

            # Failure 1: Rolled-back transaction must NOT leak to DB, DOM, or SSE (using real mailbox_id/folder_id)
            mbox_id, fld_id = db_mailbox_folder_ids()
            resync_before_rb = dom_resync_count(page)
            psql_query(
                "BEGIN; "
                "INSERT INTO messages (mailbox_id, folder_id, uidvalidity, uid, message_id, subject, from_addr, received_at) "
                "SELECT f.mailbox_id, f.id, f.uidvalidity, 999, '<rollback@postern.local>', 'ROLLBACK-TEST', 'rb@postern.local', now() "
                f"FROM folders f WHERE f.id = {fld_id}; "
                f"SELECT pg_notify('ferrum_mailbox_events', '{mbox_id}:{fld_id}:worker-B'); "
                "ROLLBACK;"
            )
            time.sleep(1.0)
            assert db_message_ids_desc() == db_ids_1
            assert dom_message_ids_desc(page) == dom_ids_1
            assert dom_resync_count(page) == resync_before_rb, (
                f"Expected no resync on rolled-back tx, before={resync_before_rb}, after={dom_resync_count(page)}"
            )
            print(
                f"[Run {run_idx}][2. Rollback isolation] mailbox_id={mbox_id}, folder_id={fld_id}, "
                f"DB/DOM unchanged ({dom_ids_1}), resyncCount={resync_before_rb}"
            )

            # Failure 2: Deterministic listener reconnect window with barrier
            page.evaluate("() => { window.__ferrumTabToken = 'tab-alive-token'; }")
            sse_opens_before = dom_sse_open_count(page)
            assert sse_opens_before == 1, f"Expected initial sseOpenCount == 1, got {sse_opens_before}"

            http_json(f"http://127.0.0.1:{WORKER_A_PORT}/_lease/hold_listener_reconnect", method="POST")
            listener_pids_before = find_listener_pids()
            assert len(listener_pids_before) == 1, f"Expected 1 LISTEN connection for A, got {listener_pids_before}"
            for pid in listener_pids_before:
                psql_query(f"SELECT pg_terminate_backend({pid});")

            wait_until(
                lambda: find_listener_pids() == []
                and worker_lease_status(WORKER_A_PORT).get("waiting_listener_reconnect") is True,
                timeout=10.0,
                desc="old PgListener PID gone and worker-A paused at reconnect barrier",
            )
            # Let any premature resync (on pre-fix code) finish before delivering email #2
            time.sleep(0.6)
            resync_while_down = dom_resync_count(page)
            reason_while_down = dom_last_resync_reason(page)

            m2 = deliver_email(run_tag, "CROSS-PROC-2")
            db_ids_2 = wait_until(
                lambda: ids if len(ids := db_message_ids_desc()) == 2 else None,
                timeout=10.0,
                desc="email #2 committed in DB while A listener held at barrier",
            )
            api_ids_mid = api_message_ids_desc(WORKER_A_PORT, sess_tok)
            dom_ids_mid = dom_message_ids_desc(page)
            pids_mid = find_listener_pids()
            st_mid = worker_lease_status(WORKER_A_PORT)
            assert api_ids_mid == db_ids_2, f"Expected API(A) to see email #2, got {api_ids_mid}"
            assert dom_ids_mid == dom_ids_1, f"Expected open tab to still show old list {dom_ids_1}, got {dom_ids_mid}"
            assert pids_mid == [] and st_mid.get("listener_subscribed") is False, (
                f"Expected A listener still disconnected, pids={pids_mid}, status={st_mid}"
            )
            print(
                f"[Run {run_idx}][3a. Listener down state] terminated_pids={listener_pids_before}, "
                f"resync_while_down={resync_while_down} (reason={reason_while_down!r}), "
                f"db_ids={db_ids_2}, api_A_ids={api_ids_mid}, dom_ids={dom_ids_mid}, listener_pids={pids_mid}"
            )

            # Release barrier and measure with single monotonic timer
            t_release = time.monotonic()
            http_json(f"http://127.0.0.1:{WORKER_A_PORT}/_lease/release_listener_reconnect", method="POST")

            wait_until(
                lambda: worker_lease_status(WORKER_A_PORT).get("listener_subscribed") is True,
                timeout=10.0,
                desc="worker-A PgListener subscription confirmed",
            )
            sub_detect_s = time.monotonic() - t_release

            if expect_listener_gap:
                time.sleep(1.5)
                dom_after_gap = dom_message_ids_desc(page)
                print(
                    f"[LISTENER-GAP-REPRODUCED] sub_detect={sub_detect_s:.3f}s, "
                    f"resync_while_down={resync_while_down} ({reason_while_down!r}), "
                    f"resync_after_release={dom_resync_count(page)}, dom_ids={dom_after_gap} (missed {m2['subject']})"
                )
                assert dom_after_gap == dom_ids_1, f"Expected gap to miss email #2, got {dom_after_gap}"
                browser.close()
                return {"listener_gap_reproduced": True}

            dom_ids_2 = wait_until(
                lambda: ids if (ids := dom_message_ids_desc(page)) == db_ids_2 else None,
                timeout=10.0,
                desc="open tab on worker-A recovers email #2 after confirmed LISTEN",
            )
            release_to_dom_s = time.monotonic() - t_release
            api_ids_2 = api_message_ids_desc(WORKER_A_PORT, sess_tok)
            resync_after = dom_resync_count(page)
            reason_after = dom_last_resync_reason(page)
            tab_token = page.evaluate("() => window.__ferrumTabToken")
            sse_opens_after = dom_sse_open_count(page)

            assert api_ids_2 == db_ids_2 == dom_ids_2, (
                f"ID/order mismatch after recovery: db={db_ids_2}, api={api_ids_2}, dom={dom_ids_2}"
            )
            assert resync_after == resync_while_down + 1, (
                f"Expected exactly 1 resync after reconnect, before={resync_while_down}, after={resync_after}"
            )
            assert reason_after == "pg_listener_reconnected", f"Unexpected resync reason: {reason_after!r}"
            assert tab_token == "tab-alive-token", f"Tab reloaded unexpectedly! token={tab_token!r}"
            assert sse_opens_after == 1, f"SSE reconnected unexpectedly! sseOpenCount={sse_opens_after}"
            assert (page.locator("#messages-body").text_content() or "").count(m2["subject"]) == 1
            print(
                f"[Run {run_idx}][3b. Listener recovery] sub_detect={sub_detect_s:.3f}s (poll), "
                f"release_to_dom={release_to_dom_s:.3f}s (poll), reason={reason_after}, "
                f"resyncCount={resync_after}, sseOpenCount={sse_opens_after}, ids={dom_ids_2}"
            )

            # Step 4: Deliver email #3 via B and confirm normal notifications work again
            t3 = time.monotonic()
            m3 = deliver_email(run_tag, "CROSS-PROC-3")
            db_ids_3 = wait_until(
                lambda: ids if len(ids := db_message_ids_desc()) == 3 else None,
                timeout=10.0,
                desc="email #3 committed in DB",
            )
            dom_ids_3 = wait_until(
                lambda: ids if (ids := dom_message_ids_desc(page)) == db_ids_3 else None,
                timeout=10.0,
                desc="open tab receives email #3 via normal cross_process_sync",
            )
            normal_after_recovery_s = time.monotonic() - t3
            api_ids_3 = api_message_ids_desc(WORKER_A_PORT, sess_tok)
            assert api_ids_3 == db_ids_3 == dom_ids_3
            assert dom_last_resync_reason(page) == "cross_process_sync"
            assert m3["subject"] in (page.locator("#messages-body").text_content() or "")
            print(
                f"[Run {run_idx}][4. Post-recovery normal delivery] latency={normal_after_recovery_s:.3f}s, "
                f"reason={dom_last_resync_reason(page)}, ids={dom_ids_3}"
            )

            browser.close()
            return {
                "delivery_latency_s": delivery_latency_s,
                "sub_detect_s": sub_detect_s,
                "release_to_dom_s": release_to_dom_s,
                "post_recovery_delivery_s": normal_after_recovery_s,
                "ids": dom_ids_3,
            }
    finally:
        for mp in procs:
            kill_proc(mp)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expect-miss", action="store_true", help="Reproduce pre-fix missed update in open tab")
    parser.add_argument(
        "--expect-listener-gap",
        action="store_true",
        help="Reproduce pre-fix premature resync & lost update during PgListener reconnect",
    )
    parser.add_argument("--runs", type=int, default=2, help="Number of full repetitions (default 2)")
    args = parser.parse_args()

    try:
        print("[0] Building binaries into target/test-lease ...")
        run_cmd(["cargo", "build", "--target-dir", str(TARGET_DIR), "--bins"])

        print("[0] Starting isolated PostgreSQL (ferrum_lease) ...")
        run_cmd(compose_cmd("down", "-v"), check=False)
        run_cmd(compose_cmd("up", "-d", "--wait"))
        wait_for_postgres()

        if args.expect_miss:
            run_once(1, expect_miss=True)
            print("\nCROSS_PROCESS_MISS_REPRODUCED")
            return 0

        if args.expect_listener_gap:
            run_once(1, expect_miss=False, expect_listener_gap=True)
            print("\nLISTENER_GAP_REPRODUCED")
            return 0

        results = []
        for idx in range(1, args.runs + 1):
            if idx > 1:
                psql_query("TRUNCATE TABLE messages, mailboxes RESTART IDENTITY CASCADE;")
            results.append(run_once(idx, expect_miss=False))

        print(f"\nALL {args.runs} CROSS-PROCESS SSE RUNS PASSED: {results}")
        print("EXPERIMENT_CROSS_PROCESS_SSE_OK")
        return 0
    finally:
        run_cmd(compose_cmd("down", "-v"), check=False)


if __name__ == "__main__":
    sys.exit(main())
