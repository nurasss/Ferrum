"""End-to-end check of the planned Ferrum address scheme on a local stand.

Stand:
  * isolated PostgreSQL 127.0.0.1:15432 and Dovecot 127.0.0.1:11143
    (docker-compose.test.yml, project ``ferrum_proxy_test``)
  * isolated Ferrum on 127.0.0.1:13000 (the main instance on :3000 is untouched)
  * local reverse proxy on 127.0.0.1:18080 with two virtual hosts
    (ferrum.nuras.space / mail.ferrum.nuras.space), routed by the Host header

No public DNS, hosts file, certificates or firewall rules are changed.

Usage:
    python tests/check_routing_proxy.py
"""

import email.utils
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.test.yml")
COMPOSE_PROJECT = "ferrum_proxy_test"
BIN_PATH = os.path.join(WORKDIR, "target", "debug", "postern-w0.exe")
PROXY_SCRIPT = os.path.join(WORKDIR, "tests", "proxy", "local_proxy.py")
USERS_FILE = os.path.join(WORKDIR, "docker", "dovecot", "users")

FERRUM_PORT = 13000
PROXY_PORT = 18080
PG_PORT = 15432
IMAP_PORT = 11143

LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
LOGIN_LOCATION = "https://mail.ferrum.nuras.space/"

results: list[tuple[str, str, str, bool]] = []


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def compose(*args: str, check: bool = True, input_text: str | None = None):
    return subprocess.run(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args],
        cwd=WORKDIR,
        capture_output=True,
        text=True,
        input=input_text,
        check=check,
    )


def wait_port(host: str, port: int, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.2)
    return False


def wait_for_postgres(timeout: float = 90.0) -> bool:
    """A fresh volume answers pg_isready from the temporary initdb server and
    then restarts, so require a real query before starting Ferrum."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "postern",
            "-d",
            "postern_w0",
            "-tAc",
            "SELECT 1;",
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "1":
            return True
        time.sleep(0.5)
    return False


def wait_http(port: int, path: str, timeout: float = 90.0, proc=None) -> bool:
    """Ferrum is ready when its API answers; the child's stdout is
    block-buffered when redirected, so its log lines cannot be polled."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status in (200, 401, 403):
                return True
        except OSError:
            pass
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


def http_get(host_header: str, path: str, port: int = PROXY_PORT, timeout: float = 20.0, cookie: str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Host": host_header}
        if cookie:
            headers["Cookie"] = f"ferrum_session={cookie}"
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    finally:
        conn.close()


def ensure_session(user_email: str, token: str) -> None:
    sql = (
        "INSERT INTO users (email) VALUES ('proxy-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'proxy-owner@postern.local') WHERE email = '{user_email}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'proxy-owner@postern.local'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )
    compose("exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0", "-v", "ON_ERROR_STOP=1", "-c", sql)
def read_test_account() -> tuple[str, str]:
    with open(USERS_FILE, "r", encoding="utf-8") as fh:
        line = fh.readline().strip()
    user, _, password = line.partition(":")
    return user, password.replace("{PLAIN}", "")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    user, password = read_test_account()
    logs_dir = tempfile.mkdtemp(prefix="ferrum_proxy_")
    ferrum_log = os.path.join(logs_dir, "ferrum.log")
    proxy_log = os.path.join(logs_dir, "proxy.log")
    ferrum_proc = None
    proxy_proc = None
    compose_up = False

    try:
        if not os.path.exists(BIN_PATH):
            subprocess.run(["cargo", "build"], cwd=WORKDIR, check=True)

        print("[1/5] starting isolated PostgreSQL and Dovecot", flush=True)
        compose("down", "-v", check=False)
        compose("up", "-d")
        compose_up = True
        if not wait_for_postgres(120) or not wait_port("127.0.0.1", IMAP_PORT, 90):
            print("isolated stand did not become ready", file=sys.stderr)
            return 1

        print("[2/5] starting isolated Ferrum on 127.0.0.1:13000", flush=True)
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": f"postgres://postern:postern_dev_password@127.0.0.1:{PG_PORT}/postern_w0",
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(IMAP_PORT),
                "IMAP_TLS": "false",
                "IMAP_USER": user,
                "IMAP_PASS": password,
                "HTTP_BIND": f"127.0.0.1:{FERRUM_PORT}",
                "RUST_LOG": "postern_w0=info,sqlx=warn",
                "NO_COLOR": "1",
            }
        )
        ferrum_log_fh = open(ferrum_log, "w", encoding="utf-8")
        ferrum_proc = subprocess.Popen(
            [BIN_PATH], cwd=WORKDIR, env=env, stdout=ferrum_log_fh, stderr=subprocess.STDOUT
        )
        if not wait_http(FERRUM_PORT, "/api/v1/messages", 120, ferrum_proc):
            with open(ferrum_log, "r", encoding="utf-8", errors="replace") as fh:
                print(fh.read()[-3000:], file=sys.stderr)
            print("Ferrum API did not become ready", file=sys.stderr)
            return 1

        print("[3/5] starting local two-vhost proxy on 127.0.0.1:18080", flush=True)
        proxy_log_fh = open(proxy_log, "w", encoding="utf-8")
        proxy_proc = subprocess.Popen(
            [sys.executable, PROXY_SCRIPT, "--port", str(PROXY_PORT), "--upstream", f"127.0.0.1:{FERRUM_PORT}"],
            cwd=WORKDIR,
            stdout=proxy_log_fh,
            stderr=subprocess.STDOUT,
        )
        if not wait_port("127.0.0.1", PROXY_PORT, 30):
            print("proxy did not start", file=sys.stderr)
            return 1

        print("[4/5] checking routes through the proxy", flush=True)

        status, _, body = http_get(LANDING_HOST, "/")
        record(
            f"https://{LANDING_HOST}/ (proxy :18080)",
            "200, заглушка лендинга",
            f"{status}, marker={'landing-placeholder' in body.decode('utf-8', 'replace')}",
            status == 200 and b'data-test-marker="landing-placeholder"' in body,
        )

        status, headers, _ = http_get(LANDING_HOST, "/login")
        location = headers.get("location", "<none>")
        record(
            f"https://{LANDING_HOST}/login",
            f"302 Location: {LOGIN_LOCATION}",
            f"{status} Location: {location}",
            status == 302 and location == LOGIN_LOCATION,
        )

        status, _, _ = http_get(LANDING_HOST, "/api/v1/messages")
        record(
            f"https://{LANDING_HOST}/api/v1/messages",
            "404 (API недоступен на хосте лендинга)",
            str(status),
            status == 404,
        )

        status, _, _ = http_get(LANDING_HOST, "/api/v1/events")
        record(
            f"https://{LANDING_HOST}/api/v1/events",
            "404",
            str(status),
            status == 404,
        )

        status, _, body = http_get(MAIL_HOST, "/")
        text = body.decode("utf-8", "replace")
        record(
            f"https://{MAIL_HOST}/",
            "200, HTML почтовой панели Ferrum",
            f"{status}, panel={'Ferrum — INBOX' in text}",
            status == 200 and "Ferrum — INBOX" in text,
        )

        sess_tok = f"tok-proxy-{int(time.time())}"
        ensure_session(user, sess_tok)

        status, _, _ = http_get(MAIL_HOST, "/api/v1/messages")
        record(
            f"https://{MAIL_HOST}/api/v1/messages без cookie",
            "401 (граница сессии Ferrum)",
            str(status),
            status == 401,
        )

        status, _, _ = http_get(MAIL_HOST, "/api/v1/events")
        record(
            f"https://{MAIL_HOST}/api/v1/events без cookie",
            "401 (граница сессии Ferrum)",
            str(status),
            status == 401,
        )

        status, headers, body = http_get(MAIL_HOST, "/api/v1/messages", cookie=sess_tok)
        try:
            messages = json.loads(body)
            shape = f"{status}, JSON list len={len(messages)}"
            ok_json = status == 200 and isinstance(messages, list)
        except json.JSONDecodeError:
            shape = f"{status}, not JSON: {body[:80]!r}"
            ok_json = False
        record(f"https://{MAIL_HOST}/api/v1/messages с cookie", "200, JSON-массив", shape, ok_json)

        print("[5/5] SSE through the proxy with a synthetic message", flush=True)
        sse_conn = http.client.HTTPConnection("127.0.0.1", PROXY_PORT, timeout=45)
        sse_conn.request(
            "GET",
            "/api/v1/events",
            headers={"Host": MAIL_HOST, "Accept": "text/event-stream", "Cookie": f"ferrum_session={sess_tok}"},
        )
        sse_resp = sse_conn.getresponse()
        ctype = sse_resp.getheader("Content-Type", "<none>")
        record(
            f"https://{MAIL_HOST}/api/v1/events",
            "200, Content-Type: text/event-stream",
            f"{sse_resp.status}, Content-Type: {ctype}",
            sse_resp.status == 200 and "text/event-stream" in ctype,
        )

        subject = f"PROXY-SSE-{int(time.time())}"
        stream_lines: list[str] = []
        event_seen = threading.Event()

        def pump() -> None:
            try:
                while True:
                    raw = sse_resp.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    stream_lines.append(line)
                    if line.strip() == "event: new_message":
                        event_seen.set()
            except Exception as exc:  # socket timeout / connection closed
                stream_lines.append(f"!stream-error {type(exc).__name__}: {exc}")

        threading.Thread(target=pump, daemon=True).start()

        raw_message = (
            f"From: Proxy Check <check@ferrum.test>\n"
            f"To: {user}\n"
            f"Subject: {subject}\n"
            f"Message-ID: <{subject.lower()}@ferrum.test>\n"
            f"Date: {email.utils.formatdate(localtime=True)}\n"
            "\n"
            "Synthetic message for the routing/SSE check. Test data only.\n"
        )
        compose(
            "exec",
            "-T",
            "dovecot",
            "doveadm",
            "save",
            "-u",
            user,
            "-m",
            "INBOX",
            input_text=raw_message,
        )

        got_event = event_seen.wait(timeout=40)
        payload_ok = any(subject in line for line in stream_lines)
        record(
            "SSE: синтетическое письмо, открытый поток через прокси",
            f"event: new_message с {subject} на том же соединении",
            f"event={got_event}, subject_in_payload={payload_ok}, lines={len(stream_lines)}",
            got_event and payload_ok,
        )

        try:
            sse_conn.close()
        except Exception:
            pass

        status, _, body = http_get(MAIL_HOST, "/api/v1/messages", cookie=sess_tok)
        listed = subject.encode() in body
        record(
            f"https://{MAIL_HOST}/api/v1/messages после доставки",
            "200, письмо присутствует в списке",
            f"{status}, listed={listed}",
            status == 200 and listed,
        )

        total = len(results)
        passed = sum(1 for *_, ok in results if ok)
        print(f"\n{passed}/{total} checks passed", flush=True)
        return 0 if passed == total else 1

    finally:
        if proxy_proc is not None and proxy_proc.poll() is None:
            proxy_proc.terminate()
            try:
                proxy_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy_proc.kill()
        if ferrum_proc is not None and ferrum_proc.poll() is None:
            ferrum_proc.terminate()
            try:
                ferrum_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                ferrum_proc.kill()
        if compose_up:
            compose("down", "-v", check=False)


if __name__ == "__main__":
    sys.exit(main())
