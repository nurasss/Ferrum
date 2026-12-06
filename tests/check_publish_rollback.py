"""Публикация и откат Ferrum на локальной копии общего Caddy.

Стенд поднимает caddy:2.11.4-alpine с контрольным сайтом и проходит полный
цикл на реальном контейнере:

    исходный сайт → лендинг → повтор лендинга → панель →
    откат панели → откат лендинга

После каждого шага проверяются HTTPS-статус контрольного сайта, статус
лендинга и число импортов Ferrum. Отдельный сценарий ошибки показывает, что
`caddy validate` останавливает применение некорректного фрагмента до reload.
Проверяется, что контейнер видит изменения bind-файла Caddyfile.

Всё живёт в проекте ``ferrum_publish_test`` с собственными именами.
Ресурсы ``ferrum_deploy_test`` только читаются и не удаляются.

Usage:
    python tests/check_publish_rollback.py [--keep]
"""

import argparse
import http.client
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent.parent
DEPLOY = WORKDIR / "deploy" / "caddy"
BASE = WORKDIR / "tests" / "compose" / "publish-caddy.fixture.yml"
LANDING = DEPLOY / "timetrack-caddy.landing.yml"
PANEL = DEPLOY / "timetrack-caddy.panel.yml"
BROKEN_MOUNT = WORKDIR / "tests" / "compose" / "publish-broken.override.yml"
NETWORK_OVERRIDE = WORKDIR / "tests" / "compose" / "publish-network.override.yml"
LANDING_BACKEND = WORKDIR / "tests" / "compose" / "publish-landing.override.yml"

RUNTIME = WORKDIR / "tests" / "preview" / "runtime-publish"
CADDYFILE = RUNTIME / "Caddyfile"
CONTROL_SITE = RUNTIME / "control-site"
FRAGMENTS = RUNTIME / "ferrum"
CA_FILE = RUNTIME / "ca.crt"

PROJECT = "ferrum_publish_test"
CONTAINER = "ferrum-publish-caddy"
NETWORK_CONTROL = "ferrum_publish_control"
NETWORK_EDGE = "ferrum_publish_edge"
VOL_DATA = "ferrum_publish_caddy_data"
VOL_CONFIG = "ferrum_publish_caddy_config"
VOL_LANDING = "ferrum_publish_landing_data"
LANDING_IMAGE = "ferrum-landing:local"
BACKEND = "ferrum-publish-landing"
CADDY_IMAGE = "caddy:2.11.4-alpine"
HTTPS_PORT = 18443
HTTP_PORT = 18080

CONTROL_HOST = "control.publish.test"
LANDING_HOST = "ferrum.nuras.space"
MAIL_HOST = "mail.ferrum.nuras.space"
CONTROL_MARKER = f"CONTROL-{secrets.token_hex(4)}"

LANDING_LINE = "import /etc/caddy/ferrum/ferrum-landing.caddy"
MAIL_LINE = "import /etc/caddy/ferrum/ferrum-mail.caddy"
BROKEN_LINE = "import /etc/caddy/ferrum/ferrum-broken.caddy"

# Лендинг — настоящий Node-сервер в сети ferrum_edge (DNS ferrum-landing),
# поэтому сеть и backend входят уже в этап «лендинг». FILES_DOWN — всё сразу.
FILES_BASE = [BASE, BROKEN_MOUNT]
FILES_LANDING = [BASE, BROKEN_MOUNT, LANDING, NETWORK_OVERRIDE, LANDING_BACKEND]
FILES_PANEL = [BASE, BROKEN_MOUNT, LANDING, PANEL, NETWORK_OVERRIDE, LANDING_BACKEND]
FILES_DOWN = FILES_PANEL

results: list[tuple[str, str, str, bool]] = []
rows: list[dict] = []
cleanup_report: list[tuple[str, str, bool]] = []


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def docker(*args: str, check: bool = True, timeout: int = 180,
           input_text: str | None = None) -> subprocess.CompletedProcess:
    res = subprocess.run(["docker", *args], capture_output=True, text=True,
                         timeout=timeout, input=input_text)
    if check and res.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def compose(*args: str, files: list[Path], env: dict | None = None,
            check: bool = True, timeout: int = 180) -> subprocess.CompletedProcess:
    full_env = os.environ.copy()
    full_env.update(env or {})
    cmd = ["docker", "compose", "-p", PROJECT, "--project-directory", str(RUNTIME)]
    for path in files:
        cmd += ["-f", str(path)]
    cmd += list(args)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=full_env)
    if check and res.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{res.stdout}\n{res.stderr}")
    return res


def container_id() -> str:
    return docker("inspect", CONTAINER, "--format", "{{.Id}}").stdout.strip()


def container_text() -> str:
    # Docker Desktop на Windows может на мгновение отдать пустой bind-файл
    # сразу после truncate; несколько коротких повторов снимают гонку.
    last = None
    for _ in range(30):
        res = docker("exec", CONTAINER, "cat", "/etc/caddy/Caddyfile", check=False)
        if res.returncode == 0:
            return res.stdout.replace("\r\n", "\n")
        last = res
        time.sleep(0.1)
    raise RuntimeError(f"не удалось прочитать Caddyfile в контейнере: {last.stderr if last else ''}")


def host_text() -> str:
    return CADDYFILE.read_text(encoding="utf-8").replace("\r\n", "\n")


def imports(text: str) -> int:
    return sum(1 for line in text.splitlines()
               if line.strip().startswith("import /etc/caddy/ferrum/"))


def wait_visible(line: str, present: bool, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        text = container_text()
        if (line in text) == present:
            return True
        time.sleep(0.2)
    return False


def add_import(line: str) -> None:
    # Дозапись в тот же файл (тот же inode), поэтому bind-монтирование
    # отдельного файла видит изменение без пересоздания контейнера.
    lines = host_text().splitlines()
    if line not in lines:
        with open(CADDYFILE, "ab") as fh:
            fh.write((line + "\n").encode("utf-8"))
    if not wait_visible(line, True):
        raise RuntimeError(f"контейнер не увидел добавленный {line!r}")


def remove_import(line: str) -> None:
    # Не truncate: Docker Desktop теряет single-file bind, если файл
    # схлопнуть в ноль. Перезаписываем тот же inode и добиваем до прежней
    # длины комментарием — размер файла не уменьшается.
    old = CADDYFILE.read_bytes()
    kept = [item for item in old.splitlines()
            if item.decode("utf-8", "replace").strip() != line]
    new = b"\n".join(kept) + b"\n"
    need = len(old) - len(new)
    if need > 0:
        new += b"#" * (need - 1) + b"\n"
    with open(CADDYFILE, "r+b") as fh:
        fh.seek(0)
        fh.write(new)
        fh.flush()
        os.fsync(fh.fileno())
    if not wait_visible(line, False):
        raise RuntimeError(f"контейнер всё ещё видит удалённый {line!r}")


def validate() -> subprocess.CompletedProcess:
    return docker("exec", CONTAINER, "caddy", "validate",
                  "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
                  check=False)


def reload_caddy() -> None:
    res = docker("exec", CONTAINER, "caddy", "reload",
                 "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile",
                 check=False)
    if res.returncode != 0:
        raise RuntimeError(f"caddy reload failed:\n{res.stdout}\n{res.stderr}")


def validate_and_reload() -> None:
    res = validate()
    if res.returncode != 0:
        raise RuntimeError(f"caddy validate failed:\n{res.stdout}\n{res.stderr}")
    reload_caddy()


def tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(CA_FILE))
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def status(host: str, path: str = "/") -> int | None:
    """HTTP-статус по HTTPS; None — имя не обслуживается/нет TLS."""
    try:
        raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=8)
        sock = tls_context().wrap_socket(raw, server_hostname=host)
        conn = http.client.HTTPConnection(host, HTTPS_PORT, timeout=8)
        conn.sock = sock
        conn.request("GET", path, headers={"Host": host, "Connection": "close"})
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp.status
    except (ssl.SSLError, OSError):
        return None


def get(host: str, path: str, method: str = "GET") -> tuple[int | None, str | None]:
    """Статус и Location по HTTPS."""
    try:
        raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=8)
        sock = tls_context().wrap_socket(raw, server_hostname=host)
        conn = http.client.HTTPConnection(host, HTTPS_PORT, timeout=8)
        conn.sock = sock
        conn.request(method, path, headers={"Host": host, "Connection": "close"})
        resp = conn.getresponse()
        resp.read()
        location = resp.getheader("Location")
        conn.close()
        return resp.status, location
    except (ssl.SSLError, OSError):
        return None, None


def check_landing_routes(step: str) -> None:
    """Те же маршруты, что в боевом лендинге, через Caddy стенда."""
    code, _ = get(LANDING_HOST, "/")
    record(f"{step}: главная лендинга (Node за Caddy)", "200", str(code), code == 200)
    code, loc = get(LANDING_HOST, "/login")
    record(f"{step}: /login", "302 -> https://mail.ferrum.nuras.space/",
           f"{code} -> {loc}", code == 302 and loc == f"https://{MAIL_HOST}/")
    for path in ("/api/v1/messages", "/api/v1/events"):
        code, _ = get(LANDING_HOST, path)
        record(f"{step}: {path}", "404", str(code), code == 404)


def control_body() -> str:
    raw = socket.create_connection(("127.0.0.1", HTTPS_PORT), timeout=8)
    sock = tls_context().wrap_socket(raw, server_hostname=CONTROL_HOST)
    conn = http.client.HTTPConnection(CONTROL_HOST, HTTPS_PORT, timeout=8)
    conn.sock = sock
    conn.request("GET", "/", headers={"Host": CONTROL_HOST, "Connection": "close"})
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", "replace")
    conn.close()
    return body


def wait_control(timeout: float = 90.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if status(CONTROL_HOST) == 200:
            return True
        time.sleep(0.4)
    return False


def fetch_ca(timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = docker("exec", CONTAINER, "cat",
                     "/data/caddy/pki/authorities/local/root.crt", check=False)
        if res.returncode == 0 and "BEGIN CERTIFICATE" in res.stdout:
            CA_FILE.write_text(res.stdout, encoding="utf-8")
            return True
        time.sleep(0.3)
    return False


def hash_via_stdin(password: str) -> str:
    """Как в инструкции: caddy hash-password читает пароль из stdin."""
    res = docker("exec", "-i", CONTAINER, "caddy", "hash-password",
                 input_text=password + "\n")
    value = res.stdout.strip()
    if not value.startswith("$2"):
        raise RuntimeError(f"неожиданный хеш: {value!r}")
    return value


def compose_up(files: list[Path], env: dict | None = None) -> None:
    compose("up", "-d", "--no-deps", "caddy", files=files, env=env)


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
    CONTROL_SITE.mkdir(parents=True)
    FRAGMENTS.mkdir(parents=True)
    (CONTROL_SITE / "index.html").write_text(
        "<!doctype html><html><body>"
        f"<h1>control</h1><p data-control=\"{CONTROL_MARKER}\">{CONTROL_MARKER}</p>"
        "</body></html>\n",
        encoding="utf-8",
    )
    shutil.copyfile(DEPLOY / "ferrum-landing.caddy", FRAGMENTS / "ferrum-landing.caddy")
    shutil.copyfile(DEPLOY / "ferrum-mail.caddy", FRAGMENTS / "ferrum-mail.caddy")
    (FRAGMENTS / "ferrum-broken.caddy").write_text(
        "# Намеренно некорректный фрагмент для сценария ошибки.\n"
        "broken.publish.test {\n"
        "\trespond \"broken\"\n"
        "\tthis_directive_does_not_exist on purpose\n"
        "}\n",
        encoding="utf-8",
    )
    CADDYFILE.write_text(
        "{\n"
        "\tlocal_certs\n"
        "\tskip_install_trust\n"
        f"\thttps_port {HTTPS_PORT}\n"
        "\tadmin localhost:2019\n"
        "}\n"
        "\n"
        f"{CONTROL_HOST} {{\n"
        "\troot * /srv/control-site\n"
        "\tfile_server\n"
        "}\n",
        encoding="utf-8",
    )
    return secrets.token_urlsafe(9)


def leftover_state() -> dict:
    """Состояние чужих ресурсов ferrum_deploy_test — только чтение."""
    state = {"containers": {}, "networks": {}, "volumes": {}}
    for name in ("ferrum-app", "ferrum-postgres"):
        res = docker("inspect", name, "--format",
                     "{{.Id}}|{{.State.Status}}", check=False)
        if res.returncode == 0:
            cid, stat = res.stdout.strip().split("|", 1)
            state["containers"][name] = (cid, stat)
    for name in ("ferrum_edge", "ferrum_internal"):
        res = docker("network", "inspect", name, "--format", "{{.Id}}", check=False)
        if res.returncode == 0:
            state["networks"][name] = res.stdout.strip()
    for name in ("ferrum_deploy_test_pg_data", "ferrum_deploy_test_dovecot_mail"):
        res = docker("volume", "inspect", name, "--format",
                     "{{.Name}}|{{.CreatedAt}}", check=False)
        if res.returncode == 0:
            state["volumes"][name] = res.stdout.strip()
    return state


def preflight(leftovers: dict) -> None:
    print("[preflight] имена тестового проекта", flush=True)
    planned = {
        "container": CONTAINER,
        "networks": [NETWORK_CONTROL, NETWORK_EDGE],
        "volumes": [VOL_DATA, VOL_CONFIG, VOL_LANDING],
    }
    print(f"  container: {planned['container']}", flush=True)
    print(f"  networks:  {', '.join(planned['networks'])}", flush=True)
    print(f"  volumes:   {', '.join(planned['volumes'])}", flush=True)

    for name in (CONTAINER, BACKEND):
        exists_container = docker("inspect", name, check=False).returncode == 0
        record(f"preflight: контейнер {name} не занят", "отсутствует",
               "занят" if exists_container else "свободен", not exists_container)
    has_image = docker("image", "inspect", LANDING_IMAGE, check=False).returncode == 0
    record("preflight: образ лендинга", f"{LANDING_IMAGE} собран (docker build -t "
           f"{LANDING_IMAGE} landing)", "есть" if has_image else "нет", has_image)
    for name in planned["networks"]:
        exists = docker("network", "inspect", name, check=False).returncode == 0
        record(f"preflight: сеть {name}", "отсутствует", "занята" if exists else "свободна",
               not exists)
    for name in planned["volumes"]:
        exists = docker("volume", "inspect", name, check=False).returncode == 0
        record(f"preflight: том {name}", "отсутствует", "занят" if exists else "свободен",
               not exists)

    print("[preflight] оставшиеся ресурсы ferrum_deploy_test (не трогаем)", flush=True)
    for name, (cid, stat) in leftovers["containers"].items():
        print(f"  container {name}: {cid[:12]} {stat}", flush=True)
    for name, nid in leftovers["networks"].items():
        print(f"  network {name}: {nid[:12]}", flush=True)
    for name, desc in leftovers["volumes"].items():
        print(f"  volume {name}: {desc}", flush=True)
    record("preflight: чужие ресурсы зафиксированы", "ferrum_deploy_test не изменяется",
           f"containers={len(leftovers['containers'])}, "
           f"networks={len(leftovers['networks'])}, volumes={len(leftovers['volumes'])}",
           True)


def add_row(step: str, control: int | None, landing: int | None,
            count: int, note: str) -> None:
    rows.append({
        "step": step,
        "control": control if control is not None else "—",
        "landing": landing if landing is not None else "TLS нет",
        "imports": count,
        "note": note,
    })


def check_control(step: str) -> int | None:
    code = status(CONTROL_HOST)
    record(f"{step}: контрольный сайт по HTTPS", "200", str(code), code == 200)
    body = control_body() if code == 200 else ""
    record(f"{step}: уникальный ответ контрольного сайта", CONTROL_MARKER,
           "маркер найден" if CONTROL_MARKER in body else "маркера нет",
           CONTROL_MARKER in body)
    return code


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Публикация и откат Ferrum на Caddy.")
    parser.add_argument("--keep", action="store_true", help="оставить стенд запущенным")
    args = parser.parse_args()

    leftovers = leftover_state()
    prepare_runtime()
    preflight(leftovers)

    password = secrets.token_urlsafe(9)
    env = {"FERRUM_BASIC_AUTH_HASH": "$2a$14$placeholderplaceholderplaceholde"}
    caddy_started = False
    network_created = False
    edge_created = False
    ok = True
    try:
        print("[step 0] исходный сайт", flush=True)
        compose_up(FILES_BASE)
        caddy_started = True
        if not fetch_ca():
            raise RuntimeError("Caddy не создал локальный CA")
        if not wait_control():
            raise RuntimeError("контрольный сайт не поднялся")
        cid0 = container_id()
        marker = f"PUBLISH-MARKER-{secrets.token_hex(4)}"
        docker("exec", CONTAINER, "sh", "-c",
               f"printf '%s' '{marker}' > /data/publish-marker")
        volumes_before = {
            name: docker("volume", "inspect", name, "--format",
                         "{{.Name}}|{{.CreatedAt}}").stdout.strip()
            for name in (VOL_DATA, VOL_CONFIG)
        }
        code = check_control("step 0")
        add_row("0. Исходный сайт", code, None, imports(container_text()),
                f"container {cid0[:12]}, маркер тома записан")
        record("step 0: импортов Ferrum", "0", str(imports(container_text())),
               imports(container_text()) == 0)

        # Хеш для панели получаем без --plaintext: пароль уходит в stdin.
        password_hash = hash_via_stdin(password)
        record("Basic Auth: хеш через stdin", "$2...", password_hash[:4] + "...",
               password_hash.startswith("$2"))
        env["FERRUM_BASIC_AUTH_HASH"] = password_hash

        print("[step 1] добавить лендинг (recreate для монтирования + import)", flush=True)
        if docker("network", "inspect", NETWORK_EDGE, check=False).returncode != 0:
            docker("network", "create", NETWORK_EDGE)
            edge_created = True
        compose("up", "-d", "--no-deps", "ferrum-landing", files=FILES_LANDING)
        compose_up(FILES_LANDING)
        cid1 = container_id()
        record("step 1: recreate контейнера", "новый ID", f"{cid0[:12]} → {cid1[:12]}",
               cid1 != cid0)
        if not wait_control():
            raise RuntimeError("после добавления лендинга контрольный сайт не отвечает")
        add_import(LANDING_LINE)
        record("step 1: контейнер видит новый import в bind-файле", LANDING_LINE,
               "виден", True)
        validate_and_reload()
        code = check_control("step 1")
        landing = None
        for _ in range(25):
            landing = status(LANDING_HOST)
            if landing is not None:
                break
            time.sleep(0.2)
        count = imports(container_text())
        record("step 1: лендинг", "200", str(landing), landing == 200)
        record("step 1: импортов Ferrum", "1", str(count), count == 1)
        check_landing_routes("step 1")
        add_row("1. Добавить лендинг", code, landing, count, "recreate + import + reload")

        print("[step 2] повторить добавление лендинга (без recreate)", flush=True)
        compose_up(FILES_LANDING)
        cid2 = container_id()
        record("step 2: повтор не пересоздаёт контейнер", cid1[:12], cid2[:12],
               cid2 == cid1)
        add_import(LANDING_LINE)  # идемпотентно: строка уже есть
        validate_and_reload()
        code = check_control("step 2")
        landing = status(LANDING_HOST)
        count = imports(container_text())
        record("step 2: повтор не дублирует import", "1", str(count), count == 1)
        record("step 2: лендинг", "200", str(landing), landing == 200)
        add_row("2. Повторить добавление лендинга", code, landing, count,
                "без recreate, import не дублируется")

        print("[step 3] ошибка: некорректный фрагмент", flush=True)
        add_import(BROKEN_LINE)
        record("step 3: контейнер видит bad import", BROKEN_LINE, "виден", True)
        res = validate()
        detail = (res.stdout + res.stderr).strip().splitlines()
        detail = detail[0][:160] if detail else "нет вывода"
        record("step 3: caddy validate", "exit != 0", f"exit {res.returncode}: {detail}",
               res.returncode != 0)
        code = check_control("step 3")
        landing = status(LANDING_HOST)
        record("step 3: контрольный сайт после неудачной проверки", "200", str(code),
               code == 200)
        record("step 3: reload не выполнялся", "работает прежний конфиг",
               f"control={code}, landing={landing}", code == 200 and landing == 200)
        remove_import(BROKEN_LINE)
        res = validate()
        record("step 3: после удаления bad import", "exit 0", f"exit {res.returncode}",
               res.returncode == 0)
        count = imports(container_text())
        add_row("3. Ошибка: bad fragment", code, landing, count,
                "validate exit 1, reload не вызывался; import удалён")

        print("[step 3b] повтор команды после сбоя", flush=True)
        compose_up(FILES_LANDING)
        add_import(LANDING_LINE)
        validate_and_reload()
        code = check_control("step 3b")
        landing = status(LANDING_HOST)
        count = imports(container_text())
        record("step 3b: повтор после сбоя не дублирует import", "1", str(count),
               count == 1)
        record("step 3b: лендинг после повтора", "200", str(landing), landing == 200)
        record("step 3b: контейнер не пересоздан", cid2[:12], container_id()[:12],
               container_id() == cid2)
        add_row("3b. Повтор после сбоя", code, landing, count,
                "тот же контейнер, import=1, landing=200")

        print("[step 4] добавить панель (recreate + network + import)", flush=True)
        compose_up(FILES_PANEL, env=env)
        cid4 = container_id()
        record("step 4: recreate контейнера", "новый ID", f"{cid2[:12]} → {cid4[:12]}",
               cid4 != cid2)
        if not wait_control():
            raise RuntimeError("после добавления панели контрольный сайт не отвечает")
        add_import(MAIL_LINE)
        validate_and_reload()
        code = check_control("step 4")
        landing = status(LANDING_HOST)
        mail = status(MAIL_HOST)
        count = imports(container_text())
        record("step 4: лендинг", "200", str(landing), landing == 200)
        record("step 4: панель без пароля", "401", str(mail), mail == 401)
        record("step 4: импортов Ferrum", "2", str(count), count == 2)
        add_row("4. Добавить панель", code, landing, count,
                f"recreate + network, mail={mail}, imports=2")

        print("[step 5] откат панели (reload, затем landing-only recreate)", flush=True)
        remove_import(MAIL_LINE)
        validate_and_reload()
        code = check_control("step 5a")
        landing = status(LANDING_HOST)
        mail = status(MAIL_HOST)
        count = imports(container_text())
        record("step 5a: лендинг после отката панели", "200", str(landing),
               landing == 200)
        record("step 5a: панель снята", "TLS нет", "TLS нет" if mail is None else str(mail),
               mail is None)
        record("step 5a: импортов Ferrum", "1", str(count), count == 1)
        compose_up(FILES_LANDING)
        cid5 = container_id()
        record("step 5b: landing-only recreate", "новый ID",
               f"{cid4[:12]} → {cid5[:12]}", cid5 != cid4)
        code = check_control("step 5b")
        landing = status(LANDING_HOST)
        count = imports(container_text())
        record("step 5b: лендинг", "200", str(landing), landing == 200)
        record("step 5b: импортов Ferrum", "1", str(count), count == 1)
        check_landing_routes("step 5b")
        add_row("5. Откат панели", code, landing, count,
                "5a reload + 5b landing-only recreate, panel снята")

        print("[step 6] откат лендинга (reload, затем base recreate)", flush=True)
        remove_import(LANDING_LINE)
        validate_and_reload()
        code = check_control("step 6a")
        landing = status(LANDING_HOST)
        count = imports(container_text())
        record("step 6a: лендинг снят", "TLS нет",
               "TLS нет" if landing is None else str(landing), landing is None)
        record("step 6a: импортов Ferrum", "0", str(count), count == 0)
        compose_up(FILES_BASE)
        cid6 = container_id()
        record("step 6b: base recreate", "новый ID", f"{cid5[:12]} → {cid6[:12]}",
               cid6 != cid5)
        code = check_control("step 6b")
        landing = status(LANDING_HOST)
        count = imports(container_text())
        volumes_after = {
            name: docker("volume", "inspect", name, "--format",
                         "{{.Name}}|{{.CreatedAt}}").stdout.strip()
            for name in (VOL_DATA, VOL_CONFIG)
        }
        record("step 6b: тома Caddy сохранились", "те же Name/CreatedAt",
               f"{sorted(volumes_after.values())}",
               volumes_after == volumes_before)
        marker_now = docker("exec", CONTAINER, "cat", "/data/publish-marker").stdout.strip()
        record("step 6b: данные в /data сохранились", marker, marker_now, marker_now == marker)
        record("step 6b: импортов Ferrum", "0", str(count), count == 0)
        record("step 6b: Node-лендинг остался запущенным", "running",
               docker("inspect", BACKEND, "--format", "{{.State.Status}}",
                      check=False).stdout.strip(),
               docker("inspect", BACKEND, "--format", "{{.State.Status}}",
                      check=False).stdout.strip() == "running")
        add_row("6. Откат лендинга", code, landing, count,
                "6a reload + 6b base recreate, тома на месте")

        ok = all(item[3] for item in results)
        print("\n| Шаг | Контрольный сайт | Лендинг | Импортов Ferrum | Примечание |", flush=True)
        print("| --- | --- | --- | --- | --- |", flush=True)
        for row in rows:
            print(f"| {row['step']} | {row['control']} | {row['landing']} | "
                  f"{row['imports']} | {row['note']} |", flush=True)
        return 0 if ok else 1

    finally:
        if args.keep:
            print(f"\nстенд оставлен: https://{CONTROL_HOST}:{HTTPS_PORT}/; "
                  f"остановка: python tests/check_publish_rollback.py (без --keep) "
                  "или docker compose -p ferrum_publish_test down -v", flush=True)
        else:
            print("\n[cleanup] удаляем только ferrum_publish_test", flush=True)
            down = compose("down", "-v", "--remove-orphans", files=FILES_DOWN,
                           env=env, check=False)
            cleanup_report.append(("compose down -v",
                                   f"exit {down.returncode}", down.returncode == 0))
            if docker("network", "inspect", NETWORK_EDGE, check=False).returncode == 0:
                rm = docker("network", "rm", NETWORK_EDGE, check=False)
                cleanup_report.append((f"network rm {NETWORK_EDGE}",
                                       f"exit {rm.returncode}", rm.returncode == 0))

            # Ждём фактического исчезновения ресурсов своего проекта.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                containers = docker("ps", "-a", "--filter",
                                    f"label=com.docker.compose.project={PROJECT}",
                                    "--format", "{{.Names}}").stdout.strip()
                if not containers:
                    break
                time.sleep(0.5)
            own_containers = docker("ps", "-a", "--filter",
                                    f"label=com.docker.compose.project={PROJECT}",
                                    "--format", "{{.Names}}").stdout.strip()
            own_networks = docker("network", "ls", "--filter",
                                  f"label=com.docker.compose.project={PROJECT}",
                                  "--format", "{{.Name}}").stdout.strip()
            own_volumes = docker("volume", "ls", "--filter",
                                 f"label=com.docker.compose.project={PROJECT}",
                                 "--format", "{{.Name}}").stdout.strip()
            named_networks = [n for n in (NETWORK_CONTROL, NETWORK_EDGE)
                              if docker("network", "inspect", n, check=False).returncode == 0]
            named_volumes = [v for v in (VOL_DATA, VOL_CONFIG, VOL_LANDING)
                             if docker("volume", "inspect", v, check=False).returncode == 0]
            container_gone = all(docker("inspect", n, check=False).returncode != 0
                                 for n in (CONTAINER, BACKEND))

            for label, actual, good in (
                ("контейнеры проекта", own_containers or "нет", not own_containers),
                ("сети проекта", own_networks or "нет", not own_networks),
                ("тома проекта", own_volumes or "нет", not own_volumes),
                ("именованные сети", ", ".join(named_networks) or "нет", not named_networks),
                ("именованные тома", ", ".join(named_volumes) or "нет", not named_volumes),
                ("container_name", "нет" if container_gone else "остался", container_gone),
            ):
                cleanup_report.append((label, actual, good))
                record(f"cleanup: {label}", "нет ресурсов", actual, good)

            for name, (cid, _stat) in leftovers["containers"].items():
                res = docker("inspect", name, "--format", "{{.Id}}", check=False)
                same = res.returncode == 0 and res.stdout.strip() == cid
                record(f"cleanup: чужой {name} не тронут", "тот же ID",
                       "тот же" if same else "изменён/удалён", same)
            for name, nid in leftovers["networks"].items():
                res = docker("network", "inspect", name, "--format", "{{.Id}}", check=False)
                same = res.returncode == 0 and res.stdout.strip() == nid
                record(f"cleanup: чужая сеть {name} не тронута", "тот же ID",
                       "та же" if same else "изменена/удалена", same)
            for name, desc in leftovers["volumes"].items():
                res = docker("volume", "inspect", name, "--format",
                             "{{.Name}}|{{.CreatedAt}}", check=False)
                same = res.returncode == 0 and res.stdout.strip() == desc
                record(f"cleanup: чужой том {name} не тронут", "тот же Name/CreatedAt",
                       "тот же" if same else "изменён/удалён", same)

            for label, actual, good in cleanup_report:
                print(f"  {label}: {actual} {'OK' if good else 'FAIL'}", flush=True)
            passed = sum(1 for *_, good in results if good)
            total = len(results)
            print(f"\n{passed}/{total} checks passed", flush=True)
            if not all(good for _, _, good in cleanup_report):
                print("cleanup FAILED: остались ресурсы тестового проекта", file=sys.stderr)
                # Перекрывает уже вычисленный код возврата: очистка — часть проверки.
                raise SystemExit(1)


if __name__ == "__main__":
    sys.exit(main())
