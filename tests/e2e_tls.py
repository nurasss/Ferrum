import os
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from email.utils import formatdate
from playwright.sync_api import sync_playwright

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_tls"
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.tls.yml")
TEST_TARGET_DIR = os.path.join(WORKDIR, "target", "test-tls")
BIN_PATH = os.path.join(TEST_TARGET_DIR, "debug", "postern-w0.exe")
BASE_URL = "http://127.0.0.1:16300"
TEST_HTTP_PORT = 16300


class StartupFailure(RuntimeError):
    def __init__(self, stage: str, exit_code: int | None, output_tail: str, elapsed_sec: float):
        self.stage = stage
        self.exit_code = exit_code
        self.output_tail = output_tail
        self.elapsed_sec = elapsed_sec
        super().__init__(
            f"Startup failed at stage={stage} after {elapsed_sec:.2f}s (exit_code={exit_code}):\n{output_tail}"
        )


def mask_secrets(text: str, secrets: list[str]) -> str:
    masked = text
    for sec in secrets:
        if sec:
            masked = masked.replace(sec, "[REDACTED]")
    return masked


def is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) != 0


def wait_port_free(host: str, port: int, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_free(host, port):
            return
        time.sleep(0.1)
    raise RuntimeError(f"Port {host}:{port} remained occupied after {timeout}s")


def compose_cmd(certs_dir: str, *args: str, input_bytes: bytes | None = None, check: bool = True):
    env = os.environ.copy()
    env["TLS_CERTS_DIR"] = certs_dir
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args]
    return subprocess.run(
        cmd,
        cwd=WORKDIR,
        env=env,
        input=input_bytes,
        capture_output=True,
        check=check,
    )


def wait_for_postgres(certs_dir: str, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose_cmd(
            certs_dir,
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
    raise RuntimeError("Isolated TLS PostgreSQL did not become ready")


def psql_scalar(certs_dir: str, query: str) -> str:
    res = compose_cmd(
        certs_dir,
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


def dovecot_logs(certs_dir: str) -> str:
    res = compose_cmd(certs_dir, "logs", "--no-color", "dovecot")
    return res.stdout.decode("utf-8", errors="replace") + res.stderr.decode("utf-8", errors="replace")


def generate_temp_certs(certs_dir: str):
    script = """
set -e
openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -keyout /certs/ca.key -out /certs/ca.crt \
  -subj "/CN=Ferrum Test CA"

openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -keyout /certs/untrusted_ca.key -out /certs/untrusted_ca.crt \
  -subj "/CN=Ferrum Untrusted CA"

cat >/certs/server.ext <<'EOF'
subjectAltName=DNS:imap.ferrum.test,IP:127.0.0.1
extendedKeyUsage=serverAuth
EOF

openssl req -newkey rsa:2048 -nodes \
  -keyout /certs/server.key -out /certs/server.csr \
  -subj "/CN=imap.ferrum.test"

openssl x509 -req -in /certs/server.csr -CA /certs/ca.crt -CAkey /certs/ca.key \
  -CAcreateserial -out /certs/server.crt -days 2 -extfile /certs/server.ext

chmod 644 /certs/ca.crt /certs/untrusted_ca.crt /certs/server.crt /certs/server.key
"""
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{certs_dir}:/certs",
            "--entrypoint",
            "sh",
            "dovecot/dovecot:2.3-latest",
            "-c",
            script,
        ],
        check=True,
        capture_output=True,
    )


def build_test_binary() -> float:
    t0 = time.monotonic()
    subprocess.run(
        ["cargo", "build", "--target-dir", TEST_TARGET_DIR],
        cwd=WORKDIR,
        check=True,
    )
    return time.monotonic() - t0


def start_ferrum(use_cargo_run: bool, extra_env: dict[str, str]):
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": "postgres://postern:postern_dev_password@127.0.0.1:16432/postern_w0",
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": "11993",
            "IMAP_USER": "test@postern.local",
            "IMAP_PASS": "testpass123",
            "IMAP_TLS": "true",
            "HTTP_BIND": f"127.0.0.1:{TEST_HTTP_PORT}",
            "RUST_LOG": "postern_w0=info,sqlx=warn",
        }
    )
    env.update(extra_env)

    cmd = ["cargo", "run", "--target-dir", TEST_TARGET_DIR] if use_cargo_run else [BIN_PATH]
    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=WORKDIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    spawn_sec = time.monotonic() - t0
    log_lines: list[str] = []

    def reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            log_lines.append(line)

    threading.Thread(target=reader, daemon=True).start()
    return proc, log_lines, spawn_sec


def stop_proc_tree(proc: subprocess.Popen | None):
    if proc is None:
        return
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    wait_port_free("127.0.0.1", TEST_HTTP_PORT, timeout=5.0)


def ensure_tls_session(certs_dir: str, token: str) -> None:
    sql = (
        "INSERT INTO users (email) VALUES ('tls-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        "UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'tls-owner@postern.local') "
        "WHERE email = 'test@postern.local'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'tls-owner@postern.local'), "
        f"sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )
    compose_cmd(
        certs_dir,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postern",
        "-d",
        "postern_w0",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql,
    )


def wait_for_http_with_process(
    proc: subprocess.Popen,
    log_lines: list[str],
    url: str,
    secrets: list[str],
    timeout: float = 20.0,
) -> tuple[float, int]:
    t0 = time.monotonic()
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            time.sleep(0.05)
            tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
            raise StartupFailure("http_ready", rc, tail, time.monotonic() - t0)
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return time.monotonic() - t0, resp.status
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return time.monotonic() - t0, exc.code
            time.sleep(0.1)
        except Exception:
            time.sleep(0.1)
    tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
    raise StartupFailure("http_ready_timeout", proc.poll(), tail, time.monotonic() - t0)


def wait_for_log_line(
    proc: subprocess.Popen,
    log_lines: list[str],
    needle: str,
    secrets: list[str],
    timeout: float = 15.0,
) -> float:
    t0 = time.monotonic()
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        if any(needle in ln for ln in log_lines):
            return time.monotonic() - t0
        rc = proc.poll()
        if rc is not None:
            time.sleep(0.05)
            if any(needle in ln for ln in log_lines):
                return time.monotonic() - t0
            tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
            raise StartupFailure("log_wait", rc, tail, time.monotonic() - t0)
        time.sleep(0.1)
    tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
    raise StartupFailure("log_wait_timeout", proc.poll(), tail, time.monotonic() - t0)


def wait_for_imap_idle(
    proc: subprocess.Popen,
    log_lines: list[str],
    secrets: list[str],
    timeout: float = 20.0,
) -> float:
    t0 = time.monotonic()
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            time.sleep(0.05)
            tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
            raise StartupFailure("imap_idle", rc, tail, time.monotonic() - t0)
        if any("IMAP entered IDLE for INBOX (tls=true)" in ln for ln in log_lines):
            return time.monotonic() - t0
        time.sleep(0.1)
    tail = mask_secrets("".join(log_lines[-20:]).strip(), secrets)
    raise StartupFailure("imap_idle_timeout", proc.poll(), tail, time.monotonic() - t0)


def deliver_email(certs_dir: str, subject: str, sender: str, body: str):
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
        certs_dir,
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


def assert_no_login_in_dovecot_slice(slice_logs: str, case_name: str):
    assert "(no auth attempts" in slice_logs, (
        f"{case_name}: expected Dovecot '(no auth attempts ...)' confirmation in logs: {slice_logs}"
    )
    for line in slice_logs.splitlines():
        if "imap-login" in line and "Login:" in line:
            raise AssertionError(f"{case_name}: unexpected Dovecot login line: {line}")
        for tok in ("passwd-file(", "Authenticated"):
            if tok in line:
                raise AssertionError(f"{case_name}: unexpected Dovecot auth activity: {line}")


def main():
    build_sec = build_test_binary()
    print(f"[Build] target-dir={TEST_TARGET_DIR} finished in {build_sec:.2f}s")

    # Automatic fail-fast diagnostic check with invalid config (must fail before 20s HTTP timeout)
    bad_secret = "synth-secret-fail-fast"
    proc_bad, logs_bad, _ = start_ferrum(
        use_cargo_run=False,
        extra_env={"IMAP_TLS": "treu", "IMAP_PASS": bad_secret},
    )
    try:
        try:
            wait_for_http_with_process(
                proc_bad, logs_bad, f"{BASE_URL}/api/v1/messages", [bad_secret], timeout=20.0
            )
            raise AssertionError("Expected fail-fast StartupFailure for IMAP_TLS=treu")
        except StartupFailure as sf:
            assert sf.stage == "http_ready", f"Unexpected stage: {sf.stage}"
            assert sf.exit_code == 1, f"Expected exit_code=1, got {sf.exit_code}"
            assert sf.elapsed_sec < 5.0, f"Expected fast failure <5s, took {sf.elapsed_sec:.2f}s"
            assert "IMAP_TLS" in sf.output_tail, f"Expected IMAP_TLS in output: {sf.output_tail}"
            assert bad_secret not in sf.output_tail, "Secret leaked into diagnostic output!"
            print(
                f"[Fail-fast check] stage={sf.stage}, exit_code={sf.exit_code}, "
                f"elapsed={sf.elapsed_sec:.2f}s (<20s timeout), secret masked."
            )
    finally:
        stop_proc_tree(proc_bad)

    with tempfile.TemporaryDirectory(prefix="ferrum_tls_") as certs_dir:
        print(f"Generating temporary CA and server certificates in {certs_dir}...")
        generate_temp_certs(certs_dir)

        compose_cmd(certs_dir, "down", "-v", check=False)
        compose_cmd(certs_dir, "up", "-d")
        wait_for_postgres(certs_dir)
        time.sleep(1.5)

        proc = None
        try:
            ca_crt = os.path.join(certs_dir, "ca.crt")
            untrusted_crt = os.path.join(certs_dir, "untrusted_ca.crt")

            # Case 1: Trusted CA + matching hostname, launched via `cargo run --target-dir ...`
            proc, logs1, spawn_sec = start_ferrum(
                use_cargo_run=True,
                extra_env={
                    "IMAP_TLS_CA_CERT": ca_crt,
                    "IMAP_TLS_SERVER_NAME": "imap.ferrum.test",
                },
            )
            http_sec, http_st1 = wait_for_http_with_process(
                proc, logs1, f"{BASE_URL}/api/v1/messages", ["testpass123"], timeout=25.0
            )
            idle_sec = wait_for_imap_idle(proc, logs1, ["testpass123"], timeout=20.0)
            tls_tok = f"tok-tls-{int(time.time())}"
            ensure_tls_session(certs_dir, tls_tok)

            with sync_playwright() as p:
                browser = p.chromium.launch(channel="chrome", headless=True)
                context = browser.new_context()
                context.add_cookies([{"name": "ferrum_session", "value": tls_tok, "url": BASE_URL}])
                page = context.new_page()
                page.goto(BASE_URL, wait_until="domcontentloaded")
                page.locator("#sse-status.connected").wait_for(timeout=10000)

                run_tag = int(time.time())
                subj = f"W0-TLS-{run_tag}-OK"
                t0 = time.monotonic()
                deliver_email(certs_dir, subj, "TLS Tester <tls@example.com>", "TLS body")
                loc = page.locator("#messages-body tr[data-message-id]", has_text=subj)
                loc.wait_for(timeout=10000)
                latency_ms = (time.monotonic() - t0) * 1000.0

                assert loc.count() == 1, f"Expected 1 DOM row, got {loc.count()}"
                db_cnt = int(
                    psql_scalar(certs_dir, f"SELECT COUNT(*) FROM messages WHERE subject = '{subj}';")
                )
                assert db_cnt == 1, f"Expected 1 DB row, got {db_cnt}"
                assert latency_ms <= 5000.0, f"TLS delivery exceeded 5000ms: {latency_ms:.1f}ms"
                print(
                    f"[TLS Case 1: Trusted CA + valid SAN] HTTP_ready=(status={http_st1}, {http_sec:.2f}s), "
                    f"IMAP_TLS=IDLE ({idle_sec:.2f}s), cargo_run=(build={build_sec:.2f}s, spawn={spawn_sec:.2f}s), "
                    f"latency={latency_ms:.1f} ms, DOM=1, DB=1"
                )
                context.close()
                browser.close()

            stop_proc_tree(proc)
            proc = None

            # Case 2: Untrusted CA + matching hostname -> must fail TLS before LOGIN
            dovecot_before_c2 = len(dovecot_logs(certs_dir))
            proc, logs2, _ = start_ferrum(
                use_cargo_run=False,
                extra_env={
                    "IMAP_TLS_CA_CERT": untrusted_crt,
                    "IMAP_TLS_SERVER_NAME": "imap.ferrum.test",
                },
            )
            http_sec2, http_st2 = wait_for_http_with_process(
                proc, logs2, f"{BASE_URL}/api/v1/messages", ["testpass123"], timeout=15.0
            )
            wait_for_log_line(proc, logs2, "IMAP TLS handshake failed", ["testpass123"], timeout=15.0)
            stop_proc_tree(proc)
            proc = None

            ferrum_log2 = "".join(logs2)
            dovecot_slice2 = dovecot_logs(certs_dir)[dovecot_before_c2:]
            assert "IMAP TLS handshake failed" in ferrum_log2, f"Expected TLS handshake failure in: {ferrum_log2}"
            assert "UnknownIssuer" in ferrum_log2 or "invalid peer certificate" in ferrum_log2, (
                f"Expected untrusted CA error in: {ferrum_log2}"
            )
            assert "imap-login:" in dovecot_slice2, f"Expected connection attempt in Dovecot logs: {dovecot_slice2}"
            assert_no_login_in_dovecot_slice(dovecot_slice2, "Case 2 (Untrusted CA)")
            print(
                f"[TLS Case 2: Untrusted CA] HTTP_ready=(status={http_st2}, {http_sec2:.2f}s), "
                "IMAP_TLS=rejected (UnknownIssuer / untrusted CA before LOGIN; 0 auth/login attempts in Dovecot)"
            )

            # Case 3: Trusted CA + mismatched hostname -> must reach TLS server and fail on name before LOGIN
            dovecot_before_c3 = len(dovecot_logs(certs_dir))
            proc, logs3, _ = start_ferrum(
                use_cargo_run=False,
                extra_env={
                    "IMAP_TLS_CA_CERT": ca_crt,
                    "IMAP_TLS_SERVER_NAME": "wrong.ferrum.test",
                },
            )
            http_sec3, http_st3 = wait_for_http_with_process(
                proc, logs3, f"{BASE_URL}/api/v1/messages", ["testpass123"], timeout=15.0
            )
            wait_for_log_line(proc, logs3, "IMAP TLS handshake failed", ["testpass123"], timeout=15.0)
            stop_proc_tree(proc)
            proc = None

            ferrum_log3 = "".join(logs3)
            dovecot_slice3 = dovecot_logs(certs_dir)[dovecot_before_c3:]
            assert "IMAP TLS handshake failed" in ferrum_log3, f"Expected TLS handshake failure in: {ferrum_log3}"
            assert "NotValidForName" in ferrum_log3 or "not valid for name" in ferrum_log3, (
                f"Expected hostname mismatch error in: {ferrum_log3}"
            )
            assert "imap-login:" in dovecot_slice3, f"Expected connection to reach Dovecot TLS server: {dovecot_slice3}"
            assert_no_login_in_dovecot_slice(dovecot_slice3, "Case 3 (Hostname mismatch)")
            print(
                f"[TLS Case 3: Hostname mismatch] HTTP_ready=(status={http_st3}, {http_sec3:.2f}s), "
                "IMAP_TLS=rejected (NotValidForName / SAN mismatch before LOGIN; 0 auth/login attempts)"
            )

            assert is_port_free("127.0.0.1", TEST_HTTP_PORT), f"Test port {TEST_HTTP_PORT} was not freed!"
            print("ALL ISOLATED TLS TESTS PASSED!")
        finally:
            stop_proc_tree(proc)
            compose_cmd(certs_dir, "down", "-v", check=False)


if __name__ == "__main__":
    main()
