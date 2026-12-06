import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from email.utils import formatdate
from playwright.sync_api import sync_playwright

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_10k"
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


def psql_lines(query: str) -> list[str]:
    out = psql_scalar(query)
    return [line.strip() for line in out.splitlines() if line.strip()]


SESSION_TOKEN = "e2e-10k-session-token"


def wait_for_http(url: str, timeout: float = 30.0):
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


def start_service():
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
    return page.locator("#messages-body tr[data-message-id]").evaluate_all(
        "els => els.map(el => Number(el.dataset.messageId))"
    )


def deliver_single_email(subject: str, sender: str, message_id: str, body: str):
    eml = (
        f"From: {sender}\r\n"
        f"To: test@postern.local\r\n"
        f"Subject: {subject}\r\n"
        f"Message-ID: <{message_id}>\r\n"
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


def main():
    print("Building Rust binary...")
    subprocess.run(["cargo", "build", "--target-dir", TARGET_DIR], cwd=WORKDIR, check=True)

    compose_cmd("down", "-v", check=False)
    compose_cmd("up", "-d")
    wait_for_postgres()
    time.sleep(1.5)

    proc = None
    try:
        # 1. Generate 10,000 synthetic messages in isolated Dovecot Maildir
        t_prep0 = time.monotonic()
        gen_script = r"""
mkdir -p /srv/mail/test@postern.local/Maildir/cur /srv/mail/test@postern.local/Maildir/new /srv/mail/test@postern.local/Maildir/tmp
awk 'BEGIN {
  for (i = 1; i <= 10000; i++) {
    fname = sprintf("/srv/mail/test@postern.local/Maildir/new/1796455000.M%06dP1.dovecot", i);
    printf "From: Bulk Sender <%05d@example.com>\r\nTo: test@postern.local\r\nSubject: Bulk W0 %05d\r\nMessage-ID: <w0-10k-%05d@postern.local>\r\nDate: Sat, 05 Dec 2026 07:00:00 +0000\r\n\r\nSynthetic body %05d\r\n", i, i, i, i > fname;
    close(fname);
  }
}'
chown -R 1000:1000 /srv/mail/test@postern.local
doveadm force-resync -u test@postern.local INBOX
"""
        compose_cmd("exec", "-T", "dovecot", "sh", "-c", gen_script)
        status_out = compose_cmd(
            "exec",
            "-T",
            "dovecot",
            "doveadm",
            "mailbox",
            "status",
            "-u",
            "test@postern.local",
            "messages uidnext uidvalidity",
            "INBOX",
        ).stdout.decode("utf-8").strip()
        t_prep1 = time.monotonic()
        prep_sec = t_prep1 - t_prep0

        m = re.search(r"messages=(\d+)", status_out)
        assert m and int(m.group(1)) == 10000, f"Expected 10000 messages in Dovecot, got: {status_out}"

        # Confirm PostgreSQL messages table does not exist yet (or is empty)
        table_exists = psql_scalar(
            "SELECT to_regclass('public.messages') IS NOT NULL;"
        )
        assert table_exists == "f", f"Expected messages table not to exist before start, got: {table_exists}"
        print(f"[Prep] Dovecot status: {status_out} (prep={prep_sec:.2f}s); PostgreSQL messages table absent.")

        # 2. Start Rust service and measure time until all 10,000 rows are committed in PostgreSQL
        t_sync0 = time.monotonic()
        proc, log_lines = start_service()

        deadline = time.monotonic() + 180.0
        synced_count = 0
        while time.monotonic() < deadline:
            synced_count = int(
                psql_scalar(
                    "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id WHERE m.uidvalidity = f.uidvalidity;"
                )
                or "0"
            )
            if synced_count >= 10000:
                break
            time.sleep(0.25)

        t_sync1 = time.monotonic()
        sync_sec = t_sync1 - t_sync0
        assert synced_count == 10000, f"Expected 10000 synced rows, got {synced_count}"
        print(f"[Sync] 10,000 messages synced to PostgreSQL in {sync_sec:.2f}s")

        # 3. Completeness proof on Message-IDs and duplicates
        actual_ids = psql_lines(
            "SELECT m.message_id FROM messages m JOIN folders f ON f.id = m.folder_id WHERE m.uidvalidity = f.uidvalidity;"
        )
        expected_set = {f"w0-10k-{i:05d}@postern.local" for i in range(1, 10001)}
        actual_set = set(actual_ids)
        missing = expected_set - actual_set
        extra = actual_set - expected_set
        dup_uid_groups = int(
            psql_scalar(
                "SELECT COUNT(*) FROM (SELECT 1 FROM messages GROUP BY folder_id, uidvalidity, uid HAVING COUNT(*) > 1) t;"
            )
        )

        print(
            f"[Completeness] total_rows={len(actual_ids)}, unique_message_ids={len(actual_set)}, "
            f"missing={len(missing)}, extra={len(extra)}, uid_duplicates={dup_uid_groups}"
        )
        assert len(actual_ids) == 10000
        assert len(actual_set) == 10000
        assert len(missing) == 0, f"Missing sample: {list(missing)[:5]}"
        assert len(extra) == 0, f"Extra sample: {list(extra)[:5]}"
        assert dup_uid_groups == 0

        # 4. Restart service, verify preservation, open browser, deliver #10,001, compare top 200
        stop_service(proc)
        proc, log_lines2 = start_service()

        # Wait for IMAP connected in logs
        imap_deadline = time.monotonic() + 20.0
        while time.monotonic() < imap_deadline:
            if any("IMAP connected to INBOX" in ln for ln in log_lines2):
                break
            time.sleep(0.1)
        assert any("IMAP connected to INBOX" in ln for ln in log_lines2), "IMAP did not reconnect after restart"

        preserved_count = int(
            psql_scalar(
                "SELECT COUNT(*) FROM messages m JOIN folders f ON f.id = m.folder_id WHERE m.uidvalidity = f.uidvalidity;"
            )
        )
        assert preserved_count == 10000, f"Expected 10000 rows after restart, got {preserved_count}"
        print(f"[Restart] Preserved {preserved_count} rows and reconnected to INBOX.")

        ensure_test_session()
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            context = browser.new_context()
            context.add_cookies([{"name": "ferrum_session", "value": SESSION_TOKEN, "url": BASE_URL}])
            page = context.new_page()
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.locator("#sse-status.connected").wait_for(timeout=10000)
            page.locator("#messages-body tr[data-message-id]").first.wait_for(timeout=10000)

            subj_10001 = "W0-10K-MSG-10001"
            msg_id_10001 = "w0-10k-10001@postern.local"
            deliver_single_email(subj_10001, "Tester 10001 <t10001@example.com>", msg_id_10001, "Body 10001")

            loc_10001 = page.locator("#messages-body tr[data-message-id]", has_text=subj_10001)
            loc_10001.wait_for(timeout=10000)
            assert loc_10001.count() == 1, f"Expected 1 DOM row for #10001, got {loc_10001.count()}"

            db_10001 = int(
                psql_scalar(f"SELECT COUNT(*) FROM messages WHERE message_id = '{msg_id_10001}';")
            )
            assert db_10001 == 1, f"Expected 1 DB row for #10001, got {db_10001}"

            dom_ids = dom_message_ids(page)
            api_ids = [m["id"] for m in fetch_api_messages()]
            db_ids = [
                int(x)
                for x in psql_lines(
                    "SELECT m.id FROM messages m JOIN folders f ON f.id = m.folder_id "
                    "WHERE m.uidvalidity = f.uidvalidity ORDER BY m.id DESC LIMIT 200;"
                )
            ]

            assert len(dom_ids) == 200, f"Expected 200 DOM rows, got {len(dom_ids)}"
            assert dom_ids == api_ids == db_ids, (
                f"Top-200 mismatch: dom==api:{dom_ids == api_ids}, api==db:{api_ids == db_ids}"
            )
            print(
                f"[10001st + Top-200] #10001 delivered once (DOM=1, DB=1); "
                f"top-200 ordered IDs match across DOM, API, and DB (first={dom_ids[0]}, last={dom_ids[-1]})."
            )
            browser.close()

        print("10,000-MESSAGE W0 SYNC CHECK PASSED!")
    finally:
        if proc is not None:
            stop_service(proc)
        compose_cmd("down", "-v", check=False)


if __name__ == "__main__":
    main()
