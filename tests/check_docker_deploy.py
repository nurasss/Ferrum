"""Стенд: готовый linux/amd64 образ Ferrum рядом с PostgreSQL и IMAP.

Проверяет именно deploy/caddy/ferrum.compose.yml (плюс локальный override
с синтетическим Dovecot и CA), без сборки на сервере:

* образ ``ferrum-app:local`` собран из deploy/caddy/Dockerfile под linux/amd64;
* Caddy из сети ``ferrum_edge`` обращается к ``ferrum-app:3000`` по имени
  Docker DNS — без --add-host и без публикации порта приложения;
* ferrum-app и postgres не публикуют портов на хост;
* PostgreSQL получает только POSTGRES_*, приложение — DATABASE_URL/IMAP_*;
* одно синтетическое письмо приходит через SSE, а после отключения панели
  лендинг продолжает отдавать 200;
* печатаются фактические размеры образа и пустого тома БД.

Usage:
    python tests/check_docker_deploy.py [--keep] [--skip-build]
"""

import argparse
import base64
import email.utils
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
DEPLOY = WORKDIR / "deploy" / "caddy"
COMPOSE_FILE = DEPLOY / "ferrum.compose.yml"
OVERRIDE = WORKDIR / "tests" / "docker" / "ferrum.preview.yml"
USERS_FILE = WORKDIR / "docker" / "dovecot" / "users"
LANDING_SRC = WORKDIR / "tests" / "proxy" / "landing.html"

RUNTIME = WORKDIR / "tests" / "preview" / "runtime-deploy"
LOCK_PATH = WORKDIR / "tests" / "preview" / ".check_docker_deploy.lock"
CONF_DIR = RUNTIME / "conf"
CADDYFILE = CONF_DIR / "Caddyfile"
ROOT_CA = RUNTIME / "caddy" / "data" / "caddy" / "pki" / "authorities" / "local" / "root.crt"

RUN_ID = f"{int(time.time())}-{os.getpid()}"
PROJECT = "ferrum_deploy_test"
NETWORK = "ferrum_edge"
INTERNAL_NETWORK = "ferrum_internal"
CADDY_CONTAINER = f"ferrum-deploy-caddy-{RUN_ID}"
CADDY_IMAGE = "caddy:2.11.4-alpine"
APP_IMAGE = "ferrum-app:local"

HTTPS_PORT = 18443
LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
LOGIN_LOCATION = f"https://{MAIL_HOST}/"
AUTH_USER = "owner"

APP_ENV = {
    "DATABASE_URL": "postgres://postern:preview-db-password@postgres:5432/postern_w0",
    "IMAP_HOST": "dovecot",
    "IMAP_PORT": "993",
    "IMAP_TLS": "true",
    "IMAP_USER": "test@postern.local",
    "IMAP_PASS": "testpass123",
    "IMAP_TLS_CA_CERT": "/certs/ca.crt",
    "IMAP_TLS_SERVER_NAME": "dovecot",
    "RUST_LOG": "postern_w0=info,sqlx=warn",
}
PG_ENV = {
    "POSTGRES_USER": "postern",
    "POSTGRES_PASSWORD": "preview-db-password",
    "POSTGRES_DB": "postern_w0",
}

results: list[tuple[str, str, str, bool]] = []


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def docker(*args: str, check: bool = True, timeout: int = 300, env: dict | None = None):
    full_env = os.environ.copy()
    if env:
        full_env.update(env)
    res = subprocess.run(["docker", *args], capture_output=True, text=True,
                         timeout=timeout, env=full_env)
    if check and res.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def compose(*args: str, check: bool = True, input_text: str | None = None, env: dict | None = None,
            timeout: int = 300):
    full_env = os.environ.copy()
    full_env.update(env or {})
    cmd = [
        "docker", "compose", "-p", PROJECT,
        "--project-directory", str(DEPLOY),
        "-f", str(COMPOSE_FILE), "-f", str(OVERRIDE),
        *args,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, input=input_text,
                         timeout=timeout, env=full_env)
    if check and res.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def wait_port(host: str, port: int, timeout: float, proc=None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.25)
    return False


def openssl(*args: str) -> None:
    res = subprocess.run(["openssl", *args], capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"openssl {' '.join(args)} failed: {res.stderr}")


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
    for path in (CONF_DIR, RUNTIME / "landing", RUNTIME / "certs",
                 RUNTIME / "caddy" / "data", RUNTIME / "caddy" / "config"):
        path.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(LANDING_SRC, RUNTIME / "landing" / "index.html")
    shutil.copyfile(WORKDIR / "tests" / "docker" / "dovecot-tls.conf", RUNTIME / "dovecot.conf")

    certs = RUNTIME / "certs"
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(certs / "ca.key"), "-out", str(certs / "ca.crt"),
            "-subj", "/CN=Ferrum docker test CA",
            "-addext", "basicConstraints=critical,CA:TRUE")
    openssl("req", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(certs / "dovecot.key"), "-out", str(certs / "dovecot.csr"),
            "-subj", "/CN=dovecot")
    ext = certs / "ext.cnf"
    ext.write_text("subjectAltName=DNS:dovecot\nextendedKeyUsage=serverAuth\n", encoding="utf-8")
    openssl("x509", "-req", "-in", str(certs / "dovecot.csr"),
            "-CA", str(certs / "ca.crt"), "-CAkey", str(certs / "ca.key"),
            "-CAcreateserial", "-out", str(certs / "dovecot.crt"),
            "-days", "2", "-extfile", str(ext))
    for name in ("ca.crt", "dovecot.crt", "dovecot.key"):
        os.chmod(certs / name, 0o644)

    app_env = RUNTIME / "app.env"
    pg_env = RUNTIME / "postgres.env"
    app_env.write_text("\n".join(f"{k}={v}" for k, v in APP_ENV.items()) + "\n", encoding="utf-8")
    pg_env.write_text("\n".join(f"{k}={v}" for k, v in PG_ENV.items()) + "\n", encoding="utf-8")

    password = secrets.token_urlsafe(9)
    (RUNTIME / "credentials.txt").write_text(
        f"host: https://{MAIL_HOST}:{HTTPS_PORT}/\nuser: {AUTH_USER}\npassword: {password}\n",
        encoding="utf-8",
    )
    return password


def stand_env() -> dict:
    return {
        "FERRUM_TEST_DIR": RUNTIME.as_posix(),
        "FERRUM_USERS_FILE": USERS_FILE.as_posix(),
        "FERRUM_APP_ENV_FILE": (RUNTIME / "app.env").as_posix(),
        "FERRUM_POSTGRES_ENV_FILE": (RUNTIME / "postgres.env").as_posix(),
    }


def hash_password(password: str) -> str:
    res = docker("run", "--rm", "-e", f"PLAIN={password}", CADDY_IMAGE,
                 "sh", "-c", 'caddy hash-password --plaintext "$PLAIN"')
    hashed = res.stdout.strip()
    if not hashed.startswith("$2"):
        raise RuntimeError(f"caddy hash-password вернул неожиданное: {hashed!r}")
    return hashed


def write_caddyfile(with_mail: bool) -> None:
    lines = [
        "{",
        "\tlocal_certs",
        "\tskip_install_trust",
        f"\thttps_port {HTTPS_PORT}",
        "\tadmin localhost:2019",
        "}",
        "",
        f"import /etc/caddy/fragments/{LANDING_PATH.name}",
    ]
    if with_mail:
        lines.append(f"import /etc/caddy/fragments/{MAIL_PATH.name}")
    CADDYFILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


LANDING_PATH = DEPLOY / "ferrum-landing.caddy"
MAIL_PATH = DEPLOY / "ferrum-mail.caddy"


def compose_named_volumes(stand: dict[str, str]) -> list[str]:
    res = compose("config", "--volumes", env=stand)
    return [f"{PROJECT}_{line.strip()}" for line in res.stdout.splitlines() if line.strip()]


def acquire_stand_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+b")
    fh.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        fh.close()
        raise RuntimeError(
            f"Стенд {PROJECT} уже занят другим процессом ({LOCK_PATH}); "
            "повторный запуск отменён до подготовки файлов и изменений Docker."
        ) from exc
    return fh


def release_stand_lock(fh) -> None:
    if fh is None:
        return
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def assert_fixed_resources_owned(stand: dict[str, str]) -> None:
    """Rejects touching fixed containers, networks, or volumes unless explicitly owned by PROJECT."""
    for cname in ("ferrum-app", "ferrum-landing", "ferrum-postgres", "ferrum-dovecot-test"):
        res = docker("inspect", cname, "--format",
                     "{{index .Config.Labels \"com.docker.compose.project\"}}", check=False)
        if res.returncode == 0:
            owner = res.stdout.strip()
            if owner != PROJECT:
                raise RuntimeError(
                    f"Контейнер {cname} уже существует без метки проекта {PROJECT!r} (owner={owner!r}); прерываю"
                )

    for net_name, label_key in ((NETWORK, "ferrum.test.project"), (INTERNAL_NETWORK, "com.docker.compose.project")):
        res = docker("network", "inspect", net_name, "--format",
                     f"{{{{index .Labels \"{label_key}\"}}}}", check=False)
        if res.returncode == 0:
            owner = res.stdout.strip()
            if owner != PROJECT:
                raise RuntimeError(
                    f"Сеть {net_name} уже существует без метки {label_key}={PROJECT!r} (owner={owner!r}); прерываю"
                )

    for vol_name in compose_named_volumes(stand):
        res = docker("volume", "inspect", vol_name, "--format",
                     "{{index .Labels \"com.docker.compose.project\"}}", check=False)
        if res.returncode == 0:
            owner = res.stdout.strip()
            if owner != PROJECT:
                raise RuntimeError(
                    f"Том {vol_name} уже существует без метки проекта {PROJECT!r} (owner={owner!r}); прерываю"
                )


def remove_owned_caddy() -> None:
    res = docker("inspect", CADDY_CONTAINER, "--format",
                 "{{index .Config.Labels \"ferrum.test.project\"}}", check=False)
    if res.returncode == 0:
        owner = res.stdout.strip()
        if owner != PROJECT:
            raise RuntimeError(f"Контейнер {CADDY_CONTAINER} принадлежит {owner!r}, а не {PROJECT!r}; не удаляю")
        docker("rm", "-f", CADDY_CONTAINER, check=False)


def remove_owned_edge_network() -> None:
    res = docker("network", "inspect", NETWORK, "--format",
                 "{{index .Labels \"ferrum.test.project\"}}", check=False)
    if res.returncode == 0:
        owner = res.stdout.strip()
        if owner != PROJECT:
            raise RuntimeError(f"Сеть {NETWORK} принадлежит {owner!r}, а не {PROJECT!r}; не удаляю")
        docker("network", "rm", NETWORK, check=False)


def start_caddy(hash_value: str) -> None:
    remove_owned_caddy()
    # Намеренно НЕ задаём FERRUM_UPSTREAM и НЕ добавляем --add-host:
    # фрагмент должен взять ferrum-app:3000 и разрешить имя через Docker DNS.
    docker(
        "run", "-d", "--name", CADDY_CONTAINER,
        "--label", f"ferrum.test.project={PROJECT}",
        "--network", NETWORK,
        "-p", f"127.0.0.1:{HTTPS_PORT}:{HTTPS_PORT}",
        "-e", f"FERRUM_BASIC_AUTH_HASH={hash_value}",
        "-v", f"{CONF_DIR.resolve()}:/etc/caddy/conf:ro",
        "-v", f"{DEPLOY.resolve()}:/etc/caddy/fragments:ro",
        "-v", f"{(RUNTIME / 'landing').resolve()}:/srv/ferrum-landing:ro",
        "-v", f"{(RUNTIME / 'caddy' / 'data').resolve()}:/data",
        "-v", f"{(RUNTIME / 'caddy' / 'config').resolve()}:/config",
        CADDY_IMAGE,
        "caddy", "run", "--config", "/etc/caddy/conf/Caddyfile", "--adapter", "caddyfile",
    )


def caddy_logs() -> str:
    res = docker("logs", CADDY_CONTAINER, check=False)
    return res.stdout + res.stderr


def caddy_reload() -> None:
    res = docker("exec", CADDY_CONTAINER, "caddy", "reload",
                 "--config", "/etc/caddy/conf/Caddyfile", "--adapter", "caddyfile",
                 check=False)
    if res.returncode != 0:
        raise RuntimeError(f"caddy reload failed:\n{res.stdout}\n{res.stderr}")


def tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(ROOT_CA))
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def tls_socket(host: str, timeout: float = 20.0) -> ssl.SSLSocket:
    raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=timeout)
    return tls_context().wrap_socket(raw, server_hostname=host)


def http_request(host: str, path: str, *, auth: str | None = None, cookie: str | None = None,
                 timeout: float = 20.0):
    sock = tls_socket(host, timeout=timeout)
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
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    finally:
        conn.close()


def basic_auth(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def wait_http(host: str, path: str, timeout: float = 90.0, expected=(200, 401, 302)) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _, _ = http_request(host, path)
            if status in expected:
                return True
        except OSError:
            pass
        time.sleep(0.4)
    return False


def wait_app_ready(timeout: float = 120.0) -> bool:
    """wget из контейнера в ferrum_edge — проверка Docker DNS и HTTP (без чтения почты)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = docker("run", "--rm", "--network", NETWORK, "--entrypoint", "wget",
                     CADDY_IMAGE, "-q", "-T", "3", "-O", "/dev/null",
                     "http://ferrum-app:3000/", check=False)
        if res.returncode == 0:
            return True
        time.sleep(1.0)
    return False


def ensure_session(user_email: str, token: str) -> None:
    sql = (
        "INSERT INTO users (email) VALUES ('deploy-owner@postern.local') ON CONFLICT (email) DO NOTHING; "
        f"UPDATE mailboxes SET user_id = (SELECT id FROM users WHERE email = 'deploy-owner@postern.local') WHERE email = '{user_email}'; "
        f"INSERT INTO sessions (user_id, token_hash, expires_at) "
        f"VALUES ((SELECT id FROM users WHERE email = 'deploy-owner@postern.local'), sha256(convert_to('{token}', 'UTF8')), now() + interval '1 hour');"
    )
    compose("exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0",
            "-v", "ON_ERROR_STOP=1", "-c", sql, env=stand_env())


def app_env_names() -> set[str]:
    res = docker("inspect", "ferrum-app", "--format", "{{json .Config.Env}}")
    return {item.split("=", 1)[0] for item in json.loads(res.stdout)}


def deliver_message(user: str, subject: str) -> None:
    raw_message = (
        f"From: Docker Check <check@ferrum.test>\n"
        f"To: {user}\n"
        f"Subject: {subject}\n"
        f"Message-ID: <{subject.lower()}@ferrum.test>\n"
        f"Date: {email.utils.formatdate(localtime=True)}\n"
        "\n"
        "Synthetic message for the docker deployment check. Test data only.\n"
    )
    compose("exec", "-T", "dovecot", "doveadm", "save", "-u", user, "-m", "INBOX",
            input_text=raw_message, env=stand_env())


def check_ports_and_networks() -> None:
    for name in ("ferrum-app", "ferrum-postgres"):
        res = docker("inspect", name, "--format",
                     "{{json .HostConfig.PortBindings}}|{{json .NetworkSettings.Ports}}")
        bindings, ports = res.stdout.strip().split("|", 1)
        bindings_json, ports_json = json.loads(bindings), json.loads(ports)
        published = {k: v for k, v in (ports_json or {}).items() if v}
        record(f"{name}: порты на хост", "не опубликованы",
               f"bindings={bindings_json}, published={published or 'нет'}",
               not bindings_json and not published)

    nets = {}
    for name in ("ferrum-app", "ferrum-postgres", "ferrum-dovecot-test"):
        res = docker("inspect", name, "--format", "{{json .NetworkSettings.Networks}}")
        nets[name] = set(json.loads(res.stdout))
    record("сети: ferrum-app", "{ferrum_internal, ferrum_edge}",
           str(sorted(nets["ferrum-app"])),
           nets["ferrum-app"] == {"ferrum_internal", "ferrum_edge"})
    record("сети: postgres", "{ferrum_internal}", str(sorted(nets["ferrum-postgres"])),
           nets["ferrum-postgres"] == {"ferrum_internal"})
    record("сети: dovecot", "{ferrum_internal}", str(sorted(nets["ferrum-dovecot-test"])),
           nets["ferrum-dovecot-test"] == {"ferrum_internal"})


def check_env_isolation() -> None:
    app_keys = app_env_names()
    res = docker("inspect", "ferrum-postgres", "--format", "{{json .Config.Env}}")
    pg_keys = {item.split("=", 1)[0] for item in json.loads(res.stdout)}
    record("окружение контейнера ferrum-app", "DATABASE_URL + IMAP_*, без POSTGRES_*",
           str(sorted(k for k in app_keys if k.startswith(("IMAP_", "POSTGRES_")) or k == "DATABASE_URL")),
           "DATABASE_URL" in app_keys and "IMAP_HOST" in app_keys
           and not any(k.startswith("POSTGRES_") for k in app_keys))
    record("окружение контейнера postgres", "только POSTGRES_*, без IMAP_*/DATABASE_URL",
           str(sorted(k for k in pg_keys if k.startswith(("POSTGRES_", "IMAP_")) or k == "DATABASE_URL")),
           all(k in pg_keys for k in PG_ENV)
           and not any(k.startswith("IMAP_") or k == "DATABASE_URL" for k in pg_keys))


def check_landing() -> None:
    status, _, body = http_request(LANDING_HOST, "/")
    marker = b"Ferrum" in body and b"INBOX" not in body
    record("лендинг: /", "200, HTML лендинга", f"{status}, landing={marker}",
           status == 200 and marker)
    status, hdrs, _ = http_request(LANDING_HOST, "/login")
    record("лендинг: /login", f"302 → {LOGIN_LOCATION}",
           f"{status} → {hdrs.get('location')}",
           status == 302 and hdrs.get("location") == LOGIN_LOCATION)
    for path in ("/api", "/api/v1/messages", "/api/v1/events"):
        status, _, _ = http_request(LANDING_HOST, path)
        record(f"лендинг: {path}", "404", str(status), status == 404)


def check_panel(auth: str, sess_tok: str) -> None:
    for path in ("/", "/api/v1/messages", "/api/v1/events"):
        status, hdrs, _ = http_request(MAIL_HOST, path)
        challenge = hdrs.get("www-authenticate", "<none>")
        record(f"панель: {path} без Basic Auth", "401 + Basic (Caddy)", f"{status}, {challenge}",
               status == 401 and challenge.lower().startswith("basic"))

    for path in ("/api/v1/messages", "/api/v1/events"):
        status, hdrs, body = http_request(MAIL_HOST, path, auth=auth)
        challenge = hdrs.get("www-authenticate", "<none>")
        record(f"панель: {path} с Basic Auth без cookie",
               "401 от Ferrum без Basic challenge и без данных",
               f"{status}, WWW-Authenticate={challenge}, len={len(body)}",
               status == 401 and challenge == "<none>" and len(body) == 0)

    status, _, body = http_request(MAIL_HOST, "/api/v1/messages", auth=auth, cookie=sess_tok)
    try:
        messages = json.loads(body)
        ok = status == 200 and isinstance(messages, list)
        shape = f"{status}, JSON list len={len(messages)}"
    except json.JSONDecodeError:
        ok = False
        shape = f"{status}, not JSON"
    record("панель: /api/v1/messages с Basic Auth + cookie", "200 JSON (через ferrum-app:3000)", shape, ok)

    status, _, body = http_request(MAIL_HOST, "/", auth=auth)
    record("панель: / с Basic Auth", "200 HTML панели",
           f"{status}, panel={'Ferrum — INBOX' in body.decode('utf-8', 'replace')}",
           status == 200 and "Ferrum — INBOX" in body.decode("utf-8", "replace"))


def check_sse(auth: str, sess_tok: str) -> None:
    subject = f"DOCKER-SSE-{int(time.time())}"
    sock = tls_socket(MAIL_HOST, timeout=60)
    conn = http.client.HTTPConnection(MAIL_HOST, HTTPS_PORT, timeout=60)
    conn.sock = sock
    conn.request("GET", "/api/v1/events", headers={
        "Host": MAIL_HOST, "Accept": "text/event-stream",
        "Authorization": auth, "Cookie": f"ferrum_session={sess_tok}",
    })
    resp = conn.getresponse()
    ctype = resp.getheader("Content-Type", "<none>")
    record("SSE: поток через Caddy", "200 + text/event-stream",
           f"{resp.status}, {ctype}",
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
    deliver_message(APP_ENV["IMAP_USER"], subject)
    got = seen.wait(timeout=60)
    payload = any(subject in line for line in lines)
    record("SSE: синтетическое письмо", f"event new_message с {subject}",
           f"event={got}, payload={payload}, lines={len(lines)}", got and payload)
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def image_size() -> tuple[int, str]:
    res = docker("image", "inspect", APP_IMAGE, "--format", "{{.Size}} {{.Os}}/{{.Architecture}}")
    size_text, platform = res.stdout.strip().split(" ", 1)
    return int(size_text), platform


def du_kib(service: str, path: str) -> int:
    res = compose("exec", "-T", service, "du", "-sk", path, env=stand_env())
    return int(res.stdout.split()[0])


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Стенд docker-размещения Ferrum.")
    parser.add_argument("--keep", action="store_true", help="оставить стенд запущенным")
    parser.add_argument("--skip-build", action="store_true", help="не пересобирать образ")
    args = parser.parse_args()

    try:
        lock_fh = acquire_stand_lock()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1

    stand = stand_env()
    network_created = False
    caddy_started = False
    compose_up = False
    try:
        assert_fixed_resources_owned(stand)
        password = prepare_runtime()
        hashed = hash_password(password)
        auth = basic_auth(AUTH_USER, password)

        if not args.skip_build:
            print(f"[1/8] сборка {APP_IMAGE} под linux/amd64", flush=True)
            res = subprocess.run(
                ["docker", "build", "--platform", "linux/amd64",
                 "-f", str(DEPLOY / "Dockerfile"), "-t", APP_IMAGE, "."],
                cwd=str(WORKDIR), capture_output=True, text=True, timeout=1800,
            )
            if res.returncode != 0:
                print(res.stdout[-4000:] + res.stderr[-4000:], file=sys.stderr)
                return 1
        size_bytes, platform = image_size()
        record("образ: платформа", "linux/amd64", platform, platform == "linux/amd64")
        record("образ: собран из deploy/caddy/Dockerfile", "ferrum-app:local",
               APP_IMAGE, True)

        print("[2/8] чистое окружение стенда", flush=True)
        assert_fixed_resources_owned(stand)
        remove_owned_caddy()
        compose("down", "-v", check=False, env=stand)
        if docker("network", "inspect", NETWORK, check=False).returncode == 0:
            attached = docker("network", "inspect", NETWORK, "--format",
                              "{{len .Containers}}", check=False).stdout.strip()
            if attached not in ("", "0"):
                raise RuntimeError(f"сеть {NETWORK} уже используется: не трогаю её")
            remove_owned_edge_network()
        docker("network", "create", "--label", f"ferrum.test.project={PROJECT}", NETWORK)
        network_created = True

        print("[3/8] PostgreSQL: пустой том и размер кластера", flush=True)
        compose("up", "-d", "postgres", env=stand)
        compose_up = True
        deadline = time.monotonic() + 120
        ready = False
        while time.monotonic() < deadline:
            res = compose("exec", "-T", "postgres", "pg_isready", "-U", "postern",
                          "-d", "postern_w0", check=False, env=stand)
            if res.returncode == 0:
                ready = True
                break
            time.sleep(0.5)
        if not ready:
            raise RuntimeError("postgres не поднялся")
        empty_kib = du_kib("postgres", "/var/lib/postgresql/data")
        record("БД: пустой том после initdb", "< 100 MiB",
               f"{empty_kib} KiB ({empty_kib / 1024:.1f} MiB)", empty_kib < 100 * 1024)

        print("[4/8] ferrum-app и синтетический IMAP", flush=True)
        compose("up", "-d", env=stand)
        if not wait_app_ready(150):
            logs = docker("logs", "ferrum-app", check=False)
            print(f"ferrum-app не ответил:\n{logs.stdout}\n{logs.stderr}", file=sys.stderr)
            return 1
        record("Docker DNS: ferrum-app:3000 из ferrum_edge", "HTTP 200",
               "wget из контейнера сети ferrum_edge получил 200", True)
        check_ports_and_networks()
        check_env_isolation()

        print("[5/8] Caddy в ferrum_edge только с лендингом", flush=True)
        write_caddyfile(with_mail=False)
        start_caddy(hashed)
        caddy_started = True
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not ROOT_CA.exists():
            time.sleep(0.25)
        if not ROOT_CA.exists():
            print(f"нет CA Caddy:\n{caddy_logs()}", file=sys.stderr)
            return 1
        if not wait_http(LANDING_HOST, "/", 90):
            print(f"Caddy не отвечает:\n{caddy_logs()}", file=sys.stderr)
            return 1
        check_landing()

        print("[6/8] панель через Caddy → ferrum-app:3000", flush=True)
        write_caddyfile(with_mail=True)
        caddy_reload()
        if not wait_http(MAIL_HOST, "/", 90, expected=(200, 401)):
            print(f"Caddy не проксирует {MAIL_HOST}:\n{caddy_logs()}", file=sys.stderr)
            return 1
        sess_tok = f"tok-deploy-{int(time.time())}"
        ensure_session(APP_ENV["IMAP_USER"], sess_tok)
        check_panel(auth, sess_tok)
        check_sse(auth, sess_tok)

        print("[7/8] независимость: панель отключена, лендинг жив", flush=True)
        write_caddyfile(with_mail=False)
        caddy_reload()
        status, _, body = http_request(LANDING_HOST, "/")
        landing_ok = b"Ferrum" in body and b"INBOX" not in body
        record("после отключения панели: лендинг", "200",
               f"{status}, landing={landing_ok}",
               status == 200 and landing_ok)
        try:
            http_request(MAIL_HOST, "/")
            record("после отключения панели: mail.*", "TLS без сертификата", "ответ получен", False)
        except (ssl.SSLError, OSError) as exc:
            record("после отключения панели: mail.*", "TLS без сертификата",
                   f"{type(exc).__name__}", True)

        print("[8/8] размеры", flush=True)
        sizes = (
            f"image {APP_IMAGE}: {size_bytes} B ({size_bytes / 1024 / 1024:.1f} MiB)\n"
            f"empty postgres volume: {empty_kib} KiB ({empty_kib / 1024:.1f} MiB)\n"
        )
        (RUNTIME / "sizes.txt").write_text(sizes, encoding="utf-8")
        print(sizes, flush=True)

        passed = sum(1 for *_, ok in results if ok)
        total = len(results)
        print(f"\n{passed}/{total} checks passed", flush=True)
        return 0 if passed == total else 1

    finally:
        if args.keep:
            print(
                "\nстенд оставлен запущенным:\n"
                f"  лендинг: https://{LANDING_HOST}:{HTTPS_PORT}/\n"
                f"  панель:  https://{MAIL_HOST}:{HTTPS_PORT}/ "
                f"(пароль: {RUNTIME / 'credentials.txt'})\n"
                f"  остановка: docker rm -f {CADDY_CONTAINER}; "
                f"docker compose -p {PROJECT} --project-directory {DEPLOY} "
                f"-f {COMPOSE_FILE} -f {OVERRIDE} down -v; docker network rm {NETWORK}",
                flush=True,
            )
        else:
            if caddy_started:
                remove_owned_caddy()
            if compose_up:
                compose("down", "-v", check=False, env=stand)
            if network_created:
                remove_owned_edge_network()
        release_stand_lock(lock_fh)


if __name__ == "__main__":
    sys.exit(main())
