"""Проверка разделения Compose-этапов Ferrum (без запуска контейнеров).

1. Этап «лендинг»: overlay добавляет Caddy сеть ferrum_edge (там живёт
   Node-сервер ferrum-landing) и фрагмент; статики лендинга больше нет.
   В конфигурации нет FERRUM_BASIC_AUTH_HASH, ferrum-app и PostgreSQL.
2. Этап «панель»: overlay добавляет сеть ferrum_edge, монтирование фрагмента
   и требует хеш; основная сеть timetrack_timetrack и тома /data, /config
   остаются из базового файла.
3. Окружения разделены: ferrum-app получает DATABASE_URL и IMAP_*, postgres —
   только POSTGRES_*; ни один из контейнеров не публикует порт на хост.
   ferrum-landing: WAITLIST_DB_PATH=/data/waitlist.sqlite, постоянный том
   на /data, только сеть edge, порт Node на хост не публикуется.

Секреты только фиктивные; печатаются имена переменных, не значения.

Usage:
    python tests/check_deploy_compose.py
"""

import json
import os
import subprocess
import sys
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent.parent
DEPLOY = WORKDIR / "deploy" / "caddy"
BASE = WORKDIR / "tests" / "compose" / "timetrack-caddy.prod.fixture.yml"
LANDING = DEPLOY / "timetrack-caddy.landing.yml"
PANEL = DEPLOY / "timetrack-caddy.panel.yml"
FERRUM = DEPLOY / "ferrum.compose.yml"
APP_EXAMPLE = DEPLOY / "app.env.example"
PG_EXAMPLE = DEPLOY / "postgres.env.example"
RUNTIME = WORKDIR / "tests" / "preview" / "runtime-deploy"

HASH_ENV = "FERRUM_BASIC_AUTH_HASH"

# Фиктивные значения: проверяются только имена и структура.
APP_ENV = {
    "DATABASE_URL": "postgres://postern:test-only@postgres:5432/postern_w0",
    "IMAP_HOST": "dovecot",
    "IMAP_PORT": "993",
    "IMAP_TLS": "true",
    "IMAP_USER": "test@postern.local",
    "IMAP_PASS": "test-only",
}
PG_ENV = {
    "POSTGRES_USER": "postern",
    "POSTGRES_PASSWORD": "test-only",
    "POSTGRES_DB": "postern_w0",
}

results: list[tuple[str, str, str, bool]] = []


def record(address: str, expected: str, actual: str, ok: bool) -> None:
    results.append((address, expected, actual, ok))
    print(f"[{'OK ' if ok else 'FAIL'}] {address} | expected={expected} | actual={actual}", flush=True)


def compose(files: list[Path], *, project: str, env: dict, extra: list[str]):
    cmd = ["docker", "compose", "-p", project, "--project-directory", str(DEPLOY)]
    for path in files:
        cmd += ["-f", str(path)]
    cmd += extra
    full_env = os.environ.copy()
    full_env.pop(HASH_ENV, None)
    full_env.update(env)
    return subprocess.run(cmd, capture_output=True, text=True, env=full_env, timeout=120)


def config(files: list[Path], *, project: str, env: dict | None = None):
    res = compose(files, project=project, env=env or {}, extra=["config", "--format", "json"])
    if res.returncode != 0:
        return None, res
    return json.loads(res.stdout), res


def mount_targets(service: dict) -> dict[str, dict]:
    return {v.get("target"): v for v in service.get("volumes", [])}


def env_keys(service: dict) -> set[str]:
    return set((service.get("environment") or {}).keys())


def volume_names(data: dict, service: dict) -> dict[str, str]:
    """Имена глобальных томов для целей /data и /config."""
    declared = data.get("volumes", {})
    result: dict[str, str] = {}
    for mount in service.get("volumes", []):
        target = mount.get("target")
        if target in ("/data", "/config"):
            key = mount.get("source", "")
            result[target] = declared.get(key, {}).get("name", key)
    return result


def env_file_keys(path: Path) -> set[str]:
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        keys.add(line.split("=", 1)[0].strip())
    return keys


def check_landing_stage() -> None:
    data, res = config([BASE, LANDING], project="timetrack")
    if data is None:
        record("лендинг: docker compose config", "exit 0", res.stderr.strip()[:300], False)
        return
    record("лендинг: docker compose config", "exit 0", "exit 0", True)

    services = data.get("services", {})
    record("лендинг: состав сервисов", "{caddy} (без Ferrum и PostgreSQL)",
           str(sorted(services)), set(services) == {"caddy"})

    caddy = services.get("caddy", {})
    record("лендинг: сети Caddy", "{timetrack, ferrum_edge}",
           str(sorted(caddy.get("networks", {}))),
           set(caddy.get("networks", {})) == {"timetrack", "ferrum_edge"})
    record("лендинг: top-level сети", "{timetrack, ferrum_edge(external)}",
           str(sorted(data.get("networks", {}))),
           set(data.get("networks", {})) == {"timetrack", "ferrum_edge"}
           and data["networks"]["ferrum_edge"].get("external") is True)
    record("лендинг: env без FERRUM_BASIC_AUTH_HASH", "переменной нет",
           str(sorted(env_keys(caddy))),
           HASH_ENV not in env_keys(caddy) and not any(
               k.startswith(("IMAP_", "POSTGRES_", "DATABASE_URL")) for k in env_keys(caddy)))

    mounts = mount_targets(caddy)
    expected_fragment = "/etc/caddy/ferrum/ferrum-landing.caddy"
    record("лендинг: фрагмент Caddyfile", expected_fragment,
           str(sorted(mounts)), expected_fragment in mounts)
    record("лендинг: статики лендинга нет", "/srv/ferrum-landing не монтируется",
           str(sorted(mounts)), "/srv/ferrum-landing" not in mounts)
    record("лендинг: почтовый фрагмент не монтируется",
           "ferrum-mail.caddy отсутствует",
           str([p for p in mounts if "ferrum-mail" in (p or "")] or "нет"),
           not any("ferrum-mail" in (p or "") for p in mounts))

    volumes = {t: mounts.get(t, {}) for t in ("/data", "/config")}
    keep = all(v.get("type") == "volume" for v in volumes.values())
    names = set(volume_names(data, caddy).values())
    record("лендинг: тома /data и /config", "type=volume, timetrack_caddy_*",
           f"{sorted(names)}, types={[v.get('type') for v in volumes.values()]}",
           keep and names == {"timetrack_caddy_data", "timetrack_caddy_config"})

    ports = caddy.get("ports", [])
    published = sorted(str(p.get("published")) for p in ports)
    record("лендинг: порты Caddy", "80, 443, 443/udp сохранены",
           str(published), {"80", "443"} <= set(published) and len(ports) == 3)


def check_panel_stage() -> None:
    env = {HASH_ENV: "$2a$14$testonlytestonlyteston"}
    data, res = config([BASE, LANDING, PANEL], project="timetrack", env=env)
    if data is None:
        record("панель: docker compose config", "exit 0", res.stderr.strip()[:300], False)
        return
    record("панель: docker compose config", "exit 0", "exit 0", True)

    services = data.get("services", {})
    record("панель: состав сервисов", "{caddy}",
           str(sorted(services)), set(services) == {"caddy"})
    caddy = services.get("caddy", {})

    nets = set(caddy.get("networks", {}))
    record("панель: сети Caddy", "timetrack + ferrum_edge",
           str(sorted(nets)), nets == {"timetrack", "ferrum_edge"})
    record("панель: basic auth хеш в env", HASH_ENV,
           str(sorted(env_keys(caddy))), HASH_ENV in env_keys(caddy))
    record("панель: в env Caddy нет секретов приложения",
           "нет DATABASE_URL/IMAP_*/POSTGRES_*",
           str(sorted(env_keys(caddy))),
           not any(k.startswith(("IMAP_", "POSTGRES_")) or k == "DATABASE_URL"
                   for k in env_keys(caddy)))

    mounts = mount_targets(caddy)
    record("панель: фрагмент панели", "/etc/caddy/ferrum/ferrum-mail.caddy",
           str(sorted(mounts)), "/etc/caddy/ferrum/ferrum-mail.caddy" in mounts)
    record("панель: фрагмент лендинга сохранён",
           "/etc/caddy/ferrum/ferrum-landing.caddy",
           str(sorted(mounts)), "/etc/caddy/ferrum/ferrum-landing.caddy" in mounts)
    record("панель: статики лендинга нет", "/srv/ferrum-landing не монтируется",
           str(sorted(mounts)), "/srv/ferrum-landing" not in mounts)

    volumes = {t: mounts.get(t, {}) for t in ("/data", "/config")}
    names = set(volume_names(data, caddy).values())
    record("панель: тома /data и /config сохранены",
           "timetrack_caddy_data + timetrack_caddy_config",
           f"{sorted(names)}, types={[v.get('type') for v in volumes.values()]}",
           all(v.get("type") == "volume" for v in volumes.values())
           and names == {"timetrack_caddy_data", "timetrack_caddy_config"})

    caddyfile = mounts.get("/etc/caddy/Caddyfile", {})
    record("панель: действующий Caddyfile сохранён", "/etc/caddy/Caddyfile",
           str(caddyfile.get("target")), caddyfile.get("target") == "/etc/caddy/Caddyfile")
    record("панель: статика timetrack сохранена", "/srv/dev-timetrack",
           str(sorted(mounts)), "/srv/dev-timetrack" in mounts)

    ports = caddy.get("ports", [])
    record("панель: порты Caddy не изменились", "80, 443, 443/udp",
           str(sorted(str(p.get("published")) for p in ports)), len(ports) == 3)

    # Без хеша конфигурация обязана не собраться.
    res = compose([BASE, LANDING, PANEL], project="timetrack", env={},
                  extra=["config", "--format", "json"])
    text = (res.stdout + res.stderr)
    record("панель: без FERRUM_BASIC_AUTH_HASH", "exit != 0 с именем переменной",
           f"exit {res.returncode}: {'FERRUM_BASIC_AUTH_HASH' in text}",
           res.returncode != 0 and HASH_ENV in text)


def check_env_separation() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    app_file = RUNTIME / "app.env"
    pg_file = RUNTIME / "postgres.env"
    app_file.write_text("\n".join(f"{k}={v}" for k, v in APP_ENV.items()) + "\n", encoding="utf-8")
    pg_file.write_text("\n".join(f"{k}={v}" for k, v in PG_ENV.items()) + "\n", encoding="utf-8")

    env = {
        "FERRUM_APP_ENV_FILE": str(app_file),
        "FERRUM_POSTGRES_ENV_FILE": str(pg_file),
    }
    data, res = config([FERRUM], project="ferrum_deploy_check", env=env)
    if data is None:
        record("окружения: docker compose config", "exit 0", res.stderr.strip()[:300], False)
        return
    record("окружения: docker compose config", "exit 0", "exit 0", True)

    app = data["services"]["ferrum-app"]
    pg = data["services"]["postgres"]
    app_keys = env_keys(app)
    pg_keys = env_keys(pg)

    record("окружения: ferrum-app получает IMAP и DATABASE_URL",
           "DATABASE_URL + IMAP_*", str(sorted(app_keys)),
           {"DATABASE_URL", "IMAP_HOST", "IMAP_PORT", "IMAP_TLS", "IMAP_USER", "IMAP_PASS"}
           <= app_keys)
    record("окружения: ferrum-app не получает POSTGRES_*", "нет POSTGRES_*",
           str(sorted(k for k in app_keys if k.startswith("POSTGRES_")) or "нет"),
           not any(k.startswith("POSTGRES_") for k in app_keys))
    record("окружения: postgres получает только POSTGRES_*",
           "POSTGRES_USER/PASSWORD/DB", str(sorted(pg_keys)),
           pg_keys == set(PG_ENV))
    record("окружения: postgres не получает IMAP_*/DATABASE_URL", "нет",
           str(sorted(k for k in pg_keys if k.startswith("IMAP_") or k == "DATABASE_URL") or "нет"),
           not any(k.startswith("IMAP_") or k == "DATABASE_URL" for k in pg_keys))
    record("окружения: HTTP_BIND приложения", "0.0.0.0:3000",
           str(app.get("environment", {}).get("HTTP_BIND")),
           app.get("environment", {}).get("HTTP_BIND") == "0.0.0.0:3000")

    record("порты: ferrum-app не публикует хост", "ports пусто, expose 3000",
           f"ports={app.get('ports') or []}, expose={app.get('expose')}",
           not app.get("ports") and app.get("expose") == ["3000"])
    record("порты: postgres не публикует хост", "ports пусто",
           f"ports={pg.get('ports') or []}", not pg.get("ports"))

    record("сети: ferrum-app", "internal + edge",
           str(sorted(app.get("networks", {}))),
           set(app.get("networks", {})) == {"internal", "edge"})
    record("сети: postgres только internal", "internal",
           str(sorted(pg.get("networks", {}))),
           set(pg.get("networks", {})) == {"internal"})
    record("сети: имена и external", "ferrum_internal / ferrum_edge external",
           f"{data.get('networks', {}).get('internal', {}).get('name')} / "
           f"{data.get('networks', {}).get('edge', {}).get('external')}",
           data.get("networks", {}).get("internal", {}).get("name") == "ferrum_internal"
           and data.get("networks", {}).get("edge", {}).get("external") is True)

    landing = data["services"]["ferrum-landing"]
    lenv = landing.get("environment", {})
    record("лендинг: образ из landing/Dockerfile", "ferrum-landing:local",
           f"{landing.get('image')} context={landing.get('build', {}).get('context')}",
           landing.get("image") == "ferrum-landing:local"
           and landing.get("build", {}).get("context", "").replace("\\", "/").endswith("/landing"))
    record("лендинг: WAITLIST_DB_PATH", "/data/waitlist.sqlite",
           str(lenv.get("WAITLIST_DB_PATH")), lenv.get("WAITLIST_DB_PATH") == "/data/waitlist.sqlite")
    record("лендинг: без ключей Resend в compose", "нет RESEND_API_KEY/MAIL_FROM",
           str(sorted(lenv)), not ({"RESEND_API_KEY", "MAIL_FROM"} & set(lenv)))
    lmounts = mount_targets(landing)
    record("лендинг: постоянный том /data", "type=volume -> /data",
           str(lmounts.get("/data", {}).get("type")),
           lmounts.get("/data", {}).get("type") == "volume")
    record("лендинг: порт Node не публикуется", "ports пусто, expose 3000",
           f"ports={landing.get('ports') or []}, expose={landing.get('expose')}",
           not landing.get("ports") and landing.get("expose") == ["3000"])
    record("лендинг: сеть только edge", "edge",
           str(sorted(landing.get("networks", {}))),
           set(landing.get("networks", {})) == {"edge"})
    record("образ: ferrum-app:local из Dockerfile", "ferrum-app:local",
           str(app.get("image")), app.get("image") == "ferrum-app:local")
    record("БД: том PostgreSQL", "/var/lib/postgresql/data",
           str([v.get("target") for v in pg.get("volumes", [])]),
           any(v.get("target") == "/var/lib/postgresql/data" for v in pg.get("volumes", [])))

    example_app = env_file_keys(APP_EXAMPLE)
    example_pg = env_file_keys(PG_EXAMPLE)
    record("пример .env.app: без POSTGRES_*", "нет POSTGRES_*",
           str(sorted(example_app)),
           not any(k.startswith("POSTGRES_") for k in example_app))
    record("пример .env.postgres: только POSTGRES_*", "ровно три переменные",
           str(sorted(example_pg)), example_pg == set(PG_ENV))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    check_landing_stage()
    check_panel_stage()
    check_env_separation()
    passed = sum(1 for *_, ok in results if ok)
    total = len(results)
    print(f"\n{passed}/{total} checks passed", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
