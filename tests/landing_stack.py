"""Тестовый стенд настоящего лендинга Ferrum за Caddy (проект ferrum_landing_accept).

    python tests/landing_stack.py up         # собрать образ, поднять ferrum-landing + Caddy
    python tests/landing_stack.py row        # строки waitlist из SQLite на томе /data
    python tests/landing_stack.py recreate   # пересоздать только ferrum-landing (тот же том)
    python tests/landing_stack.py routes     # главная, /login, /api/v1/*, порты
    python tests/landing_stack.py down       # удалить стенд вместе с томами

Хост стенда — ferrum.localhost (в фрагменте заменено только имя сайта;
редирект /login остаётся на https://mail.ferrum.nuras.space/). Ключа Resend нет.
"""

import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent.parent
DEPLOY = WORKDIR / "deploy" / "caddy"
FERRUM = DEPLOY / "ferrum.compose.yml"
OVERRIDE = WORKDIR / "tests" / "compose" / "landing-stack.override.yml"
STAND = WORKDIR / "tests" / "preview" / "runtime-landing"
PROJECT = "ferrum_landing_accept"
HOST = "ferrum.localhost"
PORT = 19443
CA = STAND / "ca.crt"
LANDING = "ferrum-landing-accept"
CADDY = "ferrum-landing-accept-caddy"


def run(cmd, check=True, **kw):
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", **kw)
    if check and res.returncode != 0:
        sys.exit(f"{' '.join(cmd)}\n{res.stdout}\n{res.stderr}")
    return res


def compose(*args, check=True):
    env = os.environ.copy()
    env.update({
        "LANDING_STAND_DIR": str(STAND),
        "FERRUM_APP_ENV_FILE": str(STAND / "dummy.env"),
        "FERRUM_POSTGRES_ENV_FILE": str(STAND / "dummy.env"),
    })
    cmd = ["docker", "compose", "-p", PROJECT, "--project-directory", str(DEPLOY),
           "-f", str(FERRUM), "-f", str(OVERRIDE), *args]
    return run(cmd, check=check, env=env)


def cid():
    return run(["docker", "inspect", LANDING, "--format", "{{.Id}}"]).stdout.strip()


def prepare():
    (STAND / "ferrum").mkdir(parents=True, exist_ok=True)
    (STAND / "dummy.env").write_text("X=1\n", encoding="utf-8")
    frag = (DEPLOY / "ferrum-landing.caddy").read_text(encoding="utf-8")
    assert "\nferrum.nuras.space {" in frag
    frag = frag.replace("\nferrum.nuras.space {", f"\n{HOST} {{", 1)
    (STAND / "ferrum" / "ferrum-landing.caddy").write_text(frag, encoding="utf-8")
    (STAND / "Caddyfile").write_text(
        "{\n\tlocal_certs\n\tskip_install_trust\n"
        f"\thttps_port {PORT}\n\thttp_port 19080\n\tadmin localhost:2019\n}}\n\n"
        "import /etc/caddy/ferrum/ferrum-landing.caddy\n", encoding="utf-8")


def fetch_ca():
    import time
    for _ in range(100):
        r = run(["docker", "exec", CADDY, "cat",
                 "/data/caddy/pki/authorities/local/root.crt"], check=False)
        if r.returncode == 0 and "BEGIN CERT" in r.stdout:
            CA.write_text(r.stdout, encoding="utf-8")
            return
        time.sleep(0.3)
    sys.exit("нет корневого сертификата Caddy")


def request(method, path, body=None):
    ctx = ssl.create_default_context(cafile=str(CA))
    raw = socket.create_connection(("127.0.0.1", PORT), timeout=10)
    sock = ctx.wrap_socket(raw, server_hostname=HOST)
    conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
    conn.sock = sock
    headers = {"Host": f"{HOST}:{PORT}", "Connection": "close"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    out = (resp.status, resp.getheader("Location"), data)
    conn.close()
    return out


def cmd_up():
    prepare()
    compose("up", "-d", "--build", "--no-deps", "ferrum-landing", "caddy")
    fetch_ca()
    import time
    for _ in range(60):
        try:
            if request("GET", "/")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(1)
    print("container:", cid())
    print(f"https://{HOST}:{PORT}/")


QUERY = ("const {DatabaseSync}=require('node:sqlite');"
         "const d=new DatabaseSync('/data/waitlist.sqlite',{readOnly:true});"
         "const rows=d.prepare(\"select email,providers,created,datetime(created/1000,'unixepoch') as created_utc,confirmed from applications order by created\").all();"
         "console.log(JSON.stringify(rows,null,1));console.log('rows='+rows.length)")


def cmd_row():
    print(run(["docker", "exec", LANDING, "node", "-e", QUERY]).stdout)


def cmd_recreate():
    before = cid()
    compose("up", "-d", "--no-deps", "--force-recreate", "ferrum-landing")
    import time
    time.sleep(4)
    print("before:", before)
    print("after: ", cid())
    print("changed:", before != cid())


def cmd_routes():
    for path in ("/", "/login", "/api/v1/messages", "/api/v1/events"):
        status, loc, body = request("GET", path)
        print(f"GET {path} -> {status} Location={loc} bytes={len(body)}")
    status, _, _ = request("POST", "/api/v1/messages", "{}")
    print(f"POST /api/v1/messages -> {status}")
    ports = run(["docker", "port", LANDING], check=False).stdout.strip()
    print("published ports of ferrum-landing:", ports or "none")
    print(run(["docker", "inspect", LANDING, "--format",
               "env={{range .Config.Env}}{{println .}}{{end}}"]).stdout)


def cmd_down():
    compose("down", "-v", "--remove-orphans", check=False)
    shutil.rmtree(STAND, ignore_errors=True)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    globals()["cmd_" + (sys.argv[1] if len(sys.argv) > 1 else "up")]()
