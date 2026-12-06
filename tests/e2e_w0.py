import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from email.utils import formatdate
from playwright.sync_api import sync_playwright

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_e2e"
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.test.yml")
TARGET_DIR = os.environ.get("CARGO_TARGET_DIR", os.path.join(WORKDIR, "target", "test-e2e"))
BIN_PATH = os.path.join(TARGET_DIR, "debug", "postern-w0.exe")
BASE_URL = "http://127.0.0.1:13000"


def compose_cmd(*args: str, input_bytes: bytes | None = None, check: bool = True):
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args]
    return subprocess.run(
        cmd,
        cwd=WORKDIR,
        input=input_bytes,
        capture_output=True,
        check=check,
    )


SESSION_TOKEN = "e2e-w0-session-token"


def wait_for_http(url: str, timeout: float = 25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except urllib.error.HTTPError as exc:
            if exc.code in (200, 401):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Service did not become ready at {url} within {timeout}s")


def ensure_test_session():
    sql = (
        "INSERT INTO users (email) VALUES ('e2e@postern.local') ON CONFLICT (email) DO NOTHING; "
        "UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'e2e@postern.local') "
        "WHERE email = 'test@postern.local'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'e2e@postern.local'), sha256(convert_to('{SESSION_TOKEN}', 'UTF8')), now() + interval '1 hour') "
        "ON CONFLICT (token_hash) DO UPDATE SET revoked_at = NULL, expires_at = now() + interval '1 hour';"
    )
    compose_cmd("exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0", "-v", "ON_ERROR_STOP=1", "-c", sql)


def fetch_api_messages() -> list[dict]:
    req = urllib.request.Request(
        f"{BASE_URL}/api/v1/messages",
        headers={"Cookie": f"ferrum_session={SESSION_TOKEN}"},
    )
    with urllib.request.urlopen(req, timeout=5.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def psql_scalar(query: str) -> str:
    res = compose_cmd(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postern",
        "-d",
        "postern_w0",
        "-tAc",
        query,
    )
    return res.stdout.decode("utf-8").strip()


def wait_for_postgres(timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose_cmd(
            "exec",
            "-T",
            "postgres",
            "pg_isready",
            "-U",
            "postern",
            "-d",
            "postern_w0",
            check=False,
        )
        if res.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("Isolated PostgreSQL did not become ready")


def deliver_email(subject: str, sender: str, body: str):
    eml = (
        f"From: {sender}\r\n"
        f"To: test@postern.local\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <{int(time.time() * 1000000)}@postern.local>\r\n"
        f"Date: {formatdate(usegmt=True)}\r\n"
        f"\r\n"
        f"{body}\r\n"
    ).encode("utf-8")
    compose_cmd(
        "exec",
        "-T",
        "dovecot",
        "doveadm",
        "save",
        "-u",
        "test@postern.local",
        "-m",
        "INBOX",
        input_bytes=eml,
    )


def start_service(extra_env: dict[str, str] | None = None):
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": "postgres://postern:postern_dev_password@127.0.0.1:15432/postern_w0",
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": "11143",
            "IMAP_USER": "test@postern.local",
            "IMAP_PASS": "testpass123",
            "HTTP_BIND": "127.0.0.1:13000",
            "RUST_LOG": "postern_w0=info,sqlx=warn",
        }
    )
    if extra_env:
        env.update(extra_env)

    proc = subprocess.Popen(
        [BIN_PATH],
        cwd=WORKDIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    log_lines: list[str] = []

    def reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            log_lines.append(line)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    wait_for_http(f"{BASE_URL}/api/v1/messages")
    return proc, log_lines


def stop_service(proc: subprocess.Popen):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def dom_message_ids(page) -> list[int]:
    vals = page.locator("#messages-body tr[data-message-id]").evaluate_all(
        "els => els.map(el => Number(el.dataset.messageId))"
    )
    return vals


def main():
    print("Building Rust binary...")
    subprocess.run(["cargo", "build", "--target-dir", TARGET_DIR], cwd=WORKDIR, check=True)

    # Clean isolated environment before run
    compose_cmd("down", "-v", check=False)
    compose_cmd("up", "-d")
    wait_for_postgres()
    time.sleep(1.5)

    proc = None
    try:
        # Seed 1 initial message before service startup
        seed_subject = "E2E-SEED-INITIAL"
        seed_sender = "Seed <seed-e2e@example.com>"
        seed_body = "SECRET_SEED_BODY_TOKEN"
        deliver_email(seed_subject, seed_sender, seed_body)

        proc, log_lines = start_service()
        ensure_test_session()
        run_tag = int(time.time())
        sensitive_tokens = [seed_subject, "seed-e2e@example.com", seed_body]

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            context.add_cookies([{"name": "ferrum_session", "value": SESSION_TOKEN, "url": BASE_URL}])
            page = context.new_page()
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.locator("#sse-status.connected").wait_for(timeout=10000)
            page.locator("#messages-body tr[data-message-id]", has_text=seed_subject).wait_for(
                timeout=10000
            )

            # 1. Three sequential deliveries + monotonic latency check
            latencies_ms = []
            for i in range(1, 4):
                subj = f"W0-ISO-{run_tag}-MSG-{i}"
                sender_email = f"sender{i}-{run_tag}@example.com"
                sender = f"Sender {i} <{sender_email}>"
                body = f"SECRET_BODY_{run_tag}_{i}"
                sensitive_tokens.extend([subj, sender_email, body])

                t0 = time.monotonic()
                deliver_email(subj, sender, body)
                loc = page.locator("#messages-body tr[data-message-id]", has_text=subj)
                loc.wait_for(timeout=10000)
                t1 = time.monotonic()
                ms = (t1 - t0) * 1000.0
                latencies_ms.append(ms)

                assert ms <= 5000.0, f"Delivery {i} exceeded 5000 ms threshold: {ms:.1f} ms"
                assert loc.count() == 1, f"DOM duplicate for {subj}"
                db_cnt = int(
                    psql_scalar(f"SELECT COUNT(*) FROM messages WHERE subject = '{subj}';")
                )
                assert db_cnt == 1, f"DB count={db_cnt} for {subj}"
                print(f"[Delivery {i}] latency={ms:.1f} ms, DOM=1, DB=1")

            # Verify no subject, sender, or body leaked into service logs
            joined_logs = "".join(log_lines)
            for tok in sensitive_tokens:
                assert tok not in joined_logs, f"Sensitive token leaked into logs: {tok}"
            print("[Privacy] Verified subject, sender, and body are absent from service logs.")

            # 2. Restart Rust service with open tab
            before_restart_ids = dom_message_ids(page)
            stop_service(proc)
            time.sleep(0.8)
            proc, log_lines2 = start_service()
            page.locator("#sse-status.connected").wait_for(timeout=15000)
            time.sleep(0.4)
            after_restart_ids = dom_message_ids(page)
            assert after_restart_ids == before_restart_ids, (
                f"Mismatch after restart: {after_restart_ids} != {before_restart_ids}"
            )

            subj4 = f"W0-ISO-{run_tag}-MSG-4-RESTART"
            t0 = time.monotonic()
            deliver_email(subj4, "Sender 4 <sender4@example.com>", "Body 4")
            loc4 = page.locator("#messages-body tr[data-message-id]", has_text=subj4)
            loc4.wait_for(timeout=10000)
            ms4 = (time.monotonic() - t0) * 1000.0
            assert loc4.count() == 1
            print(f"[Restart] List preserved ({len(after_restart_ids)} rows), post-restart delivery={ms4:.1f} ms")

            # 3. UIDVALIDITY change: expunge all, remove Maildir uidlist/index, wait >1s for new timestamp-based UIDVALIDITY, and restart dovecot
            old_uv = int(psql_scalar("SELECT uidvalidity FROM folders WHERE name = 'INBOX';"))
            compose_cmd("exec", "-T", "dovecot", "doveadm", "expunge", "-u", "test@postern.local", "mailbox", "INBOX", "all")
            compose_cmd(
                "exec",
                "-T",
                "dovecot",
                "sh",
                "-c",
                "rm -f /srv/mail/test@postern.local/Maildir/dovecot-uidlist /srv/mail/test@postern.local/Maildir/dovecot.index*",
            )
            time.sleep(1.5)
            compose_cmd("restart", "dovecot")

            # Open tab must drop stale rows and show empty INBOX without page reload
            page.locator("#messages-body td.empty", has_text="Писем пока нет").wait_for(timeout=15000)
            current_db_uv = int(psql_scalar("SELECT uidvalidity FROM folders WHERE name = 'INBOX';"))
            assert current_db_uv != old_uv, f"Expected uidvalidity to change from {old_uv}, got {current_db_uv}"
            assert dom_message_ids(page) == [], "Expected empty DOM after UIDVALIDITY change"
            assert fetch_api_messages() == [], "Expected empty API list after UIDVALIDITY change"
            print(f"[UIDVALIDITY] Changed {old_uv} -> {current_db_uv}; stale rows cleared, empty INBOX rendered without reload.")

            # Next message in new generation appears exactly once and matches API
            subj_new_gen = f"W0-ISO-{run_tag}-NEW-GEN-1"
            deliver_email(subj_new_gen, "Gen2 <gen2@example.com>", "New generation body")
            loc_ng = page.locator("#messages-body tr[data-message-id]", has_text=subj_new_gen)
            loc_ng.wait_for(timeout=10000)
            assert loc_ng.count() == 1
            api_ng = fetch_api_messages()
            dom_ng_ids = dom_message_ids(page)
            assert len(api_ng) == 1, f"Expected 1 API message in new generation, got {api_ng}"
            assert dom_ng_ids == [api_ng[0]["id"]], (
                f"New generation DOM IDs {dom_ng_ids} != API ID {[api_ng[0]['id']]}"
            )
            print(f"[UIDVALIDITY] New generation message appeared once (DOM={dom_ng_ids}, API={[api_ng[0]['id']]}).")

            # 4. SSE Lagged + HTTP 500 on first resync list fetch + automatic retry recovery
            stop_service(proc)
            proc, lag_logs = start_service(
                {
                    "SSE_BROADCAST_CAPACITY": "2",
                    "SSE_STREAM_DELAY_MS": "250",
                }
            )
            page.locator("#sse-status.connected").wait_for(timeout=15000)
            time.sleep(0.5)

            route_state = {"armed": True, "intercepted": 0, "statuses": []}

            def handle_messages_route(route):
                if route_state["armed"] and route_state["intercepted"] == 0:
                    route_state["intercepted"] += 1
                    route.fulfill(status=500, content_type="text/plain", body="Simulated 500")
                    return
                route.continue_()

            def on_messages_response(resp):
                if resp.url.endswith("/api/v1/messages") and route_state["armed"]:
                    route_state["statuses"].append(resp.status)

            page.on("response", on_messages_response)
            page.route("**/api/v1/messages", handle_messages_route)

            # Burst 6 emails in one Dovecot shell loop so sync_new_uids overflows capacity=2
            burst_script = ""
            burst_subjects = []
            for k in range(1, 7):
                s = f"W0-ISO-{run_tag}-LAG-{k}"
                burst_subjects.append(s)
                burst_script += (
                    f"printf 'From: Lag {k} <lag{k}@example.com>\\r\\n"
                    f"To: test@postern.local\\r\\n"
                    f"Subject: {s}\\r\\n"
                    f"Message-ID: <lag-{run_tag}-{k}@postern.local>\\r\\n"
                    f"\\r\\nLag body {k}\\r\\n' | doveadm save -u test@postern.local -m INBOX; "
                )
            compose_cmd("exec", "-T", "dovecot", "sh", "-c", burst_script)

            # Wait for resync reason='lagged', automatic retry (500 -> 200), and last burst message in DOM
            page.locator("#sse-status[data-last-resync-reason='lagged']").wait_for(timeout=15000)
            page.locator("#messages-body tr[data-message-id]", has_text=burst_subjects[-1]).wait_for(
                timeout=15000
            )
            retry_deadline = time.monotonic() + 10.0
            while time.monotonic() < retry_deadline:
                if len(route_state["statuses"]) >= 2 and route_state["statuses"][-1] == 200:
                    break
                time.sleep(0.1)

            page.unroute("**/api/v1/messages", handle_messages_route)

            # SSE must remain connected throughout
            assert page.locator("#sse-status.connected").count() == 1, "SSE disconnected during 500 retry"
            assert route_state["statuses"][0] == 500, f"Expected first resync fetch to return 500, got {route_state['statuses']}"
            assert 200 in route_state["statuses"][1:], f"Expected automatic retry 200 after 500, got {route_state['statuses']}"

            lag_log_text = "".join(lag_logs)
            assert "SSE broadcast lagged; emitting resync" in lag_log_text, (
                "Expected lagged warning in service logs"
            )

            dom_ids = dom_message_ids(page)
            api_ids = [m["id"] for m in fetch_api_messages()]
            assert dom_ids == api_ids, f"DOM IDs {dom_ids} != API IDs {api_ids}"
            print(
                f"[SSE Lagged + 500 Retry] statuses={route_state['statuses']}; "
                f"ordered DOM IDs == API IDs ({len(dom_ids)} rows): {dom_ids}"
            )

            browser.close()

        print("ALL ISOLATED W0 E2E CHECKS PASSED!")
        print("Latencies (ms):", [round(x, 1) for x in latencies_ms])
    finally:
        if proc is not None:
            stop_service(proc)
        compose_cmd("down", "-v", check=False)


if __name__ == "__main__":
    main()
