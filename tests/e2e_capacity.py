import csv
import ctypes
import ctypes.wintypes
import json
import os
import statistics
import subprocess
import threading
import time
import urllib.request

WORKDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_PROJECT = "ferrum_capacity"
COMPOSE_FILE = os.path.join(WORKDIR, "docker-compose.capacity.yml")
FERRUM_BIN = os.path.join(WORKDIR, "target", "release", "postern-w0.exe")
IMAP_BIN = os.path.join(WORKDIR, "target", "release", "imap-bench-server.exe")
FERRUM_URL = "http://127.0.0.1:12300"
IMAP_CTRL_URL = "http://127.0.0.1:12180"
RESULTS_JSON = os.path.join(WORKDIR, "tests", "capacity_results.json")
RESULTS_CSV = os.path.join(WORKDIR, "tests", "capacity_results.csv")


class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.wintypes.DWORD),
        ("PageFaultCount", ctypes.wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


def get_process_memory_mib(pid: int) -> tuple[float, float]:
    """Returns (WorkingSet MiB, PrivateUsage MiB) via Win32 GetProcessMemoryInfo."""
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        raise RuntimeError(f"OpenProcess failed for pid={pid}")
    try:
        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if not ok:
            raise RuntimeError(f"GetProcessMemoryInfo failed for pid={pid}")
        ws_mib = counters.WorkingSetSize / (1024.0 * 1024.0)
        priv_mib = counters.PrivateUsage / (1024.0 * 1024.0)
        return ws_mib, priv_mib
    finally:
        kernel32.CloseHandle(handle)


def compose_cmd(*args: str, check: bool = True):
    cmd = ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", COMPOSE_FILE, *args]
    return subprocess.run(cmd, cwd=WORKDIR, capture_output=True, check=check)


def wait_for_postgres(timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = compose_cmd(
            "exec", "-T", "postgres", "pg_isready", "-U", "postern", "-d", "postern_w0", check=False
        )
        if res.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("Isolated capacity PostgreSQL did not become ready")


def psql_scalar(query: str) -> str:
    res = compose_cmd(
        "exec", "-T", "postgres", "psql", "-U", "postern", "-d", "postern_w0", "-tAc", query
    )
    return res.stdout.decode("utf-8").strip()


def http_json(url: str, payload: dict | None = None, timeout: float = 10.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_for_http(url: str, timeout: float = 25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            http_json(url, timeout=1.0)
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Endpoint {url} did not become ready within {timeout}s")


def stop_proc(proc: subprocess.Popen | None):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def sample_memory(pid: int, duration_sec: float, interval_sec: float = 1.0) -> tuple[list[float], list[float]]:
    ws_samples = []
    priv_samples = []
    end_t = time.monotonic() + duration_sec
    while True:
        ws, priv = get_process_memory_mib(pid)
        ws_samples.append(ws)
        priv_samples.append(priv)
        if time.monotonic() >= end_t:
            break
        time.sleep(interval_sec)
    return ws_samples, priv_samples


def main():
    print("Building release binaries (postern-w0, imap-bench-server)...")
    subprocess.run(["cargo", "build", "--release", "--bins"], cwd=WORKDIR, check=True)

    compose_cmd("down", "-v", check=False)
    compose_cmd("up", "-d")
    wait_for_postgres()

    imap_proc = None
    ferrum_proc = None
    try:
        imap_env = os.environ.copy()
        imap_env.update(
            {
                "BENCH_IMAP_BIND": "127.0.0.1:12143",
                "BENCH_HTTP_BIND": "127.0.0.1:12180",
                "RUST_LOG": "imap_bench_server=warn",
            }
        )
        imap_proc = subprocess.Popen(
            [IMAP_BIN], cwd=WORKDIR, env=imap_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        threading.Thread(target=lambda: imap_proc.stdout.read(), daemon=True).start()
        wait_for_http(f"{IMAP_CTRL_URL}/status")

        ferrum_env = os.environ.copy()
        ferrum_env.update(
            {
                "DATABASE_URL": "postgres://postern:postern_dev_password@127.0.0.1:12432/postern_w0",
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": "12143",
                "IMAP_PASS": "testpass123",
                "HTTP_BIND": "127.0.0.1:12300",
                "CAPACITY_BENCH": "1",
                "CAPACITY_CONNECT_CONCURRENCY": "25",
                "DB_MAX_CONNECTIONS": "30",
                "RUST_LOG": "postern_w0=warn,sqlx=warn",
            }
        )
        ferrum_proc = subprocess.Popen(
            [FERRUM_BIN], cwd=WORKDIR, env=ferrum_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        ferrum_logs: list[bytes] = []
        threading.Thread(target=lambda: ferrum_logs.append(ferrum_proc.stdout.read()), daemon=True).start()
        wait_for_http(f"{FERRUM_URL}/_bench/status")

        steps_cfg = [
            (0, 10.0, 4.0),
            (100, 60.0, 10.0),
            (500, 60.0, 10.0),
            (1000, 90.0, 10.0),
        ]

        step_results = []
        baseline_ws_steady = None

        for target, deadline_sec, hold_sec in steps_cfg:
            t_start = time.monotonic()
            if target > 0:
                http_json(f"{FERRUM_URL}/_bench/scale", {"target": target})
                deadline = t_start + deadline_sec
                while True:
                    f_st = http_json(f"{FERRUM_URL}/_bench/status")
                    i_st = http_json(f"{IMAP_CTRL_URL}/status")
                    if f_st["ready_count"] >= target and i_st["in_idle_count"] >= target:
                        break
                    if time.monotonic() > deadline:
                        raise RuntimeError(
                            f"Step {target} timed out after {deadline_sec}s: ferrum={f_st}, imap={i_st}"
                        )
                    time.sleep(0.2)
            ready_time_sec = time.monotonic() - t_start

            ws_samples, priv_samples = sample_memory(ferrum_proc.pid, hold_sec, 1.0)
            f_st = http_json(f"{FERRUM_URL}/_bench/status")
            i_st = http_json(f"{IMAP_CTRL_URL}/status")

            ws_max = max(ws_samples)
            ws_steady = statistics.median(ws_samples)
            priv_steady = statistics.median(priv_samples)

            if target == 0:
                baseline_ws_steady = ws_steady
                delta_mib = 0.0
                per_mailbox_kib = 0.0
            else:
                delta_mib = ws_steady - baseline_ws_steady
                per_mailbox_kib = (delta_mib * 1024.0) / f_st["ready_count"]

            row = {
                "target": target,
                "actual_ready": f_st["ready_count"],
                "imap_in_idle": i_st["in_idle_count"],
                "imap_active_sessions": i_st["active_sessions"],
                "time_to_ready_sec": round(ready_time_sec, 2),
                "connect_errors": f_st["connect_errors"],
                "reconnects": f_st["reconnects"],
                "ws_max_mib": round(ws_max, 2),
                "ws_steady_mib": round(ws_steady, 2),
                "private_steady_mib": round(priv_steady, 2),
                "delta_ws_mib": round(delta_mib, 2),
                "kib_per_mailbox": round(per_mailbox_kib, 2),
            }
            step_results.append(row)
            print(
                f"[Step {target}] ready={row['actual_ready']} (imap_idle={row['imap_in_idle']}), "
                f"t_ready={row['time_to_ready_sec']}s, WS_max={row['ws_max_mib']} MiB, "
                f"WS_steady={row['ws_steady_mib']} MiB, delta={row['delta_ws_mib']} MiB, "
                f"per_mbox={row['kib_per_mailbox']} KiB, errs={row['connect_errors']}"
            )

        # Verify 1000 distinct mailboxes in PostgreSQL
        distinct_db_mailboxes = int(psql_scalar("SELECT COUNT(DISTINCT email) FROM mailboxes;"))
        assert distinct_db_mailboxes == 1000, f"Expected 1000 distinct mailboxes in DB, got {distinct_db_mailboxes}"

        # Useful work under 1000 active mailboxes: start, middle, end
        run_tag = int(time.time())
        targets = [
            ("bench-0001@postern.local", f"cap-{run_tag}-start@postern.local", f"CAP-START-{run_tag}"),
            ("bench-0500@postern.local", f"cap-{run_tag}-mid@postern.local", f"CAP-MID-{run_tag}"),
            ("bench-1000@postern.local", f"cap-{run_tag}-end@postern.local", f"CAP-END-{run_tag}"),
        ]

        deliveries = []
        for user, msg_id, subj in targets:
            t0 = time.monotonic()
            deliv_resp = http_json(
                f"{IMAP_CTRL_URL}/deliver",
                {
                    "user": user,
                    "subject": subj,
                    "from": "Capacity Probe <probe@example.com>",
                    "message_id": msg_id,
                },
            )
            assert deliv_resp["notified_sessions"] == 1, f"Expected 1 notified IDLE session for {user}, got {deliv_resp}"

            deadline = time.monotonic() + 10.0
            found_owner = None
            while time.monotonic() < deadline:
                found_owner = psql_scalar(
                    f"SELECT mb.email FROM messages m JOIN mailboxes mb ON mb.id = m.mailbox_id WHERE m.message_id = '{msg_id}';"
                )
                if found_owner:
                    break
                time.sleep(0.05)
            latency_ms = (time.monotonic() - t0) * 1000.0
            total_for_id = int(psql_scalar(f"SELECT COUNT(*) FROM messages WHERE message_id = '{msg_id}';"))
            other_owners = int(
                psql_scalar(
                    f"SELECT COUNT(*) FROM messages m JOIN mailboxes mb ON mb.id = m.mailbox_id "
                    f"WHERE m.message_id = '{msg_id}' AND mb.email <> '{user}';"
                )
            )
            assert found_owner == user, f"Expected owner {user}, got {found_owner}"
            assert total_for_id == 1, f"Expected 1 row for {msg_id}, got {total_for_id}"
            assert other_owners == 0, f"Message {msg_id} leaked to {other_owners} other mailboxes"

            deliveries.append(
                {
                    "user": user,
                    "message_id": msg_id,
                    "latency_ms": round(latency_ms, 1),
                    "db_count": total_for_id,
                    "other_owners": other_owners,
                }
            )
            print(f"[Deliver] user={user}, latency={latency_ms:.1f} ms, db_count={total_for_id}, other_owners={other_owners}")

        # Re-verify 1000 simultaneously ready mailboxes after delivery
        f_post = http_json(f"{FERRUM_URL}/_bench/status")
        i_post = http_json(f"{IMAP_CTRL_URL}/status")
        assert f_post["ready_count"] == 1000 and i_post["in_idle_count"] == 1000, (
            f"Expected 1000 ready after delivery: ferrum={f_post}, imap={i_post}"
        )

        # Drop/reconnect check for 10 specific mailboxes
        drop_users = [f"bench-{k:04d}@postern.local" for k in range(10, 20)]
        pre_drop_reconnects = http_json(f"{FERRUM_URL}/_bench/status")["reconnects"]
        t_drop0 = time.monotonic()
        drop_resp = http_json(f"{IMAP_CTRL_URL}/drop", {"users": drop_users})
        assert drop_resp["dropped_sessions"] == 10
        deadline = time.monotonic() + 30.0
        recovered = False
        f_rec = {}
        i_rec = {}
        c_rec = {}
        while time.monotonic() < deadline:
            f_rec = http_json(f"{FERRUM_URL}/_bench/status")
            i_rec = http_json(f"{IMAP_CTRL_URL}/status")
            c_rec = http_json(f"{IMAP_CTRL_URL}/check_idle", {"users": drop_users})
            if (
                f_rec["ready_count"] == 1000
                and i_rec["in_idle_count"] == 1000
                and f_rec["reconnects"] >= pre_drop_reconnects + 10
                and len(c_rec["missing"]) == 0
            ):
                recovered = True
                break
            time.sleep(0.1)
        reconnect_sec = time.monotonic() - t_drop0
        if not recovered:
            raise AssertionError(
                f"Group did not recover within 30s: ferrum={f_rec}, imap={i_rec}, check_idle={c_rec}, "
                f"expected reconnects >= {pre_drop_reconnects + 10}"
            )
        print(
            f"[Reconnect] 10 dropped mailboxes returned to IDLE in {reconnect_sec:.2f}s "
            f"(reconnects={f_rec['reconnects']}, delta={f_rec['reconnects'] - pre_drop_reconnects}, "
            f"verified_users={len(c_rec['in_idle'])})"
        )

        summary = {
            "metric": "Windows Working Set (MiB)",
            "distinct_db_mailboxes": distinct_db_mailboxes,
            "steps": step_results,
            "deliveries": deliveries,
            "post_delivery_ready": f_post["ready_count"],
            "drop_reconnect_10_sec": round(reconnect_sec, 2),
            "total_reconnects": f_rec["reconnects"],
        }
        with open(RESULTS_JSON, "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)

        with open(RESULTS_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(step_results[0].keys()))
            writer.writeheader()
            writer.writerows(step_results)

        print("CAPACITY BENCHMARK PASSED! Results saved to tests/capacity_results.json and tests/capacity_results.csv")
    finally:
        stop_proc(ferrum_proc)
        stop_proc(imap_proc)
        if ferrum_logs:
            out = b"".join(ferrum_logs).decode("utf-8", errors="replace").strip()
            if out:
                print("--- FERRUM LOGS (tail) ---")
                print("\n".join(out.splitlines()[-20:]))
        compose_cmd("down", "-v", check=False)


if __name__ == "__main__":
    main()
