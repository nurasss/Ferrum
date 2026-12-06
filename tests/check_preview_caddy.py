"""Проверка фрагментов Caddyfile для Ferrum на Caddy v2.11.4 (как на my-vps).

Стенд целиком, локально, ничего публичного не трогается:

* ``cargo build --locked --target-dir target/preview`` — свежий бинарник Ferrum;
* изолированные PostgreSQL ``127.0.0.1:15432`` и Dovecot ``127.0.0.1:11143``
  (``docker-compose.test.yml``, проект ``ferrum_preview_test``);
* изолированный Ferrum на ``127.0.0.1:13000`` (основной на :3000 не трогается);
* отдельная Docker-сеть ``ferrum_preview_edge`` — аналог ``ferrum_edge`` на
  сервере, в ней живёт только Caddy; Ferrum доступен ей по имени ``ferrum-app``;
* Caddy ``caddy:2.11.4-alpine`` на ``127.0.0.1:8443`` с внутренним CA
  (``local_certs``), поэтому фрагменты проверяются без правок DNS.

Порядок проверок повторяет порядок подключения на сервере:

1. ``caddy validate`` для каждого фрагмента отдельно и для обоих вместе;
2. Caddy только с лендингом: 200, 302 на ``/login``, 404 на ``/api/*``,
   почтовый хост при этом ещё не обслуживается;
3. добавляется почтовый фрагмент: 401 без пароля на панели, API и SSE,
   200 с паролем, поток SSE и синтетическое письмо;
4. письмо приходит в открытую авторизованную вкладку браузера.

Usage:
    python tests/check_preview_caddy.py [--keep]
"""

import argparse
import base64
import email.utils
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent.parent
RUN_ID = f"{int(time.time())}-{os.getpid()}"
COMPOSE_FILE = WORKDIR / "docker-compose.test.yml"
COMPOSE_PROJECT = f"ferrum_preview_{RUN_ID}"
TARGET_DIR = WORKDIR / "target" / "preview"
BIN_PATH = TARGET_DIR / "debug" / "postern-w0.exe"
USERS_FILE = WORKDIR / "docker" / "dovecot" / "users"
LANDING_SRC = WORKDIR / "tests" / "proxy" / "landing.html"

DEPLOY_DIR = WORKDIR / "deploy" / "caddy"
LANDING_FRAGMENT = DEPLOY_DIR / "ferrum-landing.caddy"
MAIL_FRAGMENT = DEPLOY_DIR / "ferrum-mail.caddy"

RUNTIME = WORKDIR / "tests" / "preview" / "runtime-caddy"
CONF_DIR = RUNTIME / "conf"
CADDYFILE = CONF_DIR / "Caddyfile"
ROOT_CA = RUNTIME / "data" / "caddy" / "pki" / "authorities" / "local" / "root.crt"

CADDY_IMAGE = "caddy:2.11.4-alpine"
CADDY_CONTAINER = f"ferrum-preview-caddy-{RUN_ID}"
LANDING_CONTAINER = f"ferrum-preview-landing-{RUN_ID}"
NETWORK = f"ferrum_preview_edge_{RUN_ID}"
HTTPS_PORT = 8443
FERRUM_PORT = 13000
PG_PORT = 15432
IMAP_PORT = 11143

LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
LOGIN_LOCATION = f"https://{MAIL_HOST}/"
AUTH_USER = "owner"

results: list[tuple[str, str, str, bool]] = []
network_created = False


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def headers_table(hdrs) -> dict:
    return {k.lower(): v for k, v in hdrs}


# --- окружение -------------------------------------------------------------


def docker(*args: str, check: bool = True, timeout: int = 180, env: dict | None = None):
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    res = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, env=full_env
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def compose(*args: str, check: bool = True, input_text: str | None = None):
    return subprocess.run(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", str(COMPOSE_FILE), *args],
        cwd=str(WORKDIR),
        capture_output=True,
        text=True,
        input=input_text,
        check=check,
    )


def wait_port(host: str, port: int, timeout: float = 60.0, proc=None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.2)
    return False


def wait_for_postgres(timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose(
            "exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0",
            "-tAc", "SELECT 1;", check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "1":
            return True
        time.sleep(0.5)
    return False


def wait_http(port: int, path: str, timeout: float = 120.0, proc=None) -> bool:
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


def read_test_account() -> tuple[str, str]:
    line = USERS_FILE.read_text(encoding="utf-8").splitlines()[0].strip()
    user, _, password = line.partition(":")
    return user, password.replace("{PLAIN}", "")


def openssl(*args: str, input_bytes: bytes | None = None) -> bytes:
    res = subprocess.run(["openssl", *args], capture_output=True, input=input_bytes, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)} failed: {res.stderr.decode('utf-8', 'replace')}")
    return res.stdout


# --- Caddy -----------------------------------------------------------------


def host_gateway_ipv4() -> str:
    """IPv4 хоста, доступный из контейнера: только он, без AAAA."""
    res = subprocess.run(
        ["docker", "run", "--rm", CADDY_IMAGE, "getent", "ahostsv4", "host.docker.internal"],
        capture_output=True, text=True, timeout=120,
    )
    parts = res.stdout.split()
    if res.returncode != 0 or not parts:
        raise RuntimeError(f"не удалось определить IPv4 хоста:\n{res.stdout}\n{res.stderr}")
    return parts[0]


def hash_password(password: str) -> str:
    """bcrypt-хеш штатным Caddy; пароль передаётся через env, не в argv."""
    res = docker(
        "run", "--rm", "-e", f"PLAIN={password}", CADDY_IMAGE,
        "sh", "-c", 'caddy hash-password --plaintext "$PLAIN"',
    )
    hashed = res.stdout.strip()
    if not hashed.startswith("$2"):
        raise RuntimeError(f"caddy hash-password вернул неожиданное: {hashed!r} {res.stderr!r}")
    return hashed


def prepare_runtime() -> str:
    if RUNTIME.exists():
        for attempt in range(10):
            try:
                shutil.rmtree(RUNTIME)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.5)
    for path in (CONF_DIR, RUNTIME / "landing", RUNTIME / "data", RUNTIME / "config"):
        path.mkdir(parents=True)

    shutil.copyfile(LANDING_SRC, RUNTIME / "landing" / "index.html")

    password = secrets.token_urlsafe(9)
    (RUNTIME / "credentials.txt").write_text(
        f"host: https://{MAIL_HOST}:{HTTPS_PORT}/\nuser: {AUTH_USER}\npassword: {password}\n",
        encoding="utf-8",
    )
    return password


def write_caddyfile(with_mail: bool) -> None:
    lines = [
        "# Тестовый Caddyfile стенда: production-фрагменты без изменений.",
        "{",
        "\tlocal_certs",          # внутренний CA вместо ACME: DNS не нужен
        "\tskip_install_trust",   # системное хранилище не трогаем
        f"\thttps_port {HTTPS_PORT}",
        "\tadmin localhost:2019",
        "}",
        "",
        f"import /etc/caddy/fragments/{LANDING_FRAGMENT.name}",
    ]
    if with_mail:
        lines.append(f"import /etc/caddy/fragments/{MAIL_FRAGMENT.name}")
    CADDYFILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def caddy_env(hash_value: str) -> dict:
    return {
        "FERRUM_BASIC_AUTH_HASH": hash_value,
        # На сервере имя и порт по умолчанию; на стенде Ferrum на хосте.
        "FERRUM_UPSTREAM": f"ferrum-app:{FERRUM_PORT}",
    }


def validate_detail(res: subprocess.CompletedProcess) -> str:
    text = (res.stdout + res.stderr).strip()
    for line in text.splitlines():
        if line.startswith("Error"):
            return line[:200]
    return "ошибок нет"


def caddy_validate(hash_value: str) -> subprocess.CompletedProcess:
    return docker(
        "run", "--rm",
        "-e", f"FERRUM_BASIC_AUTH_HASH={hash_value}",
        "-e", f"FERRUM_UPSTREAM=ferrum-app:{FERRUM_PORT}",
        "-v", f"{CONF_DIR.resolve()}:/etc/caddy/conf:ro",
        "-v", f"{DEPLOY_DIR.resolve()}:/etc/caddy/fragments:ro",
        CADDY_IMAGE,
        "caddy", "validate", "--config", "/etc/caddy/conf/Caddyfile", "--adapter", "caddyfile",
        check=False,
    )


def caddy_cmd() -> list[str]:
    return [
        "docker", "run", "-d", "--name", CADDY_CONTAINER,
        "--label", f"ferrum.test.project={COMPOSE_PROJECT}",
        "--network", NETWORK,
        # Ferrum на loopback хоста; в сети сервера это имя сервиса compose.
        "--add-host", f"ferrum-app:{host_gateway_ipv4()}",
        "-p", f"127.0.0.1:{HTTPS_PORT}:{HTTPS_PORT}",
        "-e", "FERRUM_BASIC_AUTH_HASH",
        "-e", f"FERRUM_UPSTREAM=ferrum-app:{FERRUM_PORT}",
        "-e", f"FERRUM_LANDING_UPSTREAM={LANDING_CONTAINER}:3000",
        "-v", f"{CONF_DIR.resolve()}:/etc/caddy/conf:ro",
        "-v", f"{DEPLOY_DIR.resolve()}:/etc/caddy/fragments:ro",
        "-v", f"{(RUNTIME / 'landing').resolve()}:/srv/ferrum-landing:ro",
        "-v", f"{(RUNTIME / 'data').resolve()}:/data",
        "-v", f"{(RUNTIME / 'config').resolve()}:/config",
        CADDY_IMAGE,
        "caddy", "run", "--config", "/etc/caddy/conf/Caddyfile", "--adapter", "caddyfile",
    ]


def remove_owned_container(name: str) -> None:
    res = docker("inspect", name, "--format",
                 "{{index .Config.Labels \"ferrum.test.project\"}}", check=False)
    if res.returncode == 0:
        owner = res.stdout.strip()
        if owner != COMPOSE_PROJECT:
            raise RuntimeError(f"Контейнер {name} принадлежит {owner!r}, а не {COMPOSE_PROJECT!r}; не удаляю")
        docker("rm", "-f", name, check=False)


def remove_owned_network(name: str) -> None:
    res = docker("network", "inspect", name, "--format",
                 "{{index .Labels \"ferrum.test.project\"}}", check=False)
    if res.returncode == 0:
        owner = res.stdout.strip()
        if owner != COMPOSE_PROJECT:
            raise RuntimeError(f"Сеть {name} принадлежит {owner!r}, а не {COMPOSE_PROJECT!r}; не удаляю")
        docker("network", "rm", name, check=False)


def start_landing_stub() -> None:
    remove_owned_container(LANDING_CONTAINER)
    docker(
        "run", "-d", "--name", LANDING_CONTAINER,
        "--label", f"ferrum.test.project={COMPOSE_PROJECT}",
        "--network", NETWORK,
        "-v", f"{(RUNTIME / 'landing').resolve()}:/srv:ro",
        CADDY_IMAGE,
        "caddy", "file-server", "--listen", ":3000", "--root", "/srv",
    )


def start_caddy(hash_value: str) -> None:
    remove_owned_container(CADDY_CONTAINER)
    docker(*caddy_cmd()[1:], env={"FERRUM_BASIC_AUTH_HASH": hash_value})


def caddy_reload() -> None:
    res = docker(
        "exec", CADDY_CONTAINER, "caddy", "reload",
        "--config", "/etc/caddy/conf/Caddyfile", "--adapter", "caddyfile",
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"caddy reload failed:\n{res.stdout}\n{res.stderr}")


def caddy_logs() -> str:
    res = docker("logs", CADDY_CONTAINER, check=False)
    return res.stdout + res.stderr


def wait_tls_ready(host: str, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _, _ = http_request(host, "/")
            if status in (200, 302, 401):
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


# --- TLS-клиент ------------------------------------------------------------


def tls_socket(host: str, *, cafile: Path | str | None = ROOT_CA, server_hostname: str | None = None,
               timeout: float = 20.0) -> ssl.SSLSocket:
    # cafile=None и "none" — намеренно системные корни (отрицательная проверка).
    if cafile is None or str(cafile) == "none":
        ctx = ssl.create_default_context()
    else:
        ctx = ssl.create_default_context(cafile=str(cafile))
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=timeout)
    return ctx.wrap_socket(raw, server_hostname=server_hostname or host)


def ensure_session(user_email: str, token: str) -> None:
    sql = (
        "INSERT INTO users (email) VALUES ('preview-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'preview-owner@postern.local') WHERE email = '{user_email}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'preview-owner@postern.local'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )
    compose("exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0", "-v", "ON_ERROR_STOP=1", "-c", sql)


def http_request(host: str, path: str, *, auth: str | None = None, cookie: str | None = None,
                 cafile: Path | str | None = ROOT_CA, timeout: float = 20.0):
    sock = tls_socket(host, cafile=cafile, timeout=timeout)
    conn = http.client.HTTPConnection(host, HTTPS_PORT, timeout=timeout)
    conn.sock = sock
    headers = {"Host": host, "Connection": "close"}
    if auth:
        headers["Authorization"] = auth
    if cookie:
        headers["Cookie"] = f"ferrum_session={cookie}"
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, headers_table(resp.getheaders()), body
    finally:
        conn.close()


def basic_auth(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def read_credentials() -> tuple[str, str]:
    values = dict(
        line.split(": ", 1) for line in
        (RUNTIME / "credentials.txt").read_text(encoding="utf-8").strip().splitlines()
    )
    return values["user"], values["password"]


def fetch_chain_pems(host: str) -> list[str]:
    res = subprocess.run(
        ["openssl", "s_client", "-connect", f"127.0.0.1:{HTTPS_PORT}",
         "-servername", host, "-showcerts"],
        capture_output=True, input=b"", timeout=40,
    )
    blocks = re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
        res.stdout.decode("ascii", "replace"), re.S,
    )
    if not blocks:
        raise RuntimeError(f"не удалось получить сертификат {host}:\n{res.stdout.decode('utf-8', 'replace')[:800]}")
    return [block + "\n" for block in blocks]


def spki_hash(pem: str) -> str:
    pub = openssl("x509", "-pubkey", "-noout", input_bytes=pem.encode())
    der = openssl("pkey", "-pubin", "-outform", "der", input_bytes=pub)
    return base64.b64encode(hashlib.sha256(der).digest()).decode()


# --- проверки --------------------------------------------------------------


def checks_landing_only() -> None:
    status, _, body = http_request(LANDING_HOST, "/")
    marker = b'data-test-marker="landing-placeholder"' in body
    record(f"лендинг: https://{LANDING_HOST}:{HTTPS_PORT}/ без пароля",
           "200, заглушка лендинга", f"{status}, marker={marker}", status == 200 and marker)

    status, hdrs, _ = http_request(LANDING_HOST, "/login")
    location = hdrs.get("location", "<none>")
    record(f"лендинг: /login", f"302 Location: {LOGIN_LOCATION}",
           f"{status} Location: {location}", status == 302 and location == LOGIN_LOCATION)

    for path in ("/api", "/api/v1/messages", "/api/v1/events"):
        status, _, _ = http_request(LANDING_HOST, path)
        record(f"лендинг: {path}", "404", str(status), status == 404)

    # Почтовый фрагмент ещё не подключён — Caddy не обслуживает это имя.
    try:
        status, _, _ = http_request(MAIL_HOST, "/")
        record("до почтового фрагмента: mail.* не обслуживается",
               "TLS без сертификата для этого имени", f"получен HTTP {status}", False)
    except (ssl.SSLError, OSError) as exc:
        record("до почтового фрагмента: mail.* не обслуживается",
               "TLS без сертификата для этого имени",
               f"{type(exc).__name__}: {str(exc)[:120]}", True)


def checks_mail(auth: str, sess_tok: str) -> None:
    for path, label in (
        ("/", "панель"),
        ("/api/v1/messages", "список писем"),
        ("/api/v1/events", "поток SSE"),
    ):
        status, hdrs, _ = http_request(MAIL_HOST, path)
        challenge = hdrs.get("www-authenticate", "<none>")
        record(f"панель: {path} без Basic Auth ({label})",
               "401 + WWW-Authenticate: Basic (Caddy)",
               f"{status}, WWW-Authenticate: {challenge}",
               status == 401 and challenge.lower().startswith("basic"))

    for path, label in (
        ("/api/v1/messages", "список писем"),
        ("/api/v1/events", "поток SSE"),
    ):
        status, hdrs, body = http_request(MAIL_HOST, path, auth=auth)
        challenge = hdrs.get("www-authenticate", "<none>")
        record(f"панель: {path} с Basic Auth без cookie ({label})",
               "401 от Ferrum без Basic challenge и без данных",
               f"{status}, WWW-Authenticate={challenge}, len={len(body)}",
               status == 401 and challenge == "<none>" and len(body) == 0)

    status, _, body = http_request(MAIL_HOST, "/", auth=auth)
    text = body.decode("utf-8", "replace")
    record("панель: / с Basic Auth", "200, HTML панели Ferrum",
           f"{status}, panel={'Ferrum — INBOX' in text}",
           status == 200 and "Ferrum — INBOX" in text)

    status, _, body = http_request(MAIL_HOST, "/api/v1/messages", auth=auth, cookie=sess_tok)
    try:
        messages = json.loads(body)
        shape = f"{status}, JSON list len={len(messages)}"
        ok = status == 200 and isinstance(messages, list)
    except json.JSONDecodeError:
        shape = f"{status}, not JSON: {body[:80]!r}"
        ok = False
    record("панель: /api/v1/messages с Basic Auth + cookie", "200, JSON-массив", shape, ok)


def checks_tls() -> None:
    # Caddy выпускает отдельный сертификат на каждое имя — проверяем оба.
    for host in (MAIL_HOST, LANDING_HOST):
        try:
            sock = tls_socket(host)
            peer = sock.getpeercert()
            sock.close()
            san = [v for k, v in peer.get("subjectAltName", ()) if k == "DNS"]
            record(f"TLS с внутренним CA Caddy: {host}",
                   "handshake OK, проверка имени включена, имя в SAN",
                   f"SAN={san}", host in san)
        except Exception as exc:  # noqa: BLE001
            record(f"TLS с внутренним CA Caddy: {host}", "handshake OK",
                   f"{type(exc).__name__}: {exc}", False)

    try:
        sock = tls_socket(MAIL_HOST, server_hostname="evil.example")
        sock.close()
        record("TLS: имя evil.example", "ошибка проверки имени", "handshake принят", False)
    except ssl.SSLCertVerificationError as exc:
        record("TLS: имя evil.example", "ошибка проверки имени",
               f"SSLCertVerificationError: {exc.verify_message}", True)
    except ssl.SSLError as exc:
        # Своё имя для Caddy не настроено — сервер обрывает рукопожатие.
        record("TLS: имя evil.example", "ошибка проверки имени",
               f"SSL alert: {exc.reason or exc}", True)

    try:
        sock = tls_socket(MAIL_HOST, cafile="none")
        sock.close()
        record("TLS: без CA стенда", "сертификат не принят", "handshake принят", False)
    except ssl.SSLCertVerificationError as exc:
        record("TLS: без CA стенда", "сертификат не принят",
               f"SSLCertVerificationError: {exc.verify_message}", True)


def checks_sse(user: str, auth: str, sess_tok: str) -> None:
    subject = f"CADDY-SSE-{int(time.time())}"
    sock = tls_socket(MAIL_HOST, timeout=60)
    conn = http.client.HTTPConnection(MAIL_HOST, HTTPS_PORT, timeout=60)
    conn.sock = sock
    conn.request("GET", "/api/v1/events", headers={
        "Host": MAIL_HOST, "Accept": "text/event-stream",
        "Authorization": auth, "Cookie": f"ferrum_session={sess_tok}",
    })
    resp = conn.getresponse()
    ctype = resp.getheader("Content-Type", "<none>")
    record("панель: /api/v1/events с учётными данными",
           "200, Content-Type: text/event-stream",
           f"{resp.status}, Content-Type: {ctype}",
           resp.status == 200 and "text/event-stream" in ctype)

    lines: list[str] = []
    seen = threading.Event()

    def pump() -> None:
        try:
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\n")
                lines.append(line)
                if line.strip() == "event: new_message":
                    seen.set()
        except Exception as exc:  # noqa: BLE001
            lines.append(f"!stream-error {type(exc).__name__}: {exc}")

    threading.Thread(target=pump, daemon=True).start()
    time.sleep(1.0)
    deliver_message(user, subject)
    got = seen.wait(timeout=45)
    payload_ok = any(subject in line for line in lines)
    record("SSE через Caddy: синтетическое письмо", f"event: new_message с {subject}",
           f"event={got}, subject_in_payload={payload_ok}, lines={len(lines)}",
           got and payload_ok)
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def browser_check(user: str, password: str, subject: str, sess_tok: str) -> bool:
    from playwright.sync_api import sync_playwright

    edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    channel = "msedge" if edge.exists() else None
    host_rules = f"--host-resolver-rules=MAP {MAIL_HOST} 127.0.0.1,MAP {LANDING_HOST} 127.0.0.1"
    # Доверяем ровно ключам сертификатов стенда, а не всем ошибкам TLS.
    spki = ",".join(spki_hash(pem) for pem in fetch_chain_pems(MAIL_HOST))
    ok = True
    with sync_playwright() as p:
        def launch(strict: bool):
            args = [host_rules]
            if strict:
                args.append(f"--ignore-certificate-errors-spki-list={spki}")
            return p.chromium.launch(channel=channel, headless=True, args=args)

        browser = launch(True)
        strict = True
        try:
            public_page = browser.new_context().new_page()
            public_page.goto(f"https://{LANDING_HOST}:{HTTPS_PORT}/", wait_until="load")
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] SPKI-доверие браузера не сработало ({str(exc)[:100]}); "
                  "TLS всё равно проверен строгим Python-клиентом, для вкладки берём "
                  "ignore_https_errors", flush=True)
            browser.close()
            strict = False
            browser = launch(False)
            public_page = browser.new_context(ignore_https_errors=True).new_page()
            public_page.goto(f"https://{LANDING_HOST}:{HTTPS_PORT}/", wait_until="load")
        public_ok = "landing-placeholder" in public_page.content()
        record(f"браузер: https://{LANDING_HOST}:{HTTPS_PORT}/", "заглушка без пароля",
               f"marker={public_ok}", public_ok)
        ok &= public_ok

        context = browser.new_context(
            http_credentials={
                "username": AUTH_USER,
                "password": password,
                "origin": f"https://{MAIL_HOST}:{HTTPS_PORT}",
            },
            **({} if strict else {"ignore_https_errors": True}),
        )
        context.add_cookies([{
            "name": "ferrum_session",
            "value": sess_tok,
            "url": f"https://{MAIL_HOST}:{HTTPS_PORT}/",
        }])
        page = context.new_page()
        page.on("console", lambda m: print(f"[browser console] {m.type}: {m.text}", flush=True))
        page.goto(f"https://{MAIL_HOST}:{HTTPS_PORT}/", wait_until="load")
        try:
            page.wait_for_selector("#sse-status.connected", timeout=30000)
            sse_ok = True
        except Exception as exc:  # noqa: BLE001
            print(f"[debug] SSE не подключился: {exc}", flush=True)
            sse_ok = False
        page.evaluate("window.__previewMarker = 'same-tab'")
        before = page.locator("#messages-body tr[data-message-id]").count()
        record(f"браузер: https://{MAIL_HOST}:{HTTPS_PORT}/ с учётными данными",
               "панель открылась, SSE подключён",
               f"title={page.title()!r}, SSE={sse_ok}, строк={before}",
               sse_ok and "Ferrum — INBOX" in page.content())
        ok &= sse_ok

        deliver_message(user, subject)
        try:
            page.wait_for_selector(f"#messages-body tr:has-text('{subject}')", timeout=45000)
            shown = True
        except Exception:  # noqa: BLE001
            shown = False
        after = page.locator("#messages-body tr[data-message-id]").count()
        marker = page.evaluate("window.__previewMarker")
        navigations = page.evaluate("performance.getEntriesByType('navigation').length")
        same_tab = shown and marker == "same-tab" and navigations == 1
        record("браузер: синтетическое письмо в открытой вкладке",
               "строка появилась без перезагрузки",
               f"shown={shown}, rows {before}->{after}, marker={marker}, navigations={navigations}",
               same_tab)
        ok &= same_tab

        shot = RUNTIME / "panel-after-sse.png"
        page.screenshot(path=str(shot), full_page=True)
        print(f"[info] снимок панели: {shot}", flush=True)

        public_page.context.close()
        browser.close()
    return ok


def deliver_message(user: str, subject: str) -> None:
    raw_message = (
        f"From: Preview Check <check@ferrum.test>\n"
        f"To: {user}\n"
        f"Subject: {subject}\n"
        f"Message-ID: <{subject.lower()}@ferrum.test>\n"
        f"Date: {email.utils.formatdate(localtime=True)}\n"
        "\n"
        "Synthetic message for the closed preview check. Test data only.\n"
    )
    compose("exec", "-T", "dovecot", "doveadm", "save", "-u", user, "-m", "INBOX",
            input_text=raw_message)


# --- основной сценарий -----------------------------------------------------


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Проверка фрагментов Caddyfile для Ferrum.")
    parser.add_argument("--keep", action="store_true",
                        help="оставить стенд запущенным после проверок")
    args = parser.parse_args()
    keep = args.keep

    if shutil.which("openssl") is None:
        print("openssl не найден в PATH: он нужен для проверки TLS и SPKI-хеша.",
              file=sys.stderr)
        return 1

    user, imap_password = read_test_account()
    password = prepare_runtime()
    hashed = hash_password(password)
    auth = basic_auth(AUTH_USER, password)
    print(f"[info] пользователь панели: {AUTH_USER}; пароль — {RUNTIME / 'credentials.txt'}",
          flush=True)

    global network_created
    ferrum_proc = None
    compose_up = False
    caddy_started = False
    landing_started = False
    try:
        print("[1/7] caddy validate: фрагменты по отдельности и вместе", flush=True)
        write_caddyfile(with_mail=False)
        res = caddy_validate(hashed)
        record("caddy validate: только лендинг", "exit 0",
               f"exit {res.returncode}: {validate_detail(res)}", res.returncode == 0)
        if res.returncode != 0:
            print(res.stdout + res.stderr, file=sys.stderr)
            return 1

        write_caddyfile(with_mail=True)
        res = caddy_validate(hashed)
        record("caddy validate: лендинг + панель", "exit 0",
               f"exit {res.returncode}: {validate_detail(res)}", res.returncode == 0)
        if res.returncode != 0:
            print(res.stdout + res.stderr, file=sys.stderr)
            return 1

        res = caddy_validate("")
        record("caddy validate без FERRUM_BASIC_AUTH_HASH",
               "конфиг отклонён (пустой пароль не проходит)",
               f"exit {res.returncode}: {validate_detail(res)}",
               res.returncode != 0)

        print(f"[2/7] сеть {NETWORK} и Caddy только с лендингом", flush=True)
        if docker("network", "inspect", NETWORK, check=False).returncode == 0:
            raise RuntimeError(f"Сеть {NETWORK} уже существует до старта прогона; прерываю")
        docker("network", "create", "--label", f"ferrum.test.project={COMPOSE_PROJECT}", NETWORK)
        network_created = True
        start_landing_stub()
        landing_started = True
        write_caddyfile(with_mail=False)
        start_caddy(hashed)
        caddy_started = True
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not ROOT_CA.exists():
            time.sleep(0.25)
        if not ROOT_CA.exists():
            print(f"внутренний CA Caddy не найден: {ROOT_CA}\n{caddy_logs()}", file=sys.stderr)
            return 1
        if not wait_tls_ready(LANDING_HOST, 60):
            print(f"Caddy не отвечает по TLS:\n{caddy_logs()}", file=sys.stderr)
            return 1
        checks_landing_only()

        print("[3/7] изолированные PostgreSQL и Dovecot", flush=True)
        compose("down", "-v", check=False)
        compose("up", "-d")
        compose_up = True
        if not wait_for_postgres(120) or not wait_port("127.0.0.1", IMAP_PORT, 90):
            print("изолированный стенд не поднялся", file=sys.stderr)
            return 1

        print(f"[4/7] Ferrum из target/preview на 127.0.0.1:{FERRUM_PORT}", flush=True)
        subprocess.run(["cargo", "build", "--locked", "--target-dir", "target/preview"],
                       cwd=str(WORKDIR), check=True)
        env = os.environ.copy()
        env.update({
            "DATABASE_URL": f"postgres://postern:postern_dev_password@127.0.0.1:{PG_PORT}/postern_w0",
            "IMAP_HOST": "127.0.0.1",
            "IMAP_PORT": str(IMAP_PORT),
            "IMAP_TLS": "false",
            "IMAP_USER": user,
            "IMAP_PASS": imap_password,
            "HTTP_BIND": f"127.0.0.1:{FERRUM_PORT}",
            "RUST_LOG": "postern_w0=info,sqlx=warn",
            "NO_COLOR": "1",
        })
        ferrum_log = open(RUNTIME / "ferrum.log", "w", encoding="utf-8")
        ferrum_proc = subprocess.Popen(
            [str(BIN_PATH)], cwd=str(WORKDIR), env=env,
            stdout=ferrum_log, stderr=subprocess.STDOUT,
        )
        if not wait_http(FERRUM_PORT, "/api/v1/messages", 120, ferrum_proc):
            ferrum_log.flush()
            tail = (RUNTIME / "ferrum.log").read_text(encoding="utf-8", errors="replace")[-3000:]
            print(f"Ferrum не поднялся:\n{tail}", file=sys.stderr)
            return 1

        print("[5/7] подключаю почтовый фрагмент и перезагружаю Caddy", flush=True)
        write_caddyfile(with_mail=True)
        caddy_reload()
        if not wait_tls_ready(MAIL_HOST, 60):
            print(f"Caddy не начал обслуживать {MAIL_HOST}:\n{caddy_logs()}", file=sys.stderr)
            return 1

        print("[6/7] проверки маршрутов, Basic Auth и TLS", flush=True)
        sess_tok = f"tok-preview-{int(time.time())}"
        ensure_session(user, sess_tok)
        checks_mail(auth, sess_tok)
        checks_tls()
        checks_sse(user, auth, sess_tok)

        print("[7/7] панель в браузере", flush=True)
        if not browser_check(user, password, f"CADDY-BROWSER-{int(time.time())}", sess_tok):
            record("браузер: панель и SSE", "все шаги прошли", "см. строки выше", False)

        total = len(results)
        passed = sum(1 for *_, ok in results if ok)
        print(f"\n{passed}/{total} checks passed", flush=True)
        return 0 if passed == total else 1

    finally:
        if keep:
            print(
                "\nстенд оставлен запущенным:\n"
                f"  лендинг: https://{LANDING_HOST}:{HTTPS_PORT}/ (без пароля)\n"
                f"  панель:  https://{MAIL_HOST}:{HTTPS_PORT}/ (Basic Auth, см. {RUNTIME / 'credentials.txt'})\n"
                f"  остановка: docker rm -f {CADDY_CONTAINER}; "
                f"docker compose -p {COMPOSE_PROJECT} -f {COMPOSE_FILE} down -v; "
                f"остановить процесс Ferrum на 127.0.0.1:{FERRUM_PORT}; "
                f"docker network rm {NETWORK}",
                flush=True,
            )
        else:
            if caddy_started:
                remove_owned_container(CADDY_CONTAINER)
            if landing_started:
                remove_owned_container(LANDING_CONTAINER)
            if ferrum_proc is not None and ferrum_proc.poll() is None:
                ferrum_proc.terminate()
                try:
                    ferrum_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    ferrum_proc.kill()
            if compose_up:
                compose("down", "-v", check=False)
            if network_created:
                remove_owned_network(NETWORK)


if __name__ == "__main__":
    sys.exit(main())
