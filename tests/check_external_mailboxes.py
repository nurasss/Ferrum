import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_ext_check"
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.ext.yml")
TEST_TARGET_DIR = os.path.join(WORKDIR, "target", "test-ext")
BIN_PATH = os.path.join(TEST_TARGET_DIR, "debug", "postern-w0.exe")
HTTP_PORT = 17300
BASE_URL = f"http://127.0.0.1:{HTTP_PORT}"
PG_BASE_URL = "postgres://postern:postern_dev_password@127.0.0.1:17432"
PG_URL = f"{PG_BASE_URL}/postern_w0"
# Default report paths are per mode on purpose: a plain local rehearsal must
# never overwrite the artefact of the real external run with three accounts.
# An explicit --report always takes precedence in both modes.
REPORT_PATH = os.path.join(WORKDIR, "tests", "external_check_report.json")
LOCAL_REHEARSAL_REPORT_PATH = os.path.join(
    WORKDIR, "tests", "local_rehearsal_check_report.json"
)

# Variables that must never be inherited accidentally from the operator's
# shell by the Ferrum child process. A profile may still set
# IMAP_TLS_SERVER_NAME / IMAP_TLS_CA_CERT *explicitly* (local rehearsal).
INHERITED_DROP_VARS = ("CAPACITY_BENCH", "IMAP_TLS_SERVER_NAME", "IMAP_TLS_CA_CERT")

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")

MODE_LOCAL_REHEARSAL = "local_rehearsal"
MODE_EXTERNAL = "external_profiles"
MODE_LABELS = {
    MODE_LOCAL_REHEARSAL: "локальная репетиция",
    MODE_EXTERNAL: "внешние профили",
}


class InputError(ValueError):
    """Invalid profile input. Maps to exit code 2 (before build/Docker/report)."""


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def mask_secrets(text: str, secrets) -> str:
    masked = strip_ansi(text)
    for sec in secrets or []:
        if sec:
            masked = masked.replace(str(sec), "[REDACTED]")
    return masked


def clean_reason(text: str, secrets) -> str:
    """One-line, ANSI-free, secret-free, length-capped reason for a report."""
    cleaned = " ".join(mask_secrets(text or "", secrets).split())
    if len(cleaned) > 500:
        cleaned = cleaned[:497].rstrip() + "..."
    return cleaned


def _ref(idx: int, raw) -> str:
    label = raw.get("label") if isinstance(raw, dict) else None
    if isinstance(label, str) and label.strip():
        return f"profiles[{idx}] (label={label.strip()!r})"
    return f"profiles[{idx}] (label=<missing>)"


def validate_profiles_data(data, source: str = "profiles") -> list[dict]:
    """Validate (and normalize) exactly 3 distinct mailbox profiles.

    This is the single loading/validation path used both by --profiles
    (after JSON decoding) and by --local-rehearsal (internal data).
    Raises InputError naming the profile and the field to fix. Passwords
    are never included in error messages; they are only resolved via
    pass_env at run time.
    """
    if not isinstance(data, list):
        raise InputError(
            f"{source}: field 'profiles': expected a list of exactly 3 profiles, "
            f"got {type(data).__name__}"
        )
    if len(data) != 3:
        raise InputError(
            f"{source}: field 'profiles': expected exactly 3 profiles, got {len(data)}"
        )

    seen_labels: dict[str, int] = {}
    seen_mailboxes: dict[tuple[str, int, str], int] = {}
    normalized: list[dict] = []

    for idx, raw in enumerate(data):
        ref = _ref(idx, raw)
        if not isinstance(raw, dict):
            raise InputError(f"{ref} field 'profile': expected an object, got {type(raw).__name__}")

        # Literal password is rejected before anything that could echo it.
        if "pass" in raw:
            raise InputError(
                f"{ref} field 'pass': literal password field is not allowed; "
                "use 'pass_env' naming an environment variable (the value is not shown)"
            )

        label_raw = raw.get("label")
        if not isinstance(label_raw, str) or not label_raw.strip():
            raise InputError(f"{ref} field 'label': required non-empty string")
        label = label_raw.strip()
        if label in seen_labels:
            raise InputError(
                f"{ref} field 'label': duplicate label {label!r} "
                f"(also used by profiles[{seen_labels[label]}]); labels must be unique"
            )
        seen_labels[label] = idx

        host_raw = raw.get("host")
        if not isinstance(host_raw, str) or not host_raw.strip():
            raise InputError(f"{ref} field 'host': required non-empty string")
        host = host_raw.strip()

        port_raw = raw.get("port", 993)
        if isinstance(port_raw, bool):
            raise InputError(f"{ref} field 'port': expected integer 1..65535, got {port_raw!r}")
        if isinstance(port_raw, int):
            port = port_raw
        elif isinstance(port_raw, str) and port_raw.strip().isdigit():
            port = int(port_raw.strip())
        else:
            raise InputError(f"{ref} field 'port': expected integer 1..65535, got {port_raw!r}")
        if not 1 <= port <= 65535:
            raise InputError(f"{ref} field 'port': expected integer 1..65535, got {port}")

        tls_raw = raw.get("tls", True)
        if isinstance(tls_raw, bool):
            tls = "true" if tls_raw else "false"
        elif isinstance(tls_raw, str) and tls_raw.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            tls = "true" if tls_raw.strip().lower() in ("true", "1", "yes") else "false"
        else:
            raise InputError(f"{ref} field 'tls': expected true/false, got {tls_raw!r}")

        # Login: literal 'user' or 'user_env'. user_env takes precedence if both.
        user = None
        user_field = "user"
        if "user" in raw and raw.get("user") is not None:
            if not isinstance(raw.get("user"), str) or not raw.get("user").strip():
                raise InputError(f"{ref} field 'user': expected non-empty string")
        if raw.get("user_env") is not None:
            user_env = raw.get("user_env")
            if not isinstance(user_env, str) or not user_env.strip():
                raise InputError(f"{ref} field 'user_env': expected non-empty string naming an environment variable")
            user_env = user_env.strip()
            resolved = os.environ.get(user_env)
            if resolved is None or resolved == "":
                raise InputError(
                    f"{ref} field 'user_env': environment variable '{user_env}' is not set or is empty"
                )
            user = resolved.strip()
            user_field = "user_env"
        elif raw.get("user") is not None:
            user = raw.get("user").strip()
            user_field = "user"
        else:
            raise InputError(f"{ref} field 'user': required 'user' or 'user_env'")

        pass_env = raw.get("pass_env")
        if not isinstance(pass_env, str) or not pass_env.strip():
            raise InputError(
                f"{ref} field 'pass_env': required non-empty string naming an environment variable; "
                "literal 'pass' is not allowed"
            )
        pass_env = pass_env.strip()
        password = os.environ.get(pass_env)
        if password is None or password == "":
            raise InputError(
                f"{ref} field 'pass_env': environment variable '{pass_env}' is not set or is empty"
            )

        tls_server_name = raw.get("tls_server_name")
        if tls_server_name is not None:
            if not isinstance(tls_server_name, str) or not tls_server_name.strip():
                raise InputError(f"{ref} field 'tls_server_name': expected non-empty string")
            tls_server_name = tls_server_name.strip()
        tls_ca_cert = raw.get("tls_ca_cert")
        if tls_ca_cert is not None:
            if not isinstance(tls_ca_cert, str) or not tls_ca_cert.strip():
                raise InputError(f"{ref} field 'tls_ca_cert': expected non-empty string")
            tls_ca_cert = tls_ca_cert.strip()

        # Three profiles must be three different mailboxes. Same host+port
        # with different logins (same provider) is fine; same login is not.
        mailbox_key = (host.lower(), port, user)
        if mailbox_key in seen_mailboxes:
            other_idx = seen_mailboxes[mailbox_key]
            other_label = normalized[other_idx]["label"]
            raise InputError(
                f"{ref} field '{user_field}': duplicate mailbox {host}:{port} user '{user}' "
                f"(also used by profiles[{other_idx}] label={other_label!r}); "
                "the three profiles must be three different mailboxes"
            )
        seen_mailboxes[mailbox_key] = idx

        profile = {
            "label": label,
            "host": host,
            "port": port,
            "tls": tls,
            "user": user,
            "pass_env": pass_env,
        }
        if tls_server_name:
            profile["tls_server_name"] = tls_server_name
        if tls_ca_cert:
            profile["tls_ca_cert"] = tls_ca_cert
        normalized.append(profile)

    return normalized


def load_profiles_file(path: str) -> list[dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as exc:
        raise InputError(
            f"profiles file '{path}': field 'profiles': cannot read file: {exc.strerror or exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise InputError(
            f"profiles file '{path}': field 'profiles': invalid JSON: {exc.msg} "
            f"at line {exc.lineno} column {exc.colno}"
        ) from exc
    return validate_profiles_data(data, source=f"profiles file '{path}'")


def _env_key_norm(name: str) -> str:
    return name.upper() if os.name == "nt" else name


def profile_db_name(profile_index: int) -> str:
    if profile_index < 1:
        raise ValueError(f"profile_index must be >= 1, got {profile_index}")
    return f"postern_ext_{profile_index}"


def profile_database_url(profile_index: int) -> str:
    return f"{PG_BASE_URL}/{profile_db_name(profile_index)}"


def build_child_env(
    profile: dict,
    password: str,
    pass_env_names=(),
    database_url: str | None = None,
) -> dict[str, str]:
    """Environment for one Ferrum run: only this profile's settings.

    CAPACITY_BENCH / IMAP_TLS_SERVER_NAME / IMAP_TLS_CA_CERT inherited from
    the parent shell are dropped; explicit per-profile
    tls_server_name / tls_ca_cert fields are honoured. Every source
    pass_env variable of the whole profile set (all three passwords) is
    also dropped using platform env-key comparison rules: the child
    receives only the active mailbox's password as IMAP_PASS, never the
    names or values of the other profiles' secrets.
    """
    env = os.environ.copy()
    inherited_norms = {_env_key_norm(n) for n in INHERITED_DROP_VARS}
    drop_norms = {_env_key_norm(str(n)) for n in (pass_env_names or ()) if n}
    if profile.get("pass_env"):
        drop_norms.add(_env_key_norm(str(profile["pass_env"])))
    all_drop = inherited_norms | drop_norms
    for key in [k for k in env if _env_key_norm(k) in all_drop]:
        env.pop(key, None)
    env.update(
        {
            "DATABASE_URL": database_url or PG_URL,
            "IMAP_HOST": profile["host"],
            "IMAP_PORT": str(profile.get("port", 993)),
            "IMAP_TLS": str(profile.get("tls", "true")),
            "IMAP_USER": profile.get("user", ""),
            "IMAP_PASS": password,
            "HTTP_BIND": f"127.0.0.1:{HTTP_PORT}",
            "RUST_LOG": "postern_w0=info,sqlx=warn",
            "NO_COLOR": "1",
        }
    )
    if profile.get("tls_server_name"):
        env["IMAP_TLS_SERVER_NAME"] = profile["tls_server_name"]
    if profile.get("tls_ca_cert"):
        env["IMAP_TLS_CA_CERT"] = profile["tls_ca_cert"]
    return env


def write_report_atomic(path: str, payload: dict) -> None:
    path_abs = os.path.abspath(path)
    directory = os.path.dirname(path_abs) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".report-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path_abs)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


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
    wait_port_free("127.0.0.1", HTTP_PORT, timeout=5.0)


def compose_cmd(env_extra: dict[str, str], *args: str, check: bool = True):
    env = os.environ.copy()
    env.update(env_extra)
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args]
    return subprocess.run(cmd, cwd=WORKDIR, env=env, capture_output=True, check=check)


def wait_for_postgres(env_extra: dict[str, str], timeout: float = 60.0):
    # pg_isready alone is not enough on a fresh volume: the temporary
    # initdb server answers, then stops and the real server starts.
    # Require a real query to succeed before launching Ferrum.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose_cmd(
            env_extra,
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
        if res.returncode == 0 and res.stdout.decode("utf-8", errors="replace").strip() == "1":
            return
        time.sleep(0.5)
    raise RuntimeError("Isolated PostgreSQL did not become ready")


def generate_temp_certs(certs_dir: str):
    script = """
set -e
openssl req -x509 -newkey rsa:2048 -nodes -days 2 \\
  -keyout /certs/ca.key -out /certs/ca.crt \\
  -subj "/CN=Ferrum Rehearsal CA"

cat >/certs/server.ext <<'EOF'
subjectAltName=DNS:imap.ferrum.test,IP:127.0.0.1
extendedKeyUsage=serverAuth
EOF

openssl req -newkey rsa:2048 -nodes \\
  -keyout /certs/server.key -out /certs/server.csr \\
  -subj "/CN=imap.ferrum.test"

openssl x509 -req -in /certs/server.csr -CA /certs/ca.crt -CAkey /certs/ca.key \\
  -CAcreateserial -out /certs/server.crt -days 2 -extfile /certs/server.ext

chmod 644 /certs/ca.crt /certs/server.crt /certs/server.key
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


def build_binary() -> float:
    t0 = time.monotonic()
    subprocess.run(
        ["cargo", "build", "--target-dir", TEST_TARGET_DIR],
        cwd=WORKDIR,
        check=True,
    )
    return time.monotonic() - t0


def prepare_profile_database(compose_env: dict[str, str], db_name: str) -> None:
    if not re.fullmatch(r"postern_ext_[0-9]+", db_name):
        raise ValueError(f"unsafe temporary database name: {db_name!r}")
    compose_cmd(
        compose_env,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postern",
        "-d",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        f"DROP DATABASE IF EXISTS {db_name};",
    )
    compose_cmd(
        compose_env,
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postern",
        "-d",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        f"CREATE DATABASE {db_name};",
    )


def run_profile_check(
    profile: dict,
    timeout_sec: float = 20.0,
    pass_env_names=(),
    database_url: str | None = None,
) -> dict:
    label = profile["label"]
    pass_env = profile.get("pass_env", "")
    password = os.environ.get(pass_env, "") if pass_env else ""
    secrets = [password]

    if not password:
        return {
            "label": label,
            "last_stage": "input",
            "status": "failed",
            "time_to_idle_sec": None,
            "reason": clean_reason(f"field 'pass_env': environment variable '{pass_env}' is not set or is empty", secrets),
        }

    env = build_child_env(
        profile,
        password,
        pass_env_names=pass_env_names,
        database_url=database_url,
    )

    t0 = time.monotonic()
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

    threading.Thread(target=reader, daemon=True).start()

    last_stage = "process_start"
    reason = ""
    time_to_idle = None

    try:
        deadline = t0 + timeout_sec
        while time.monotonic() < deadline:
            rc = proc.poll()
            if rc is not None:
                time.sleep(0.05)
                tail = " | ".join(ln.strip() for ln in log_lines[-5:])
                reason = f"exited with code {rc}: {tail}"
                break

            try:
                with urllib.request.urlopen(f"{BASE_URL}/api/v1/messages", timeout=0.5) as resp:
                    if resp.status == 200 and last_stage == "process_start":
                        last_stage = "http_ready"
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and last_stage == "process_start":
                    last_stage = "http_ready"
            except Exception:
                pass

            joined = "".join(log_lines)
            if "IMAP connected to INBOX" in joined and last_stage in ("process_start", "http_ready"):
                last_stage = "imap_connected"

            if "IMAP entered IDLE for INBOX" in joined:
                last_stage = "idle"
                time_to_idle = round(time.monotonic() - t0, 2)
                reason = "OK"
                break

            for ln in log_lines:
                if "IMAP worker error:" in ln:
                    reason = ln.strip()
                    break
            if reason and last_stage != "idle":
                break

            time.sleep(0.1)

        if not reason and last_stage != "idle":
            reason = f"timeout after {timeout_sec:.0f}s at stage={last_stage}"
    finally:
        stop_proc_tree(proc)

    return {
        "label": label,
        "last_stage": last_stage,
        "status": "ok" if last_stage == "idle" else "failed",
        "time_to_idle_sec": time_to_idle,
        "reason": clean_reason(reason, secrets) if last_stage != "idle" else "OK",
    }


def _print_summary(results: list[dict], report_path: str) -> None:
    print("\n--- 3-Profile Check Summary ---")
    for r in results:
        print(
            f"label={r['label']} | status={r['status']} | last_stage={r['last_stage']} "
            f"| time_to_idle={r['time_to_idle_sec']}s | reason={r['reason']}"
        )
    print(f"Report saved to {report_path}")


def default_report_path(mode: str) -> str:
    """Report path used when the operator did not pass --report."""
    if mode == MODE_EXTERNAL:
        return REPORT_PATH
    if mode == MODE_LOCAL_REHEARSAL:
        return LOCAL_REHEARSAL_REPORT_PATH
    raise ValueError(f"unknown mode: {mode!r}")


def _finish(results: list[dict], mode: str, report_path: str) -> int:
    exit_code = 0 if len(results) == 3 and all(r["status"] == "ok" for r in results) else 1
    payload = {
        "mode": mode,
        "mode_label": MODE_LABELS[mode],
        "exit_code": exit_code,
        "profiles": results,
    }
    write_report_atomic(report_path, payload)
    _print_summary(results, report_path)
    return exit_code


def _run_profiles(profiles: list[dict], compose_env: dict[str, str], services: list[str]) -> list[dict]:
    results: list[dict] = []
    compose_cmd(compose_env, "down", "-v", check=False)
    try:
        compose_cmd(compose_env, "up", "-d", *services)
        wait_for_postgres(compose_env)
        if "dovecot" in services:
            time.sleep(1.5)
        all_pass_env_names = [prof.get("pass_env", "") for prof in profiles]
        for idx, prof in enumerate(profiles, start=1):
            # One mailbox failing must not prevent checking the others.
            try:
                db_name = profile_db_name(idx)
                prepare_profile_database(compose_env, db_name)
                db_url = profile_database_url(idx)
                results.append(
                    run_profile_check(
                        prof,
                        pass_env_names=all_pass_env_names,
                        database_url=db_url,
                    )
                )
            except Exception as exc:  # per-profile isolation
                secrets = [os.environ.get(prof.get("pass_env", ""), "")]
                results.append(
                    {
                        "label": prof.get("label", "<unknown>"),
                        "last_stage": "process_start",
                        "status": "failed",
                        "time_to_idle_sec": None,
                        "reason": clean_reason(f"{type(exc).__name__}: {exc}", secrets),
                    }
                )
    finally:
        compose_cmd(compose_env, "down", "-v", check=False)
    return results


def _run_local_rehearsal(report_path: str) -> int:
    tmp_dir_obj = tempfile.TemporaryDirectory(prefix="ferrum_ext_rehearsal_")
    env_keys = [
        "FERRUM_REHEARSAL_PASS_1",
        "FERRUM_REHEARSAL_PASS_2_WRONG",
        "FERRUM_REHEARSAL_PASS_3",
    ]
    try:
        tmp_dir = tmp_dir_obj.name
        certs_dir = os.path.join(tmp_dir, "certs")
        ca_crt = os.path.join(certs_dir, "ca.crt")
        users_file = os.path.join(tmp_dir, "users")
        synth_pw1 = "synth-pass-one-111"
        synth_pw2 = "synth-pass-two-222"
        synth_pw2_wrong = "synth-pass-WRONG-999"
        synth_pw3 = "synth-pass-three-333"

        os.environ["FERRUM_REHEARSAL_PASS_1"] = synth_pw1
        os.environ["FERRUM_REHEARSAL_PASS_2_WRONG"] = synth_pw2_wrong
        os.environ["FERRUM_REHEARSAL_PASS_3"] = synth_pw3

        profiles_data = [
            {
                "label": "local-tls-valid-1",
                "host": "127.0.0.1",
                "port": 12993,
                "tls": True,
                "tls_server_name": "imap.ferrum.test",
                "tls_ca_cert": ca_crt,
                "user": "synth1@ferrum.test",
                "pass_env": "FERRUM_REHEARSAL_PASS_1",
            },
            {
                "label": "local-tls-bad-auth-2",
                "host": "127.0.0.1",
                "port": 12993,
                "tls": True,
                "tls_server_name": "imap.ferrum.test",
                "tls_ca_cert": ca_crt,
                "user": "synth2@ferrum.test",
                "pass_env": "FERRUM_REHEARSAL_PASS_2_WRONG",
            },
            {
                "label": "local-tls-valid-3",
                "host": "127.0.0.1",
                "port": 12993,
                "tls": True,
                "tls_server_name": "imap.ferrum.test",
                "tls_ca_cert": ca_crt,
                "user": "synth3@ferrum.test",
                "pass_env": "FERRUM_REHEARSAL_PASS_3",
            },
        ]
        # Same validation path as --profiles, and before build/Docker/report.
        try:
            profiles = validate_profiles_data(profiles_data, source="--local-rehearsal profiles")
        except InputError as exc:
            print(f"input error: {exc}", file=sys.stderr)
            return 2

        os.makedirs(certs_dir, exist_ok=True)
        with open(users_file, "w", encoding="utf-8") as uf:
            uf.write(f"synth1@ferrum.test:{{PLAIN}}{synth_pw1}\n")
            uf.write(f"synth2@ferrum.test:{{PLAIN}}{synth_pw2}\n")
            uf.write(f"synth3@ferrum.test:{{PLAIN}}{synth_pw3}\n")

        build_sec = build_binary()
        print(f"[Build] target-dir={TEST_TARGET_DIR} finished in {build_sec:.2f}s")
        generate_temp_certs(certs_dir)

        compose_env = {"TLS_CERTS_DIR": certs_dir, "EXT_USERS_FILE": users_file}
        results = _run_profiles(profiles, compose_env, ["postgres", "dovecot"])
        return _finish(results, MODE_LOCAL_REHEARSAL, report_path)
    finally:
        for key in env_keys:
            os.environ.pop(key, None)
        tmp_dir_obj.cleanup()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Check 3 IMAP mailbox profiles sequentially.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Default report paths (an explicit --report overrides either):\n"
            f"  --profiles         -> {REPORT_PATH}\n"
            f"  --local-rehearsal  -> {LOCAL_REHEARSAL_REPORT_PATH}\n"
            "The local rehearsal therefore never overwrites the external report."
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--local-rehearsal",
        action="store_true",
        help="Run local TLS rehearsal with 3 synthetic profiles (valid, wrong-pass, valid).",
    )
    group.add_argument(
        "--profiles",
        help="Path to JSON file describing exactly 3 mailbox profiles (secrets via pass_env).",
    )
    parser.add_argument(
        "--report",
        help=(
            "Explicit report path; wins in both modes. Defaults: "
            f"--profiles -> {REPORT_PATH}; "
            f"--local-rehearsal -> {LOCAL_REHEARSAL_REPORT_PATH}. "
            "The report is written atomically only after a completed check."
        ),
    )
    args = parser.parse_args(argv)
    mode = MODE_LOCAL_REHEARSAL if args.local_rehearsal else MODE_EXTERNAL
    report_path = args.report or default_report_path(mode)

    if args.local_rehearsal:
        return _run_local_rehearsal(report_path)

    # Validate everything before build, Docker, network or report writes.
    try:
        profiles = load_profiles_file(args.profiles)
    except InputError as exc:
        print(f"input error: {exc}", file=sys.stderr)
        return 2

    build_sec = build_binary()
    print(f"[Build] target-dir={TEST_TARGET_DIR} finished in {build_sec:.2f}s")

    compose_env = {
        "TLS_CERTS_DIR": os.path.join(WORKDIR, "docker", "dovecot"),
        "EXT_USERS_FILE": os.path.join(WORKDIR, "docker", "dovecot", "users"),
    }
    results = _run_profiles(profiles, compose_env, ["postgres"])
    return _finish(results, MODE_EXTERNAL, report_path)


if __name__ == "__main__":
    sys.exit(main())
