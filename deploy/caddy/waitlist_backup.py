#!/usr/bin/env python3
"""Reproducible SQLite waitlist backup & restore commands for Ferrum landing.

Usage:
  python deploy/caddy/waitlist_backup.py backup [--container ferrum-landing] [--dest <file>]
  python deploy/caddy/waitlist_backup.py restore --backup <file> --volume <new-volume> [--image ferrum-landing:2026-12-06]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path


def _run(
    cmd: list[str],
    check: bool = True,
    stdin_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    if stdin_path is not None:
        with open(stdin_path, "rb") as f:
            res = subprocess.run(
                cmd,
                stdin=f,
                capture_output=True,
                text=False,
            )
        out = res.stdout.decode("utf-8", errors="replace")
        err = res.stderr.decode("utf-8", errors="replace")
        cp = subprocess.CompletedProcess(cmd, res.returncode, out, err)
    else:
        cp = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    if check and cp.returncode != 0:
        raise RuntimeError(
            f"Command failed ({cp.returncode}): {' '.join(cmd)}\n{cp.stdout}\n{cp.stderr}"
        )
    return cp


def cmd_backup(container: str, dest: Path) -> int:
    uid = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
    tmp_in_container = f"/tmp/waitlist-backup-{uid}.sqlite"
    dest_abs = dest.resolve()
    dest_abs.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_host = dest_abs.with_name(f".{dest_abs.name}.{uid}.tmp")

    node_script = (
        "const fs = require('fs');\n"
        "const { DatabaseSync, backup } = require('node:sqlite');\n"
        "const src = process.env.WAITLIST_DB_PATH || '/data/waitlist.sqlite';\n"
        "if (!fs.existsSync(src)) {\n"
        "  console.log('NO_WAITLIST_DB:' + src);\n"
        "  process.exit(3);\n"
        "}\n"
        f"const dst = {tmp_in_container!r};\n"
        "(async () => {\n"
        "  const db = new DatabaseSync(src, { readOnly: true });\n"
        "  try { await backup(db, dst); } finally { db.close(); }\n"
        "  const chk = new DatabaseSync(dst);\n"
        "  try {\n"
        "    chk.exec('PRAGMA journal_mode=DELETE;');\n"
        "    const row = chk.prepare('PRAGMA integrity_check').get();\n"
        "    if (!row || row.integrity_check !== 'ok') {\n"
        "      throw new Error('integrity_check failed: ' + JSON.stringify(row));\n"
        "    }\n"
        "  } finally { chk.close(); }\n"
        "  console.log('BACKUP_OK:' + dst);\n"
        "})().catch(err => { console.error(err); process.exit(1); });\n"
    )

    try:
        res = _run(["docker", "exec", container, "node", "-e", node_script], check=False)
        if res.returncode == 3 or "NO_WAITLIST_DB:" in res.stdout:
            print(
                "WAITLIST_DB_PATH does not exist yet — nothing to back up.",
                file=sys.stderr,
            )
            return 3
        if res.returncode != 0:
            raise RuntimeError(
                f"SQLite backup failed inside {container}:\n{res.stdout}\n{res.stderr}"
            )

        # Create temp file atomically with 0600 permissions from byte 0, then stream snapshot bytes.
        fd = os.open(tmp_host, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_f:
                cat_proc = subprocess.run(
                    ["docker", "exec", container, "cat", tmp_in_container],
                    stdout=out_f,
                    stderr=subprocess.PIPE,
                )
        except Exception:
            raise
        if cat_proc.returncode != 0:
            err_txt = cat_proc.stderr.decode("utf-8", errors="replace")
            raise RuntimeError(f"Failed streaming backup from {container}: {err_txt}")

        os.chmod(tmp_host, 0o600)
        os.replace(tmp_host, dest_abs)
        os.chmod(dest_abs, 0o600)
        size = dest_abs.stat().st_size
        print(f"Backup saved: {dest_abs} ({size} bytes, integrity_check=ok)")
        return 0
    finally:
        _run(
            [
                "docker",
                "exec",
                container,
                "rm",
                "-f",
                tmp_in_container,
                f"{tmp_in_container}-wal",
                f"{tmp_in_container}-shm",
            ],
            check=False,
        )
        if tmp_host.exists():
            try:
                os.chmod(tmp_host, 0o600)
            except OSError:
                pass
            tmp_host.unlink(missing_ok=True)


def cmd_restore(backup_file: Path, volume_name: str, image: str) -> int:
    backup_abs = backup_file.resolve()
    if not backup_abs.is_file():
        print(f"Backup file not found: {backup_abs}", file=sys.stderr)
        return 2

    # 1. Verify input SQLite integrity via stdin stream (works for 0600 files owned by any UID,
    #    and avoids filename quoting issues with spaces/apostrophes).
    check_script = (
        "const fs = require('fs');\n"
        "const { DatabaseSync } = require('node:sqlite');\n"
        "const tmp = '/tmp/restore-check-' + process.pid + '.sqlite';\n"
        "fs.writeFileSync(tmp, fs.readFileSync(0));\n"
        "const db = new DatabaseSync(tmp, { readOnly: true });\n"
        "try {\n"
        "  const ic = db.prepare('PRAGMA integrity_check').get();\n"
        "  if (!ic || ic.integrity_check !== 'ok') throw new Error('integrity_check=' + JSON.stringify(ic));\n"
        "  const tbl = db.prepare(\"SELECT name FROM sqlite_master WHERE type='table' AND name='applications'\").get();\n"
        "  if (!tbl) throw new Error('missing applications table');\n"
        "  const cnt = db.prepare('SELECT COUNT(*) AS cnt FROM applications').get().cnt;\n"
        "  console.log('INPUT_OK rows=' + cnt);\n"
        "} finally { db.close(); fs.rmSync(tmp, { force: true }); }\n"
    )
    chk = _run(
        [
            "docker",
            "run",
            "-i",
            "--rm",
            "--entrypoint",
            "node",
            image,
            "-e",
            check_script,
        ],
        check=False,
        stdin_path=backup_abs,
    )
    if chk.returncode != 0:
        print(
            f"Input backup integrity check failed:\n{chk.stdout}\n{chk.stderr}",
            file=sys.stderr,
        )
        return 2

    # 2. Refuse if target volume already exists (must restore into a new volume)
    vol_check = _run(["docker", "volume", "inspect", volume_name], check=False)
    if vol_check.returncode == 0:
        print(
            f"Refusing restore: volume '{volume_name}' already exists (specify a new volume name).",
            file=sys.stderr,
        )
        return 4

    # 3. Create new volume and stream backup via stdin (no host UID / filename quoting issues)
    _run(["docker", "volume", "create", volume_name])
    _run(
        [
            "docker",
            "run",
            "-i",
            "--rm",
            "-v",
            f"{volume_name}:/data",
            "--entrypoint",
            "sh",
            image,
            "-c",
            "cat > /data/waitlist.sqlite && chown 1000:1000 /data/waitlist.sqlite && chmod 600 /data/waitlist.sqlite",
        ],
        stdin_path=backup_abs,
    )
    verify = _run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{volume_name}:/data:ro",
            "--entrypoint",
            "node",
            image,
            "-e",
            "const { DatabaseSync } = require('node:sqlite'); const d = new DatabaseSync('/data/waitlist.sqlite', { readOnly: true }); console.log(d.prepare('PRAGMA integrity_check').get().integrity_check); d.close();",
        ]
    )
    ic_out = verify.stdout.strip().splitlines()[-1]
    if ic_out != "ok":
        print(f"Restored volume integrity check failed: {ic_out}", file=sys.stderr)
        return 1
    print(f"Restored {backup_abs} -> volume '{volume_name}' (integrity_check=ok)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Ferrum landing SQLite backup & restore.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bk = sub.add_parser("backup", help="Create consistent WAL backup from running container.")
    p_bk.add_argument("--container", default="ferrum-landing", help="Running container name.")
    p_bk.add_argument(
        "--dest",
        default=None,
        help="Destination .sqlite path (default: /opt/ferrum/backups/waitlist-<UTC>.sqlite).",
    )

    p_rs = sub.add_parser("restore", help="Restore verified backup into a NEW Docker volume.")
    p_rs.add_argument("--backup", required=True, help="Path to backup .sqlite file.")
    p_rs.add_argument("--volume", required=True, help="Name of NEW Docker volume to create.")
    p_rs.add_argument("--image", default="ferrum-landing:2026-12-06", help="Landing image.")

    args = parser.parse_args()
    if args.cmd == "backup":
        ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        dest = Path(args.dest) if args.dest else Path(f"/opt/ferrum/backups/waitlist-{ts}.sqlite")
        return cmd_backup(args.container, dest)
    return cmd_restore(Path(args.backup), args.volume, args.image)


if __name__ == "__main__":
    sys.exit(main())
