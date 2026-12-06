import os
import subprocess
import time

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_adr_w3"
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.adr_w3.yml")
TARGET_DIR = os.path.join(WORKDIR, "target", "test-adr-w3")
DB_URL = "postgres://postern:postern_dev_password@127.0.0.1:18432/postern_adr_w3"


def compose_cmd(*args: str, check: bool = True):
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args]
    return subprocess.run(cmd, cwd=WORKDIR, capture_output=True, check=check)


def wait_for_postgres(timeout: float = 45.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose_cmd(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "postern",
            "-d",
            "postern_adr_w3",
            "-tAc",
            "SELECT 1;",
            check=False,
        )
        if res.returncode == 0 and res.stdout.decode("utf-8", errors="replace").strip() == "1":
            return
        time.sleep(0.5)
    raise RuntimeError("Isolated ADR-W3 PostgreSQL did not become ready")


def main():
    compose_cmd("down", "-v", check=False)
    compose_cmd("up", "-d")
    try:
        wait_for_postgres()
        env = os.environ.copy()
        env["ADR_W3_DATABASE_URL"] = DB_URL
        subprocess.run(
            [
                "cargo",
                "run",
                "--target-dir",
                TARGET_DIR,
                "--bin",
                "adr-w3-experiment",
            ],
            cwd=WORKDIR,
            env=env,
            check=True,
        )
    finally:
        compose_cmd("down", "-v", check=False)


if __name__ == "__main__":
    main()
