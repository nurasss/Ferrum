"""Локальный закрытый предпросмотр почтовой панели Ferrum за nginx.

Стенд целиком (ничего публичного не трогается):

* ``cargo build --locked --target-dir target/preview`` — свежий бинарник,
  запускается из ``target/preview/debug/postern-w0.exe``;
* изолированные PostgreSQL ``127.0.0.1:15432`` и Dovecot ``127.0.0.1:11143``
  (``docker-compose.test.yml``, проект ``ferrum_preview_test``);
* изолированный Ferrum на ``127.0.0.1:13000`` (основной на :3000 не трогается);
* nginx в контейнере ``nginx:alpine``, публикуется на ``127.0.0.1:18443``;
  два HTTPS-хоста, тестовый CA, Basic Auth на почтовом хосте.

Проверки: лендинг без пароля, ``/login`` -> почтовый хост, 401 без учётных
данных на панели/API/SSE, пароль открывает панель, синтетическое письмо
появляется в той же вкладке браузера без перезагрузки, 404 на API лендинга.

Usage:
    python tests/check_preview_nginx.py
"""

import argparse
import base64
import email.utils
import hashlib
import http.client
import json
import os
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
COMPOSE_FILE = WORKDIR / "docker-compose.test.yml"
COMPOSE_PROJECT = "ferrum_preview_test"
TARGET_DIR = WORKDIR / "target" / "preview"
BIN_PATH = TARGET_DIR / "debug" / "postern-w0.exe"
USERS_FILE = WORKDIR / "docker" / "dovecot" / "users"
PREVIEW_DIR = WORKDIR / "tests" / "preview"
NGINX_CONF = PREVIEW_DIR / "nginx.conf"
RUNTIME = PREVIEW_DIR / "runtime"
LANDING_SRC = WORKDIR / "tests" / "proxy" / "landing.html"

NGINX_IMAGE = "nginx:alpine"
NGINX_CONTAINER = "ferrum-preview-nginx"
HTTPS_PORT = 18443
FERRUM_PORT = 13000
PG_PORT = 15432
IMAP_PORT = 11143

LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
LOGIN_LOCATION = f"https://{MAIL_HOST}/"
AUTH_USER = "owner"

CA_PEM = RUNTIME / "tls" / "ca.pem"
SERVER_PEM = RUNTIME / "tls" / "server.pem"

results: list[tuple[str, str, str, bool]] = []


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def headers_table(hdrs) -> dict:
    return {k.lower(): v for k, v in hdrs}


# --- окружение -------------------------------------------------------------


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


def wait_for_postgres(timeout: float = 90.0) -> bool:
    """Свежий том сначала отвечает из временного initdb, потом рестартует,
    поэтому ждём настоящий запрос, а не открытый порт."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose(
            "exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0",
            "-tAc", "SELECT 1;",
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip() == "1":
            return True
        time.sleep(0.5)
    return False


def wait_http(port: int, path: str, timeout: float = 90.0, proc=None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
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


# --- сертификаты и пароль --------------------------------------------------


def openssl(*args: str, input_bytes: bytes | None = None) -> bytes:
    res = subprocess.run(["openssl", *args], capture_output=True, input=input_bytes)
    if res.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)} failed: {res.stderr.decode('utf-8', 'replace')}")
    return res.stdout


def prepare_runtime() -> str:
    """Тестовый CA, сертификат с двумя SAN, файл паролей и учётные данные."""
    if RUNTIME.exists():
        # Файл лога может ещё держать Ferrum от прерванного прогона.
        for attempt in range(10):
            try:
                shutil.rmtree(RUNTIME)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.5)
    (RUNTIME / "tls").mkdir(parents=True)
    (RUNTIME / "auth").mkdir()
    (RUNTIME / "landing").mkdir()

    tls = RUNTIME / "tls"
    openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
        "-keyout", str(tls / "ca.key"), "-out", str(CA_PEM),
        "-subj", "/CN=Ferrum Preview Test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )
    openssl(
        "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(tls / "server.key"), "-out", str(tls / "server.csr"),
        "-subj", f"/CN={MAIL_HOST}",
    )
    (tls / "ext.cnf").write_text(
        "\n".join(
            [
                "basicConstraints=CA:FALSE",
                "keyUsage=critical,digitalSignature,keyEncipherment",
                "extendedKeyUsage=serverAuth",
                f"subjectAltName=DNS:{LANDING_HOST},DNS:{MAIL_HOST},IP:127.0.0.1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    openssl(
        "x509", "-req", "-in", str(tls / "server.csr"),
        "-CA", str(CA_PEM), "-CAkey", str(tls / "ca.key"), "-CAcreateserial",
        "-out", str(SERVER_PEM), "-days", "30", "-extfile", str(tls / "ext.cnf"),
    )
    (tls / "fullchain.pem").write_bytes(SERVER_PEM.read_bytes() + CA_PEM.read_bytes())

    password = secrets.token_urlsafe(9)
    apr1 = openssl("passwd", "-apr1", password).decode().strip()
    (RUNTIME / "auth" / "htpasswd").write_text(f"{AUTH_USER}:{apr1}\n", encoding="utf-8")
    (RUNTIME / "credentials.txt").write_text(
        f"host: https://{MAIL_HOST}:{HTTPS_PORT}/\nuser: {AUTH_USER}\npassword: {password}\n",
        encoding="utf-8",
    )

    shutil.copyfile(LANDING_SRC, RUNTIME / "landing" / "index.html")
    return password


def spki_hash() -> str:
    """SHA-256 SPKI листа: Chromium доверяет ровно этому ключу."""
    pub = openssl("x509", "-in", str(SERVER_PEM), "-pubkey", "-noout")
    der = openssl("pkey", "-pubin", "-outform", "der", input_bytes=pub)
    return base64.b64encode(hashlib.sha256(der).digest()).decode()


# --- nginx -----------------------------------------------------------------


def host_gateway_ipv4() -> str:
    """IPv4-адрес хоста, доступный из контейнера.

    ``--add-host name:host-gateway`` даёт и IPv4, и IPv6; nginx тогда тратит
    попытку на недоступный IPv6 и пишет в лог Network unreachable. Берём
    только IPv4.
    """
    res = subprocess.run(
        ["docker", "run", "--rm", NGINX_IMAGE, "getent", "ahostsv4", "host.docker.internal"],
        capture_output=True,
        text=True,
    )
    parts = res.stdout.split()
    if res.returncode != 0 or not parts:
        raise RuntimeError(f"не удалось определить IPv4 хоста:\n{res.stdout}\n{res.stderr}")
    return parts[0]


def nginx_run(*extra: str) -> list[str]:
    def mount(path: Path, target: str) -> str:
        return f"{path.resolve()}:{target}"

    return [
        "docker", "run", "--rm",
        # Ferrum на loopback хоста; псевдоним — только IPv4 в /etc/hosts
        # контейнера.
        "--add-host", f"ferrum-upstream:{host_gateway_ipv4()}",
        "-p", f"127.0.0.1:{HTTPS_PORT}:443",
        "-v", mount(NGINX_CONF, "/etc/nginx/nginx.conf:ro"),
        "-v", mount(RUNTIME / "tls", "/etc/nginx/tls:ro"),
        "-v", mount(RUNTIME / "auth", "/etc/nginx/auth:ro"),
        "-v", mount(RUNTIME / "landing", "/srv/landing:ro"),
        NGINX_IMAGE,
        *extra,
    ]


def nginx_config_test() -> None:
    res = subprocess.run(nginx_run("nginx", "-t"), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"nginx -t failed:\n{res.stdout}\n{res.stderr}")


def start_nginx() -> None:
    subprocess.run(["docker", "rm", "-f", NGINX_CONTAINER], capture_output=True)
    cmd = nginx_run()
    cmd[2:2] = ["-d", "--name", NGINX_CONTAINER]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"nginx container failed to start:\n{res.stdout}\n{res.stderr}")


def nginx_logs() -> str:
    res = subprocess.run(["docker", "logs", NGINX_CONTAINER], capture_output=True, text=True)
    return res.stdout + res.stderr


# --- TLS-клиент ------------------------------------------------------------


def tls_socket(host: str, *, cafile: Path | None = CA_PEM, server_hostname: str | None = None,
               timeout: float = 20.0) -> ssl.SSLSocket:
    ctx = ssl.create_default_context(cafile=str(cafile)) if cafile else ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=timeout)
    return ctx.wrap_socket(raw, server_hostname=server_hostname or host)


def http_request(host: str, path: str, *, auth: str | None = None, cafile: Path | None = CA_PEM,
                 timeout: float = 20.0, extra_headers: dict | None = None):
    sock = tls_socket(host, cafile=cafile, timeout=timeout)
    conn = http.client.HTTPConnection(host, HTTPS_PORT, timeout=timeout)
    conn.sock = sock
    headers = {"Host": host, "Connection": "close"}
    if auth:
        headers["Authorization"] = auth
    if extra_headers:
        headers.update(extra_headers)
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


# (host, path, нужен ли пароль, ожидаемый код, ожидаемый Location или None, подпись)
PROBE_CHECKS: list[tuple[str, str, bool, int, str | None, str]] = [
    (LANDING_HOST, "/", False, 200, None, "заглушка лендинга без пароля"),
    (LANDING_HOST, "/login", False, 302, f"https://{MAIL_HOST}/", "редирект на почтовый хост"),
    (LANDING_HOST, "/api/v1/messages", False, 404, None, "API на хосте лендинга"),
    (LANDING_HOST, "/api/v1/events", False, 404, None, "SSE на хосте лендинга"),
    (MAIL_HOST, "/", False, 401, None, "панель без учётных данных"),
    (MAIL_HOST, "/api/v1/messages", False, 401, None, "список без учётных данных"),
    (MAIL_HOST, "/api/v1/events", False, 401, None, "SSE без учётных данных"),
    (MAIL_HOST, "/", True, 200, None, "панель с учётными данными"),
    (MAIL_HOST, "/api/v1/messages", True, 200, None, "список с учётными данными"),
]


def probe(checks: list[tuple[str, str, bool, int, str | None, str]] | None = None) -> int:
    """Сверка запущенного стенда с ожиданиями; сборка и контейнеры не нужны.

    Код возврата: 0 — всё совпало, 1 — несовпадение HTTP-ответа,
    2 — не удалось соединиться (порт закрыт, TLS, таймаут).
    Пароль в stdout не выводится.
    """
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    checks = PROBE_CHECKS if checks is None else checks
    user, password = read_credentials()
    auth = basic_auth(user, password)
    print(
        f"[probe] стенд 127.0.0.1:{HTTPS_PORT}, пользователь: {user} "
        f"(пароль в {RUNTIME / 'credentials.txt'}, не выводится)",
        flush=True,
    )
    mismatches = 0
    errors = 0
    for host, path, needs_auth, want_status, want_location, label in checks:
        url = f"https://{host}:{HTTPS_PORT}{path}"
        try:
            status, hdrs, _ = http_request(host, path, auth=auth if needs_auth else None)
        except OSError as exc:  # TLS-ошибки тоже OSError
            errors += 1
            print(f"[probe] ERR  {url} ({label}) — ошибка соединения: {type(exc).__name__}: {exc}", flush=True)
            continue
        problems: list[str] = []
        if status != want_status:
            problems.append(f"код {status}, ожидался {want_status}")
        if want_location is not None:
            got = hdrs.get("location")
            if got != want_location:
                problems.append(f"Location {got!r}, ожидался {want_location!r}")
        if problems:
            mismatches += 1
            print(f"[probe] FAIL {url} ({label}): " + "; ".join(problems), flush=True)
        else:
            extra = f", Location: {want_location}" if want_location else ""
            print(f"[probe] OK   {status} {url} ({label}){extra}", flush=True)

    total = len(checks)
    print(
        f"[probe] совпало {total - mismatches - errors}/{total}; "
        f"несовпадений: {mismatches}, ошибок соединения: {errors}",
        flush=True,
    )
    if errors:
        return 2
    return 0 if mismatches == 0 else 1


def checks_tls(payload: bytes) -> None:
    # 1. Клиент с тестовым CA принимает сертификат и проверяет имя хоста.
    try:
        sock = tls_socket(MAIL_HOST)
        peer = sock.getpeercert()
        sock.close()
        san = [v for k, v in peer.get("subjectAltName", ()) if k == "DNS"]
        record(
            f"TLS {MAIL_HOST}:{HTTPS_PORT} с тестовым CA",
            "handshake OK, проверка имени хоста включена",
            f"protocol={peer.get('subject')}, SAN={san}",
            MAIL_HOST in san,
        )
    except Exception as exc:  # noqa: BLE001
        record(f"TLS {MAIL_HOST}:{HTTPS_PORT} с тестовым CA", "handshake OK",
               f"{type(exc).__name__}: {exc}", False)

    # 2. Чужое имя хоста отвергается — значит проверка имени реально работает.
    try:
        sock = tls_socket(MAIL_HOST, server_hostname="evil.example")
        sock.close()
        record("TLS: имя evil.example", "ошибка проверки имени", "handshake принят", False)
    except ssl.SSLCertVerificationError as exc:
        record("TLS: имя evil.example", "ошибка проверки имени",
               f"SSLCertVerificationError: {exc.verify_message}", True)

    # 3. Без нашего CA (системные корни) сертификат не принимается.
    try:
        sock = tls_socket(MAIL_HOST, cafile=None)
        sock.close()
        record("TLS: без тестового CA", "сертификат не принят", "handshake принят", False)
    except ssl.SSLCertVerificationError as exc:
        record("TLS: без тестового CA", "сертификат не принят",
               f"SSLCertVerificationError: {exc.verify_message}", True)


# --- браузер ---------------------------------------------------------------


def browser_check(user: str, password: str, subject: str) -> bool:
    """Панель в браузере: Basic Auth, SSE и письмо в той же вкладке."""
    from playwright.sync_api import sync_playwright

    edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    channel = "msedge" if edge.exists() else None
    args = [
        # Имена хостов -> loopback без правки hosts/DNS.
        f"--host-resolver-rules=MAP {MAIL_HOST} 127.0.0.1,MAP {LANDING_HOST} 127.0.0.1",
        # Доверяем ровно ключу тестового сертификата.
        f"--ignore-certificate-errors-spki-list={spki_hash()}",
    ]
    ok = True
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=channel, headless=True, args=args)

        # Публичная часть — отдельным контекстом без учётных данных.
        public_page = browser.new_context().new_page()
        public_page.goto(f"https://{LANDING_HOST}:{HTTPS_PORT}/", wait_until="load")
        public_ok = "landing-placeholder" in public_page.content()
        record(
            f"Браузер: https://{LANDING_HOST}:{HTTPS_PORT}/",
            "заглушка лендинга без пароля",
            f"marker={public_ok}, достижим без Basic Auth",
            public_ok,
        )
        ok &= public_ok

        # Закрытая часть: учётные данные привязаны к origin панели
        # (имя хоста и порт), без ручного заголовка Authorization.
        context = browser.new_context(
            http_credentials={
                "username": AUTH_USER,
                "password": password,
                "origin": f"https://{MAIL_HOST}:{HTTPS_PORT}",
            },
        )
        page = context.new_page()
        api_status: dict[str, int] = {}
        page.on(
            "response",
            lambda r: api_status.__setitem__(r.url.split(str(HTTPS_PORT))[-1], r.status)
            if "/api/" in r.url
            else None,
        )
        page.on("console", lambda m: print(f"[browser console] {m.type}: {m.text}", flush=True))
        page.goto(f"https://{MAIL_HOST}:{HTTPS_PORT}/", wait_until="load")
        try:
            page.wait_for_selector("#sse-status.connected", timeout=30000)
        except Exception as exc:  # noqa: BLE001
            print(f"[debug] SSE не подключился: {exc}", flush=True)
            print(f"[debug] статусы запросов: {api_status}", flush=True)
            print(f"[debug] sse-status: {page.inner_text('#sse-status')!r}", flush=True)
            raise
        page.evaluate("window.__previewMarker = 'same-tab'")
        before = page.locator("#messages-body tr[data-message-id]").count()
        record(
            f"Браузер: https://{MAIL_HOST}:{HTTPS_PORT}/ с тестовыми учётными данными",
            "панель открылась, SSE подключён",
            f"title={page.title()!r}, SSE=connected, строк до доставки={before}",
            "Ferrum — INBOX" in page.content(),
        )

        deliver_message(user, subject)

        try:
            page.wait_for_selector(
                f"#messages-body tr:has-text('{subject}')", timeout=45000
            )
            shown = True
        except Exception:  # noqa: BLE001
            shown = False
        after = page.locator("#messages-body tr[data-message-id]").count()
        marker = page.evaluate("window.__previewMarker")
        navigations = page.evaluate("performance.getEntriesByType('navigation').length")
        same_tab = shown and marker == "same-tab" and navigations == 1
        record(
            "Браузер: синтетическое письмо в открытой вкладке",
            "строка с письмом появилась без перезагрузки",
            f"shown={shown}, rows {before}->{after}, marker={marker}, navigations={navigations}",
            same_tab,
        )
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

    parser = argparse.ArgumentParser(description="Закрытый локальный предпросмотр Ferrum на nginx.")
    parser.add_argument(
        "--keep",
        action="store_true",
        help="оставить стенд запущенным после проверок (для просмотра владельцем)",
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="только опросить уже запущенный стенд (без сборки и контейнеров)",
    )
    args = parser.parse_args()
    keep = args.keep
    if args.probe:
        return probe()

    if shutil.which("openssl") is None:
        print(
            "openssl не найден в PATH: он нужен для тестового CA и apr1-пароля "
            "(на Windows — Git for Windows или отдельная сборка OpenSSL).",
            file=sys.stderr,
        )
        return 1

    user, imap_password = read_test_account()
    password = prepare_runtime()
    auth = basic_auth(AUTH_USER, password)
    print(
        f"[info] пользователь панели: {AUTH_USER}; пароль — {RUNTIME / 'credentials.txt'}",
        flush=True,
    )

    ferrum_proc = None
    compose_up = False
    nginx_started = False
    try:
        print("[1/7] cargo build --locked --target-dir target/preview", flush=True)
        subprocess.run(
            ["cargo", "build", "--locked", "--target-dir", "target/preview"],
            cwd=str(WORKDIR),
            check=True,
        )
        if not BIN_PATH.exists():
            print(f"бинарник не найден: {BIN_PATH}", file=sys.stderr)
            return 1

        print("[2/7] nginx -t для tests/preview/nginx.conf", flush=True)
        nginx_config_test()

        print("[3/7] изолированные PostgreSQL и Dovecot", flush=True)
        compose("down", "-v", check=False)
        compose("up", "-d")
        compose_up = True
        if not wait_for_postgres(120) or not wait_port("127.0.0.1", IMAP_PORT, 90):
            print("изолированный стенд не поднялся", file=sys.stderr)
            return 1

        print("[4/7] Ferrum из target/preview на 127.0.0.1:13000", flush=True)
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": f"postgres://postern:postern_dev_password@127.0.0.1:{PG_PORT}/postern_w0",
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(IMAP_PORT),
                "IMAP_TLS": "false",
                "IMAP_USER": user,
                "IMAP_PASS": imap_password,
                "HTTP_BIND": f"127.0.0.1:{FERRUM_PORT}",
                "RUST_LOG": "postern_w0=info,sqlx=warn",
                "NO_COLOR": "1",
            }
        )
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

        print(f"[5/7] nginx в контейнере на 127.0.0.1:{HTTPS_PORT}", flush=True)
        start_nginx()
        nginx_started = True
        if not wait_port("127.0.0.1", HTTPS_PORT, 30):
            print(f"nginx не слушает {HTTPS_PORT}:\n{nginx_logs()}", file=sys.stderr)
            return 1
        # Ждём именно готовый TLS-ответ, а не открытый порт.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                status, _, _ = http_request(LANDING_HOST, "/")
                if status == 200:
                    break
            except OSError:
                time.sleep(0.25)
        else:
            print(f"nginx не отвечает по TLS:\n{nginx_logs()}", file=sys.stderr)
            return 1

        print("[6/7] проверки маршрутов и Basic Auth", flush=True)

        status, _, body = http_request(LANDING_HOST, "/")
        marker = b'data-test-marker="landing-placeholder"' in body
        record(f"https://{LANDING_HOST}/ без пароля", "200, заглушка лендинга",
               f"{status}, marker={marker}", status == 200 and marker)

        status, hdrs, _ = http_request(LANDING_HOST, "/login")
        location = hdrs.get("location", "<none>")
        record(f"https://{LANDING_HOST}/login", f"302 Location: {LOGIN_LOCATION}",
               f"{status} Location: {location}", status == 302 and location == LOGIN_LOCATION)

        for path in ("/api/v1/messages", "/api/v1/events"):
            status, _, _ = http_request(LANDING_HOST, path)
            record(f"https://{LANDING_HOST}{path}", "404",
                   str(status), status == 404)

        for path, label in (
            ("/", "панель"),
            ("/api/v1/messages", "список писем"),
            ("/api/v1/events", "поток SSE"),
        ):
            status, hdrs, _ = http_request(MAIL_HOST, path)
            challenge = hdrs.get("www-authenticate", "<none>")
            record(f"https://{MAIL_HOST}{path} без учётных данных ({label})",
                   "401 + WWW-Authenticate: Basic",
                   f"{status}, WWW-Authenticate: {challenge}",
                   status == 401 and challenge.lower().startswith("basic"))

        status, _, body = http_request(MAIL_HOST, "/", auth=auth)
        text = body.decode("utf-8", "replace")
        record(f"https://{MAIL_HOST}/ с учётными данными", "200, HTML панели Ferrum",
               f"{status}, panel={'Ferrum — INBOX' in text}",
               status == 200 and "Ferrum — INBOX" in text)

        status, _, body = http_request(MAIL_HOST, "/api/v1/messages", auth=auth)
        try:
            messages = json.loads(body)
            shape = f"{status}, JSON list len={len(messages)}"
            list_ok = status == 200 and isinstance(messages, list)
        except json.JSONDecodeError:
            shape = f"{status}, not JSON: {body[:80]!r}"
            list_ok = False
        record(f"https://{MAIL_HOST}/api/v1/messages с учётными данными",
               "200, JSON-массив", shape, list_ok)

        # SSE через nginx: тот же TLS-клиент, поток читается построчно.
        subject = f"PREVIEW-SSE-{int(time.time())}"
        sock = tls_socket(MAIL_HOST, timeout=60)
        sse_conn = http.client.HTTPConnection(MAIL_HOST, HTTPS_PORT, timeout=60)
        sse_conn.sock = sock
        sse_conn.request("GET", "/api/v1/events", headers={
            "Host": MAIL_HOST, "Accept": "text/event-stream", "Authorization": auth,
        })
        sse_resp = sse_conn.getresponse()
        ctype = sse_resp.getheader("Content-Type", "<none>")
        record(f"https://{MAIL_HOST}/api/v1/events с учётными данными",
               "200, Content-Type: text/event-stream",
               f"{sse_resp.status}, Content-Type: {ctype}",
               sse_resp.status == 200 and "text/event-stream" in ctype)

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
            except Exception as exc:  # noqa: BLE001
                stream_lines.append(f"!stream-error {type(exc).__name__}: {exc}")

        threading.Thread(target=pump, daemon=True).start()
        time.sleep(1.0)
        deliver_message(user, subject)
        got_event = event_seen.wait(timeout=45)
        payload_ok = any(subject in line for line in stream_lines)
        record("SSE через nginx: синтетическое письмо", f"event: new_message с {subject}",
               f"event={got_event}, subject_in_payload={payload_ok}, lines={len(stream_lines)}",
               got_event and payload_ok)
        try:
            sse_conn.close()
        except Exception:  # noqa: BLE001
            pass

        checks_tls(b"")
        print("[7/7] панель в браузере", flush=True)
        if not browser_check(user, password, f"PREVIEW-BROWSER-{int(time.time())}"):
            record("Браузер: панель и SSE", "все шаги прошли", "см. строки выше", False)

        total = len(results)
        passed = sum(1 for *_, ok in results if ok)
        print(f"\n{passed}/{total} checks passed", flush=True)
        return 0 if passed == total else 1

    finally:
        if keep:
            print(
                "\nстенд оставлен запущенным:\n"
                f"  панель: https://{MAIL_HOST}:{HTTPS_PORT}/ (Basic Auth, см. {RUNTIME / 'credentials.txt'})\n"
                f"  лендинг: https://{LANDING_HOST}:{HTTPS_PORT}/ (без пароля)\n"
                f"  остановка: docker rm -f {NGINX_CONTAINER}; "
                f"docker compose -p {COMPOSE_PROJECT} -f {COMPOSE_FILE} down -v; "
                f"остановить процесс Ferrum на 127.0.0.1:{FERRUM_PORT}",
                flush=True,
            )
        else:
            if nginx_started:
                subprocess.run(["docker", "rm", "-f", NGINX_CONTAINER], capture_output=True)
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
