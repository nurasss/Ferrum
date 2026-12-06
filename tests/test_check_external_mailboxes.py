import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
WORKDIR = os.path.dirname(TESTS_DIR)
SCRIPT_PATH = os.path.join(TESTS_DIR, "check_external_mailboxes.py")
sys.path.insert(0, TESTS_DIR)

import check_external_mailboxes as cem


def make_three_profiles(pass_envs=("P_ENV_1", "P_ENV_2", "P_ENV_3")):
    return [
        {
            "label": "acct-1",
            "host": "imap.provider.test",
            "port": 993,
            "tls": True,
            "user": "u1@provider.test",
            "pass_env": pass_envs[0],
        },
        {
            "label": "acct-2",
            "host": "imap.provider.test",
            "port": 993,
            "tls": True,
            "user": "u2@provider.test",
            "pass_env": pass_envs[1],
        },
        {
            "label": "acct-3",
            "host": "imap.provider.test",
            "port": 993,
            "tls": True,
            "user": "u3@provider.test",
            "pass_env": pass_envs[2],
        },
    ]


class TestValidationAndSanitization(unittest.TestCase):
    def setUp(self):
        self.env_patch = patch.dict(
            os.environ,
            {
                "P_ENV_1": "pw-one-111",
                "P_ENV_2": "pw-two-222",
                "P_ENV_3": "pw-three-333",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    def test_accepts_three_distinct_accounts_on_same_provider(self):
        profiles = cem.validate_profiles_data(make_three_profiles())
        self.assertEqual(len(profiles), 3)
        self.assertEqual([p["user"] for p in profiles], ["u1@provider.test", "u2@provider.test", "u3@provider.test"])

    def test_rejects_empty_list(self):
        with self.assertRaises(cem.InputError):
            cem.validate_profiles_data([])

    def test_rejects_short_list_of_two(self):
        with self.assertRaises(cem.InputError):
            cem.validate_profiles_data(make_three_profiles()[:2])

    def test_rejects_non_list_root(self):
        with self.assertRaises(cem.InputError):
            cem.validate_profiles_data({"label": "x"})

    def test_rejects_duplicate_label(self):
        data = make_three_profiles()
        data[2]["label"] = "acct-1"
        with self.assertRaises(cem.InputError) as ctx:
            cem.validate_profiles_data(data)
        self.assertIn("duplicate label", str(ctx.exception))

    def test_rejects_duplicate_mailbox_exact_user_case_insensitive_host(self):
        data = make_three_profiles()
        data[2]["user"] = "u1@provider.test"
        data[2]["host"] = "IMAP.PROVIDER.TEST"
        with self.assertRaises(cem.InputError) as ctx:
            cem.validate_profiles_data(data)
        self.assertIn("duplicate mailbox", str(ctx.exception))

    def test_accepts_distinct_user_case_on_same_host_and_port(self):
        data = make_three_profiles()
        data[0]["user"] = "Info"
        data[1]["user"] = "info"
        profiles = cem.validate_profiles_data(data)
        self.assertEqual([p["user"] for p in profiles], ["Info", "info", "u3@provider.test"])

    def test_rejects_missing_pass_env_field(self):
        data = make_three_profiles()
        del data[1]["pass_env"]
        with self.assertRaises(cem.InputError) as ctx:
            cem.validate_profiles_data(data)
        self.assertIn("pass_env", str(ctx.exception))

    def test_rejects_unset_pass_env_variable(self):
        data = make_three_profiles()
        data[1]["pass_env"] = "MISSING_PASS_ENV_XYZ"
        with self.assertRaises(cem.InputError) as ctx:
            cem.validate_profiles_data(data)
        self.assertIn("MISSING_PASS_ENV_XYZ", str(ctx.exception))

    def test_rejects_literal_pass_without_echoing_secret(self):
        data = make_three_profiles()
        data[0]["pass"] = "literal-secret-987"
        with self.assertRaises(cem.InputError) as ctx:
            cem.validate_profiles_data(data)
        msg = str(ctx.exception)
        self.assertIn("literal password", msg)
        self.assertNotIn("literal-secret-987", msg)

    def test_rejects_invalid_port_values(self):
        for bad_port in (0, 65536, True, "abc"):
            data = make_three_profiles()
            data[0]["port"] = bad_port
            with self.assertRaises(cem.InputError):
                cem.validate_profiles_data(data)

    def test_rejects_invalid_tls_value(self):
        data = make_three_profiles()
        data[0]["tls"] = "treu"
        with self.assertRaises(cem.InputError):
            cem.validate_profiles_data(data)

    def test_resolves_user_env_and_rejects_missing_user(self):
        data = make_three_profiles()
        del data[0]["user"]
        with patch.dict(os.environ, {"U_ENV_1": "envuser@provider.test"}):
            data[0]["user_env"] = "U_ENV_1"
            res = cem.validate_profiles_data(data)
            self.assertEqual(res[0]["user"], "envuser@provider.test")

        del data[0]["user_env"]
        with self.assertRaises(cem.InputError):
            cem.validate_profiles_data(data)

    def test_load_profiles_file_invalid_json_and_missing_file(self):
        with self.assertRaises(cem.InputError):
            cem.load_profiles_file(os.path.join(WORKDIR, "does_not_exist_123.json"))

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            tf.write("{bad json")
            bad_path = tf.name
        try:
            with self.assertRaises(cem.InputError):
                cem.load_profiles_file(bad_path)
        finally:
            os.unlink(bad_path)

    def test_build_child_env_clears_inherited_vars_and_honours_explicit_ca(self):
        mock_env = {
            "PATH": "C:\\Windows\\System32",
            "CAPACITY_BENCH": "1",
            "IMAP_TLS_SERVER_NAME": "stale.host.test",
            "IMAP_TLS_CA_CERT": "/stale/ca.crt",
            "P_ENV_1": "pw-one-111",
        }
        profile = {
            "label": "acct-1",
            "host": "127.0.0.1",
            "port": 12993,
            "tls": "true",
            "user": "u1@provider.test",
            "pass_env": "P_ENV_1",
            "tls_server_name": "imap.ferrum.test",
            "tls_ca_cert": "/explicit/ca.crt",
        }
        with patch.dict(os.environ, mock_env, clear=True):
            env = cem.build_child_env(profile, "pw-one-111", pass_env_names=["P_ENV_1"])

        self.assertNotIn("CAPACITY_BENCH", env)
        self.assertEqual(env["IMAP_TLS_SERVER_NAME"], "imap.ferrum.test")
        self.assertEqual(env["IMAP_TLS_CA_CERT"], "/explicit/ca.crt")
        self.assertEqual(env["IMAP_PASS"], "pw-one-111")

        # Without explicit tls_* on profile, inherited ones must be gone
        profile.pop("tls_server_name")
        profile.pop("tls_ca_cert")
        with patch.dict(os.environ, mock_env, clear=True):
            env2 = cem.build_child_env(profile, "pw-one-111", pass_env_names=["P_ENV_1"])
        self.assertNotIn("IMAP_TLS_SERVER_NAME", env2)
        self.assertNotIn("IMAP_TLS_CA_CERT", env2)

    def test_mask_secrets_and_strip_ansi_in_clean_reason(self):
        raw = "\x1b[31mERROR\x1b[0m   login failed with pw-two-222\nand\tpw-one-111"
        cleaned = cem.clean_reason(raw, ["pw-one-111", "pw-two-222"])
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("pw-one-111", cleaned)
        self.assertNotIn("pw-two-222", cleaned)
        self.assertIn("[REDACTED]", cleaned)

        long_cleaned = cem.clean_reason("x" * 600, [])
        self.assertEqual(len(long_cleaned), 500)
        self.assertTrue(long_cleaned.endswith("..."))

    def test_accepts_port_string_and_tls_aliases(self):
        data = make_three_profiles()
        data[0]["port"] = "993"
        data[0]["tls"] = "yes"
        data[1]["tls"] = "0"
        data[2]["tls"] = "1"
        res = cem.validate_profiles_data(data)
        self.assertEqual(res[0]["port"], 993)
        self.assertEqual(res[0]["tls"], "true")
        self.assertEqual(res[1]["tls"], "false")
        self.assertEqual(res[2]["tls"], "true")

    def test_rejects_empty_pass_env_value(self):
        data = make_three_profiles()
        with patch.dict(os.environ, {"EMPTY_PW": ""}):
            data[0]["pass_env"] = "EMPTY_PW"
            with self.assertRaises(cem.InputError) as ctx:
                cem.validate_profiles_data(data)
            self.assertIn("EMPTY_PW", str(ctx.exception))

    def test_finish_exit_codes_and_report_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            rpt = os.path.join(tmp, "out.json")
            ok_results = [
                {"label": "a", "last_stage": "idle", "status": "ok", "time_to_idle_sec": 0.5, "reason": "OK"},
                {"label": "b", "last_stage": "idle", "status": "ok", "time_to_idle_sec": 0.6, "reason": "OK"},
                {"label": "c", "last_stage": "idle", "status": "ok", "time_to_idle_sec": 0.7, "reason": "OK"},
            ]
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(cem._finish(ok_results, cem.MODE_EXTERNAL, rpt), 0)
            bad_results = list(ok_results)
            bad_results[1] = {"label": "b", "last_stage": "http_ready", "status": "failed", "time_to_idle_sec": None, "reason": "auth failed"}
            with patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(cem._finish(bad_results, cem.MODE_EXTERNAL, rpt), 1)
            with open(rpt, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["profiles"]), 3)
            self.assertEqual(saved["profiles"][1]["status"], "failed")

    def test_write_report_atomic_replaces_existing_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            report_file = os.path.join(tmp, "report.json")
            cem.write_report_atomic(report_file, {"v": 1})
            cem.write_report_atomic(report_file, {"v": 2})
            with open(report_file, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"v": 2})
            self.assertEqual(os.listdir(tmp), ["report.json"])


def build_invalid_matrix_cases():
    dup_label = make_three_profiles()
    dup_label[2]["label"] = "acct-1"

    dup_mailbox = make_three_profiles()
    dup_mailbox[2]["user"] = "u1@provider.test"
    dup_mailbox[2]["host"] = "IMAP.PROVIDER.TEST"

    missing_pass_env = make_three_profiles()
    missing_pass_env[1]["pass_env"] = "MISSING_PASS_ENV_MATRIX_XYZ"

    literal_pass = make_three_profiles()
    literal_pass[0]["pass"] = "matrix-literal-secret-987"

    return [
        ("empty_list", [], None),
        ("two_profiles", make_three_profiles()[:2], None),
        ("duplicate_label", dup_label, None),
        ("duplicate_mailbox", dup_mailbox, None),
        ("missing_pass_env", missing_pass_env, None),
        ("literal_pass", literal_pass, "matrix-literal-secret-987"),
    ]


class TestCliAndNoSideEffectsOnInvalidInput(unittest.TestCase):
    def setUp(self):
        self.env_patch = patch.dict(
            os.environ,
            {
                "P_ENV_1": "pw-one-111",
                "P_ENV_2": "pw-two-222",
                "P_ENV_3": "pw-three-333",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()

    def test_main_invalid_matrix_exits_2_without_build_docker_certs_or_report_change(self):
        for case_name, payload, forbidden_secret in build_invalid_matrix_cases():
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    bad_profiles = os.path.join(tmp, f"{case_name}.json")
                    report_path = os.path.join(tmp, "report.json")
                    sentinel = f'{{"sentinel": "{case_name}"}}\n'.encode("utf-8")
                    with open(bad_profiles, "w", encoding="utf-8") as f:
                        json.dump(payload, f)
                    with open(report_path, "wb") as rf:
                        rf.write(sentinel)

                    err_buf = io.StringIO()
                    with (
                        patch.object(cem, "build_binary") as mock_build,
                        patch.object(cem, "compose_cmd") as mock_compose,
                        patch.object(cem, "generate_temp_certs") as mock_certs,
                        patch("sys.stderr", err_buf),
                    ):
                        rc = cem.main(["--profiles", bad_profiles, "--report", report_path])

                    self.assertEqual(rc, 2)
                    mock_build.assert_not_called()
                    mock_compose.assert_not_called()
                    mock_certs.assert_not_called()
                    if forbidden_secret:
                        self.assertNotIn(forbidden_secret, err_buf.getvalue())
                    with open(report_path, "rb") as rf:
                        self.assertEqual(rf.read(), sentinel)

    def test_real_cli_invalid_matrix_exits_2_and_preserves_report_bytes(self):
        for case_name, payload, forbidden_secret in build_invalid_matrix_cases():
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    bad_profiles = os.path.join(tmp, f"{case_name}.json")
                    report_path = os.path.join(tmp, "report.json")
                    sentinel = f'{{"existing": "{case_name}", "bytes": [1, 2, 3]}}\n'.encode("utf-8")
                    with open(bad_profiles, "w", encoding="utf-8") as f:
                        json.dump(payload, f)
                    with open(report_path, "wb") as rf:
                        rf.write(sentinel)

                    proc = subprocess.run(
                        [sys.executable, SCRIPT_PATH, "--profiles", bad_profiles, "--report", report_path],
                        cwd=WORKDIR,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc.returncode, 2)
                    self.assertIn("input error:", proc.stderr)
                    if forbidden_secret:
                        self.assertNotIn(forbidden_secret, proc.stdout)
                        self.assertNotIn(forbidden_secret, proc.stderr)
                    with open(report_path, "rb") as rf:
                        self.assertEqual(rf.read(), sentinel)


class TestProfileSecretIsolation(unittest.TestCase):
    def test_child_env_strips_all_pass_env_names_and_foreign_passwords(self):
        profiles = make_three_profiles(("EXT_PASS_1", "EXT_PASS_2", "EXT_PASS_3"))
        mock_env = {
            "PATH": "C:\\Windows\\System32",
            "EXT_PASS_1": "synth-secret-one-AAA",
            "EXT_PASS_2": "synth-secret-two-BBB",
            "EXT_PASS_3": "synth-secret-three-CCC",
        }
        all_pass_envs = [p["pass_env"] for p in profiles]

        with patch.dict(os.environ, mock_env, clear=True):
            child_env = cem.build_child_env(
                profiles[1],
                "synth-secret-two-BBB",
                pass_env_names=all_pass_envs,
            )

        self.assertEqual(child_env["IMAP_PASS"], "synth-secret-two-BBB")
        for var_name in ("EXT_PASS_1", "EXT_PASS_2", "EXT_PASS_3"):
            self.assertNotIn(var_name, child_env)

        all_values = "\n".join(child_env.values())
        self.assertNotIn("synth-secret-one-AAA", all_values)
        self.assertNotIn("synth-secret-three-CCC", all_values)

    def test_three_profiles_popen_mixed_case_windows_env_isolation(self):
        """Reproduces EXT_PASS_2 in env with profile[1] referencing ext_pass_2 across all 3 Popen calls."""
        profiles = make_three_profiles(("EXT_PASS_1", "ext_pass_2", "Ext_Pass_3"))
        secrets_by_idx = [
            "synth-mixed-one-111",
            "synth-mixed-two-222",
            "synth-mixed-three-333",
        ]
        # Construct case-insensitive-like lookup on any OS for the test while keeping exact keys in os.environ
        mock_env = {
            "PATH": os.environ.get("PATH", ""),
            "EXT_PASS_1": secrets_by_idx[0],
            "EXT_PASS_2": secrets_by_idx[1],
            "EXT_PASS_3": secrets_by_idx[2],
        }
        captured_envs: list[dict[str, str]] = []

        class FakePopen:
            def __init__(self, cmd, cwd=None, env=None, stdout=None, stderr=None, text=None, encoding=None, errors=None):
                captured_envs.append(dict(env))
                self.pid = 99999
                self.stdout = io.StringIO("IMAP entered IDLE for INBOX (tls=true)\n")
                self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                self._rc = 0
                return 0

            def kill(self):
                self._rc = -9

            def terminate(self):
                self._rc = 0

        with patch.dict(os.environ, mock_env, clear=True):
            profiles = cem.validate_profiles_data(make_three_profiles(("EXT_PASS_1", "ext_pass_2", "Ext_Pass_3")))
            all_pass_envs = [p["pass_env"] for p in profiles]
            with (
                patch.object(cem.subprocess, "Popen", FakePopen),
                patch.object(cem, "stop_proc_tree"),
            ):
                for prof in profiles:
                    cem.run_profile_check(prof, timeout_sec=2.0, pass_env_names=all_pass_envs)

        self.assertEqual(len(captured_envs), 3)
        for idx, cenv in enumerate(captured_envs):
            expected_pw = secrets_by_idx[idx]
            self.assertEqual(cenv["IMAP_PASS"], expected_pw)
            self.assertEqual(cenv["IMAP_USER"], profiles[idx]["user"])
            self.assertEqual(cenv["IMAP_HOST"], "imap.provider.test")
            self.assertEqual(cenv["IMAP_PORT"], "993")
            self.assertEqual(cenv["IMAP_TLS"], "true")

            # No source pass_env variable in any Windows-equivalent casing may remain
            norm_keys = {k.upper() for k in cenv.keys()}
            for forbidden_var in ("EXT_PASS_1", "EXT_PASS_2", "EXT_PASS_3"):
                self.assertNotIn(forbidden_var, norm_keys)

            # Foreign passwords must not appear in any env value
            all_vals = "\n".join(cenv.values())
            for other_idx, other_pw in enumerate(secrets_by_idx):
                if other_idx != idx:
                    self.assertNotIn(other_pw, all_vals)

    def test_same_user_different_host_or_port_gets_isolated_database_urls(self):
        # Two profiles share the same user on different host/port, plus a 3rd distinct profile
        profiles_data = make_three_profiles(("P1", "P2", "P3"))
        profiles_data[1]["user"] = profiles_data[0]["user"]
        profiles_data[1]["host"] = "imap-alt.provider.test"
        profiles_data[1]["port"] = 1993

        mock_env = {"P1": "pw-1", "P2": "pw-2", "P3": "pw-3"}
        captured_envs: list[dict[str, str]] = []
        prepared_dbs: list[str] = []

        class FakePopen:
            def __init__(self, cmd, cwd=None, env=None, stdout=None, stderr=None, text=None, encoding=None, errors=None):
                captured_envs.append(dict(env))
                self.pid = 88888
                # Simulate profile 2 failing auth while profile 1 & 3 reach IDLE
                if env["IMAP_HOST"] == "imap-alt.provider.test":
                    self.stdout = io.StringIO("PostgreSQL migrations applied\nError: IMAP login failed\n")
                    self._rc = 1
                else:
                    self.stdout = io.StringIO("IMAP entered IDLE for INBOX (tls=true)\n")
                    self._rc = None

            def poll(self):
                return self._rc

            def wait(self, timeout=None):
                if self._rc is None:
                    self._rc = 0
                return self._rc

            def kill(self):
                self._rc = -9

            def terminate(self):
                if self._rc is None:
                    self._rc = 0

        with patch.dict(os.environ, mock_env, clear=True):
            profiles = cem.validate_profiles_data(profiles_data)
            with (
                patch.object(cem, "compose_cmd"),
                patch.object(cem, "wait_for_postgres"),
                patch.object(cem, "prepare_profile_database", side_effect=lambda _ce, db: prepared_dbs.append(db)),
                patch.object(cem.subprocess, "Popen", FakePopen),
                patch.object(cem, "stop_proc_tree"),
            ):
                results = cem._run_profiles(profiles, {}, ["postgres"])

        self.assertEqual(prepared_dbs, ["postern_ext_1", "postern_ext_2", "postern_ext_3"])
        self.assertEqual(len(captured_envs), 3)
        db_urls = [e["DATABASE_URL"] for e in captured_envs]
        self.assertEqual(
            db_urls,
            [
                f"{cem.PG_BASE_URL}/postern_ext_1",
                f"{cem.PG_BASE_URL}/postern_ext_2",
                f"{cem.PG_BASE_URL}/postern_ext_3",
            ],
        )
        self.assertEqual([r["status"] for r in results], ["ok", "failed", "ok"])
        self.assertEqual(results[0]["last_stage"], "idle")
        self.assertEqual(results[2]["last_stage"], "idle")


def ok_results():
    return [
        {"label": f"acct-{i}", "last_stage": "idle", "status": "ok", "time_to_idle_sec": 0.1 * i, "reason": "OK"}
        for i in (1, 2, 3)
    ]


class TestDefaultReportPaths(unittest.TestCase):
    """The local rehearsal must never overwrite the external run's report."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.external_default = os.path.join(self.tmp.name, "external_check_report.json")
        self.local_default = os.path.join(self.tmp.name, "local_rehearsal_check_report.json")
        self.profiles_path = os.path.join(self.tmp.name, "profiles.json")
        with open(self.profiles_path, "w", encoding="utf-8") as f:
            json.dump(make_three_profiles(), f)

        self.control_report = (
            b'{\n  "mode": "external_profiles",\n  "exit_code": 0,\n  "profiles": [1, 2, 3]\n}\n'
        )
        with open(self.external_default, "wb") as f:
            f.write(self.control_report)

    def _main(self, argv):
        """Run main() with the network/build/cert part mocked, paths redirected to tmp."""
        with (
            patch.object(cem, "REPORT_PATH", self.external_default),
            patch.object(cem, "LOCAL_REHEARSAL_REPORT_PATH", self.local_default),
            patch.object(cem, "build_binary", return_value=0.01),
            patch.object(cem, "generate_temp_certs"),
            patch.object(cem, "_run_profiles", return_value=ok_results()),
            patch.dict(
                os.environ,
                {"P_ENV_1": "pw-one-111", "P_ENV_2": "pw-two-222", "P_ENV_3": "pw-three-333"},
                clear=False,
            ),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            return cem.main(argv)

    def _read_bytes(self, path):
        with open(path, "rb") as f:
            return f.read()

    def _read_json(self, path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_default_report_paths_are_distinct_per_mode(self):
        self.assertEqual(cem.default_report_path(cem.MODE_EXTERNAL), cem.REPORT_PATH)
        self.assertEqual(cem.default_report_path(cem.MODE_LOCAL_REHEARSAL), cem.LOCAL_REHEARSAL_REPORT_PATH)
        self.assertNotEqual(cem.REPORT_PATH, cem.LOCAL_REHEARSAL_REPORT_PATH)
        self.assertEqual(os.path.basename(cem.REPORT_PATH), "external_check_report.json")
        self.assertTrue(cem.LOCAL_REHEARSAL_REPORT_PATH.endswith(".json"))

    def test_local_rehearsal_without_report_keeps_external_report_bytes(self):
        rc = self._main(["--local-rehearsal"])

        self.assertEqual(rc, 0)
        # The external artefact is byte-identical before and after.
        self.assertEqual(self._read_bytes(self.external_default), self.control_report)
        # A separate local JSON was created instead.
        self.assertTrue(os.path.exists(self.local_default))
        local = self._read_json(self.local_default)
        self.assertEqual(local["mode"], cem.MODE_LOCAL_REHEARSAL)
        self.assertEqual(local["exit_code"], 0)
        self.assertEqual(len(local["profiles"]), 3)

    def test_local_rehearsal_explicit_report_wins_and_leaves_defaults_untouched(self):
        explicit = os.path.join(self.tmp.name, "explicit_local.json")
        rc = self._main(["--local-rehearsal", "--report", explicit])

        self.assertEqual(rc, 0)
        self.assertEqual(self._read_bytes(self.external_default), self.control_report)
        self.assertFalse(os.path.exists(self.local_default))
        self.assertEqual(self._read_json(explicit)["mode"], cem.MODE_LOCAL_REHEARSAL)

    def test_profiles_explicit_report_wins_over_external_default(self):
        explicit = os.path.join(self.tmp.name, "explicit_external.json")
        rc = self._main(["--profiles", self.profiles_path, "--report", explicit])

        self.assertEqual(rc, 0)
        self.assertEqual(self._read_bytes(self.external_default), self.control_report)
        self.assertFalse(os.path.exists(self.local_default))
        saved = self._read_json(explicit)
        self.assertEqual(saved["mode"], cem.MODE_EXTERNAL)
        self.assertEqual(saved["exit_code"], 0)
        self.assertEqual([p["status"] for p in saved["profiles"]], ["ok", "ok", "ok"])

    def test_profiles_without_report_keeps_external_default_path(self):
        rc = self._main(["--profiles", self.profiles_path])

        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.local_default))
        saved = self._read_json(self.external_default)
        self.assertEqual(saved["mode"], cem.MODE_EXTERNAL)
        self.assertEqual(saved["exit_code"], 0)
        self.assertEqual(len(saved["profiles"]), 3)

    def test_help_documents_both_default_paths(self):
        proc = subprocess.run(
            [sys.executable, SCRIPT_PATH, "--help"],
            cwd=WORKDIR,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("external_check_report.json", proc.stdout)
        self.assertIn("local_rehearsal_check_report.json", proc.stdout)
        self.assertIn("--local-rehearsal", proc.stdout)
        self.assertIn("--profiles", proc.stdout)
        self.assertIn("--report", proc.stdout)


if __name__ == "__main__":
    unittest.main()
