#!/usr/bin/env python3
"""Isolated local Docker verification of deploy/caddy/waitlist_backup.py.

Uses its own Compose project and unique container/volume/port names so it never
collides with ferrum_landing_accept.

Tests:
  1. Empty /data before SQLite exists -> backup exits 3 with clear message.
  2. Lead A -> standard `backup` command -> integrity_check=ok, SHA-256 & size recorded,
     live HTTP check during/around backup().
  3. Write error via standard `backup` command (read-only target) -> non-zero exit,
     previous backup SHA-256 preserved, zero temp files left on host or in container.
  4. `restore` into an existing volume with a sentinel control file -> exits 4 before
     any write, control file content unchanged.
  5. Lead B -> standard `restore` into a new volume -> second instance started ->
     integrity_check=ok, A present with original providers & created, B absent,
     original instance still has both A and B.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

WORKDIR = Path(__file__).resolve().parent.parent
BACKUP_SCRIPT = WORKDIR / "deploy" / "caddy" / "waitlist_backup.py"
LANDING_COMPOSE = WORKDIR / "deploy" / "caddy" / "ferrum-landing.compose.yml"


def run_cmd(cmd: list[str], check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        cmd,
        cwd=str(WORKDIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {' '.join(cmd)}\n{res.stdout}\n{res.stderr}")
    return res


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def query_waitlist_rows(container: str) -> tuple[str, str, list[dict]]:
    node_script = (
        "const { DatabaseSync } = require('node:sqlite');\n"
        "const db = new DatabaseSync(process.env.WAITLIST_DB_PATH || '/data/waitlist.sqlite', { readOnly: true });\n"
        "const ic = db.prepare('PRAGMA integrity_check').get().integrity_check;\n"
        "const jm = db.prepare('PRAGMA journal_mode').get().journal_mode;\n"
        "const rows = db.prepare('SELECT email, providers, created, confirmed FROM applications ORDER BY created ASC').all();\n"
        "db.close();\n"
        "console.log(JSON.stringify({ integrity_check: ic, journal_mode: jm, rows }));\n"
    )
    res = run_cmd(["docker", "exec", container, "node", "-e", node_script])
    data = json.loads(res.stdout.strip().splitlines()[-1])
    return (data["integrity_check"], data["journal_mode"], data["rows"])


def http_req(port: int, method: str, path: str, body: str | None = None) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Connection": "close"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return (resp.status, raw)


def wait_http_ok(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            st, body = http_req(port, "GET", "/")
            if st == 200 and "Ferrum" in body:
                return
        except Exception:
            time.sleep(0.2)
    raise TimeoutError(f"Landing on 127.0.0.1:{port} did not become ready")


def main() -> int:
    uid = f"{int(time.time())}_{os.getpid()}"
    project = f"ferrum_bk_{uid}"
    net_name = f"ferrum_bk_net_{uid}"
    orig_container = f"ferrum-bk-orig-{uid}"
    orig_port = 19456
    restore_container = f"ferrum-bk-rest-{uid}"
    restore_port = 19457
    restore_vol = f"ferrum_bk_rest_vol_{uid}"
    existing_vol = f"ferrum_bk_exist_vol_{uid}"
    image = "ferrum-landing:local"

    email_a = f"backup-a-{uid}@example.invalid"
    email_b = f"backup-b-{uid}@example.invalid"

    tmp_dir_obj = tempfile.TemporaryDirectory(prefix="ferrum_bk_test_")
    tmp_dir = Path(tmp_dir_obj.name)
    override_yml = tmp_dir / "override.yml"
    override_yml.write_text(
        f"""services:
  ferrum-landing:
    image: {image}
    container_name: {orig_container}
    ports:
      - "127.0.0.1:{orig_port}:3000"
networks:
  edge:
    name: {net_name}
    external: true
""",
        encoding="utf-8",
    )

    def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return run_cmd(
            ["docker", "compose", "-p", project, "-f", str(LANDING_COMPOSE), "-f", str(override_yml), *args],
            check=check,
        )

    backup_path = tmp_dir / "waitlist-backup.sqlite"

    try:
        print(f"[0] Starting isolated project={project}, container={orig_container} ...")
        run_cmd(["docker", "network", "create", net_name])
        compose("up", "-d", "--no-build")
        wait_http_ok(orig_port)

        # 1. Empty /data before any API call
        res_empty = run_cmd(
            [sys.executable, str(BACKUP_SCRIPT), "backup", "--container", orig_container, "--dest", str(backup_path)],
            check=False,
        )
        print(f"[1. Empty /data] rc={res_empty.returncode}, stderr={res_empty.stderr.strip()!r}")
        assert res_empty.returncode == 3 and not backup_path.exists()

        # 2. Lead A + backup via waitlist_backup.py + concurrent HTTP probe
        st_a, _ = http_req(
            orig_port,
            "POST",
            "/api/waitlist",
            json.dumps({"email": email_a, "providers": ["Яндекс Почта"]}),
        )
        assert st_a == 200

        http_during_results: list[tuple[float, int]] = []
        stop_probe = threading.Event()

        def _probe_loop() -> None:
            while not stop_probe.is_set():
                try:
                    t_req = time.monotonic()
                    st_p, _ = http_req(orig_port, "GET", "/")
                    http_during_results.append((t_req, st_p))
                except Exception:
                    pass

        probe_thread = threading.Thread(target=_probe_loop, daemon=True)
        probe_thread.start()
        t_bk_start = time.monotonic()
        res_bk = run_cmd(
            [sys.executable, str(BACKUP_SCRIPT), "backup", "--container", orig_container, "--dest", str(backup_path)],
            check=False,
        )
        t_bk_end = time.monotonic()
        stop_probe.set()
        probe_thread.join(timeout=2.0)

        assert res_bk.returncode == 0, f"Backup failed: {res_bk.stdout}\n{res_bk.stderr}"
        between = [st for (t, st) in http_during_results if t_bk_start <= t <= t_bk_end]
        backup_size = backup_path.stat().st_size
        backup_hash = sha256_file(backup_path)
        ic_orig, jm_orig, rows_a = query_waitlist_rows(orig_container)
        row_a = next(r for r in rows_a if r["email"] == email_a)
        print(
            f"[2. Backup #1] rc=0, duration={(t_bk_end - t_bk_start):.3f}s, "
            f"http_requests_between_start_and_end={len(between)} (statuses={set(between)}), "
            f"size={backup_size} bytes, sha256={backup_hash[:12]}..., ic={ic_orig}, jm={jm_orig}, lead_A={row_a}"
        )
        assert ic_orig == "ok" and jm_orig.lower() == "wal"

        # 3. Write error via standard backup command (read-only destination preserves existing SHA-256 & cleans temps)
        os.chmod(backup_path, 0o444)
        res_err = run_cmd(
            [sys.executable, str(BACKUP_SCRIPT), "backup", "--container", orig_container, "--dest", str(backup_path)],
            check=False,
        )
        os.chmod(backup_path, 0o600)
        assert res_err.returncode != 0, "Expected write error on read-only destination"
        assert sha256_file(backup_path) == backup_hash
        host_temps = [p.name for p in tmp_dir.iterdir() if p.name.endswith(".tmp")]
        ctr_temps = run_cmd(
            ["docker", "exec", orig_container, "sh", "-c", "ls /tmp/waitlist-backup-* 2>/dev/null || true"]
        ).stdout.strip()
        assert host_temps == [] and ctr_temps == "", f"Temp files leaked: host={host_temps}, ctr={ctr_temps!r}"
        print(f"[3. Write-error safety] rc={res_err.returncode}, sha256_preserved={backup_hash[:12]}..., host_temps=0, ctr_temps=0")

        # 4. Restore into existing volume must abort before writing & preserve control file
        run_cmd(["docker", "volume", "create", existing_vol])
        sentinel = f"CONTROL_SENTINEL_{uid}"
        run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{existing_vol}:/data",
                "--entrypoint",
                "sh",
                image,
                "-c",
                f"printf '%s' '{sentinel}' > /data/control.txt",
            ]
        )
        before_ctrl = run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{existing_vol}:/data:ro",
                "--entrypoint",
                "cat",
                image,
                "/data/control.txt",
            ]
        ).stdout
        res_exist = run_cmd(
            [
                sys.executable,
                str(BACKUP_SCRIPT),
                "restore",
                "--backup",
                str(backup_path),
                "--volume",
                existing_vol,
                "--image",
                image,
            ],
            check=False,
        )
        after_ctrl = run_cmd(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{existing_vol}:/data:ro",
                "--entrypoint",
                "cat",
                image,
                "/data/control.txt",
            ]
        ).stdout
        assert res_exist.returncode == 4, f"Expected rc=4 for existing volume, got {res_exist.returncode}"
        assert before_ctrl == sentinel and after_ctrl == sentinel
        print(f"[4. Existing volume guard] rc={res_exist.returncode}, control_file_unchanged={after_ctrl!r}")

        # 5. Lead B -> restore backup #1 into new volume -> start second instance
        st_b, _ = http_req(
            orig_port,
            "POST",
            "/api/waitlist",
            json.dumps({"email": email_b, "providers": ["Gmail"]}),
        )
        assert st_b == 200

        res_rs = run_cmd(
            [
                sys.executable,
                str(BACKUP_SCRIPT),
                "restore",
                "--backup",
                str(backup_path),
                "--volume",
                restore_vol,
                "--image",
                image,
            ]
        )
        assert res_rs.returncode == 0

        run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                restore_container,
                "-p",
                f"127.0.0.1:{restore_port}:3000",
                "-e",
                "PORT=3000",
                "-e",
                "WAITLIST_DB_PATH=/data/waitlist.sqlite",
                "-v",
                f"{restore_vol}:/data",
                image,
            ]
        )
        wait_http_ok(restore_port)

        ic_rest, jm_rest, rows_rest = query_waitlist_rows(restore_container)
        emails_rest = [r["email"] for r in rows_rest]
        assert ic_rest == "ok" and email_a in emails_rest and email_b not in emails_rest
        row_a_rest = next(r for r in rows_rest if r["email"] == email_a)
        assert row_a_rest["providers"] == row_a["providers"]
        assert row_a_rest["created"] == row_a["created"]

        ic_orig_end, jm_orig_end, rows_orig_end = query_waitlist_rows(orig_container)
        emails_orig_end = [r["email"] for r in rows_orig_end]
        assert ic_orig_end == "ok" and email_a in emails_orig_end and email_b in emails_orig_end

        print(f"[5. Restored instance] ic={ic_rest}, jm={jm_rest}, rows={rows_rest}")
        print(f"[5. Original instance] ic={ic_orig_end}, jm={jm_orig_end}, emails={emails_orig_end}")
        print("\nWAITLIST_BACKUP_RESTORE_OK")
        return 0
    finally:
        run_cmd(["docker", "rm", "-f", restore_container], check=False)
        compose("down", "-v", "--remove-orphans", check=False)
        run_cmd(["docker", "volume", "rm", "-f", restore_vol, existing_vol], check=False)
        run_cmd(["docker", "network", "rm", net_name], check=False)
        tmp_dir_obj.cleanup()


if __name__ == "__main__":
    sys.exit(main())
