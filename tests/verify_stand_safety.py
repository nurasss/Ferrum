#!/usr/bin/env python3
"""Safety regression tests for check_docker_deploy.py resource isolation and locking."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CADDY_IMAGE = "caddy:2.11.4-alpine"

SYNTH_CONTAINERS = (
    "ferrum-app",
    "ferrum-landing",
    "ferrum-postgres",
    "ferrum-dovecot-test",
    "ferrum-control-sentinel",
)
SYNTH_NETWORKS = (
    "ferrum_edge",
    "ferrum_internal",
    "ferrum-control-net",
)
SYNTH_VOLUMES = (
    "ferrum_deploy_test_pg_data",
    "ferrum_deploy_test_landing_data",
    "ferrum_deploy_test_dovecot_mail",
)


def run_env() -> dict[str, str]:
    env = os.environ.copy()
    git_bin = r"C:\Program Files\Git\usr\bin"
    if Path(git_bin).exists() and git_bin not in env.get("PATH", ""):
        env["PATH"] = git_bin + ";" + env.get("PATH", "")
    return env


def sh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=str(ROOT),
        env=run_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def assert_all_names_free() -> None:
    for cname in SYNTH_CONTAINERS:
        if sh("docker", "inspect", cname, check=False).returncode == 0:
            raise RuntimeError(f"Pre-flight failed: container {cname!r} already exists; refusing to touch it")
    for nname in SYNTH_NETWORKS:
        if sh("docker", "network", "inspect", nname, check=False).returncode == 0:
            raise RuntimeError(f"Pre-flight failed: network {nname!r} already exists; refusing to touch it")
    for vname in SYNTH_VOLUMES:
        if sh("docker", "volume", "inspect", vname, check=False).returncode == 0:
            raise RuntimeError(f"Pre-flight failed: volume {vname!r} already exists; refusing to touch it")


def main() -> int:
    assert_all_names_free()

    created_containers: list[str] = []
    created_networks: list[str] = []
    created_volumes: list[str] = []

    try:
        # 1. Conflict 1: foreign container named ferrum-app without project label
        sh("docker", "create", "--name", "ferrum-app", CADDY_IMAGE)
        created_containers.append("ferrum-app")
        cid_before = sh("docker", "inspect", "ferrum-app", "--format", "{{.Id}}").stdout.strip()
        res1 = sh(sys.executable, "tests/check_docker_deploy.py", "--skip-build", check=False)
        assert res1.returncode != 0, "Expected non-zero exit on foreign ferrum-app"
        cid_after = sh("docker", "inspect", "ferrum-app", "--format", "{{.Id}}").stdout.strip()
        assert cid_after == cid_before, f"Container ID changed: {cid_before} != {cid_after}"
        print(f"[Conflict 1: foreign ferrum-app] rc={res1.returncode}, id_before={cid_before[:12]}, id_after={cid_after[:12]}")
        sh("docker", "rm", "-f", "ferrum-app")
        created_containers.remove("ferrum-app")

        # 2. Conflict 2: empty foreign network named ferrum_edge without label
        sh("docker", "network", "create", "ferrum_edge")
        created_networks.append("ferrum_edge")
        nid_before = sh("docker", "network", "inspect", "ferrum_edge", "--format", "{{.Id}}").stdout.strip()
        res2 = sh(sys.executable, "tests/check_docker_deploy.py", "--skip-build", check=False)
        assert res2.returncode != 0, "Expected non-zero exit on foreign empty ferrum_edge"
        nid_after = sh("docker", "network", "inspect", "ferrum_edge", "--format", "{{.Id}}").stdout.strip()
        assert nid_after == nid_before, f"Network ID changed: {nid_before} != {nid_after}"
        print(f"[Conflict 2: empty foreign ferrum_edge] rc={res2.returncode}, id_before={nid_before[:12]}, id_after={nid_after[:12]}")
        sh("docker", "network", "rm", "ferrum_edge")
        created_networks.remove("ferrum_edge")

        # 3. Conflict 3: foreign volume ferrum_deploy_test_dovecot_mail with control file + CreatedAt
        vol_name = "ferrum_deploy_test_dovecot_mail"
        sentinel_val = f"dovecot-sentinel-{int(time.time())}"
        sh("docker", "volume", "create", vol_name)
        created_volumes.append(vol_name)
        sh(
            "docker", "run", "--rm", "-v", f"{vol_name}:/v", CADDY_IMAGE,
            "sh", "-c", f"printf '%s' '{sentinel_val}' > /v/sentinel.txt",
        )
        created_at_before = sh("docker", "volume", "inspect", vol_name, "--format", "{{.CreatedAt}}").stdout.strip()
        res_vol = sh(sys.executable, "tests/check_docker_deploy.py", "--skip-build", check=False)
        assert res_vol.returncode != 0, f"Expected non-zero exit on foreign volume {vol_name}"
        created_at_after = sh("docker", "volume", "inspect", vol_name, "--format", "{{.CreatedAt}}").stdout.strip()
        sentinel_after = sh(
            "docker", "run", "--rm", "-v", f"{vol_name}:/v:ro", CADDY_IMAGE,
            "cat", "/v/sentinel.txt",
        ).stdout.strip()
        assert created_at_after == created_at_before, f"Volume CreatedAt changed: {created_at_before} != {created_at_after}"
        assert sentinel_after == sentinel_val, f"Volume sentinel changed: {sentinel_val!r} != {sentinel_after!r}"
        print(
            f"[Conflict 3: foreign {vol_name}] rc={res_vol.returncode}, "
            f"created_at_preserved={created_at_before}, sentinel_preserved=True"
        )
        sh("docker", "volume", "rm", vol_name)
        created_volumes.remove(vol_name)

        # 4. Partial startup failure: stand's created resources cleaned, control resources preserved
        sh("docker", "create", "--name", "ferrum-control-sentinel", CADDY_IMAGE)
        created_containers.append("ferrum-control-sentinel")
        sh("docker", "network", "create", "ferrum-control-net")
        created_networks.append("ferrum-control-net")
        ctrl_cid_before = sh("docker", "inspect", "ferrum-control-sentinel", "--format", "{{.Id}}").stdout.strip()
        ctrl_nid_before = sh("docker", "network", "inspect", "ferrum-control-net", "--format", "{{.Id}}").stdout.strip()

        code = (
            "import sys; sys.path.insert(0, 'tests'); import check_docker_deploy as m; "
            "sys.argv = ['check_docker_deploy.py', '--skip-build']; "
            "m.du_kib = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('simulated_partial_failure')); "
            "sys.exit(m.main())"
        )
        res3 = sh(sys.executable, "-c", code, check=False)
        assert res3.returncode != 0, "Expected non-zero exit on simulated partial failure"
        assert sh("docker", "inspect", "ferrum-postgres", check=False).returncode != 0, "ferrum-postgres not cleaned up"
        assert sh("docker", "network", "inspect", "ferrum_edge", check=False).returncode != 0, "ferrum_edge not cleaned up"
        ctrl_cid_after = sh("docker", "inspect", "ferrum-control-sentinel", "--format", "{{.Id}}").stdout.strip()
        ctrl_nid_after = sh("docker", "network", "inspect", "ferrum-control-net", "--format", "{{.Id}}").stdout.strip()
        assert ctrl_cid_after == ctrl_cid_before and ctrl_nid_after == ctrl_nid_before
        print(
            f"[4. Partial failure cleanup] stand_cleaned=True, "
            f"ctrl_container=({ctrl_cid_before[:12]}->{ctrl_cid_after[:12]}), "
            f"ctrl_network=({ctrl_nid_before[:12]}->{ctrl_nid_after[:12]})"
        )
        sh("docker", "rm", "-f", "ferrum-control-sentinel")
        created_containers.remove("ferrum-control-sentinel")
        sh("docker", "network", "rm", "ferrum-control-net")
        created_networks.remove("ferrum-control-net")

        # 5. Two concurrent processes: process 2 must fail cleanly via lock without disturbing process 1
        p1 = subprocess.Popen(
            [sys.executable, "tests/check_docker_deploy.py", "--skip-build"],
            cwd=str(ROOT),
            env=run_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                if p1.poll() is not None:
                    out1 = p1.stdout.read() if p1.stdout else ""
                    raise RuntimeError(f"Process 1 exited unexpectedly early ({p1.returncode}):\n{out1}")
                pg_ok = sh("docker", "inspect", "ferrum-postgres", "--format", "{{.State.Running}}", check=False)
                net_ok = sh("docker", "network", "inspect", "ferrum_edge", check=False)
                if pg_ok.returncode == 0 and pg_ok.stdout.strip() == "true" and net_ok.returncode == 0:
                    break
                time.sleep(0.25)
            else:
                raise TimeoutError("Process 1 did not start ferrum-postgres + ferrum_edge in time")

            p1_pg_id_before = sh("docker", "inspect", "ferrum-postgres", "--format", "{{.Id}}").stdout.strip()
            p1_net_id_before = sh("docker", "network", "inspect", "ferrum_edge", "--format", "{{.Id}}").stdout.strip()

            p2 = sh(sys.executable, "tests/check_docker_deploy.py", "--skip-build", check=False)
            assert p2.returncode != 0, f"Expected process 2 to fail due to lock, got rc={p2.returncode}"
            p2_out = (p2.stdout + p2.stderr).strip()
            assert "уже занят другим процессом" in p2_out, f"Unexpected process 2 message: {p2_out}"

            p1_pg_id_after = sh("docker", "inspect", "ferrum-postgres", "--format", "{{.Id}}").stdout.strip()
            p1_net_id_after = sh("docker", "network", "inspect", "ferrum_edge", "--format", "{{.Id}}").stdout.strip()
            assert p1_pg_id_after == p1_pg_id_before and p1_net_id_after == p1_net_id_before

            out1, _ = p1.communicate(timeout=180)
            assert p1.returncode == 0, f"Process 1 failed ({p1.returncode}):\n{out1}"
            assert "27/27 checks passed" in out1, f"Process 1 did not report 27/27:\n{out1}"
            print(
                f"[5. Two concurrent runs] p2_rc={p2.returncode} (lock rejected), "
                f"p1_pg=({p1_pg_id_before[:12]}->{p1_pg_id_after[:12]}), "
                f"p1_net=({p1_net_id_before[:12]}->{p1_net_id_after[:12]}), p1_rc={p1.returncode} (27/27)"
            )
        finally:
            if p1.poll() is None:
                p1.terminate()
                p1.wait(timeout=10)

        print("\nVERIFY_STAND_SAFETY_OK")
        return 0
    finally:
        for c in list(created_containers):
            sh("docker", "rm", "-f", c, check=False)
        for n in list(created_networks):
            sh("docker", "network", "rm", n, check=False)
        for v in list(created_volumes):
            sh("docker", "volume", "rm", v, check=False)


if __name__ == "__main__":
    sys.exit(main())
