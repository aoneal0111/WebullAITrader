"""Read-only container metadata fixtures; Docker is not invoked in these tests."""
import json
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.atlas_pr163_crypto_permission_review import (
    review, inspect_containers, _source_relation, read_log_evidence,
)


class TestCryptoPermissionReview(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.work = self.base / "paper-fleet" / "nasos"
        self.work.mkdir(parents=True)
        self.fleet = "a" * 32
        self.name = "atlas-crypto-" + self.fleet + "-nasos"
        for name, data in (
            ("config.json", {"dry_run": True}),
            ("profile.json", {"live_trading_enabled": False,
                              "fleet_id": self.fleet, "key": "nasos"}),
            ("engine-status.json", {"live_trading_enabled": False,
                                    "capture_error": "NATIVE_PermissionError"}),
            ("capture-final.json", {"status": "STOPPED"}),
        ):
            (self.work / name).write_text(json.dumps(data), encoding="utf-8")
        self.snapshot = dict(scope="READ_ONLY_CRYPTO_MONITOR_V1", independent_wallets=True,
                             orders_sent=0, provider_requests=0,
                             checked_at="2026-12-29T14:31:00+00:00",
                             engines=[dict(id=str(self.work), work=str(self.work), label="NASOS",
                                           live_trading_enabled=False, container=self.name,
                                           capture_error="NATIVE_PermissionError")])

    def metadata(self, names):
        self.assertEqual(names, {self.name})
        return {self.name: dict(name=self.name, running=False, state="created", user="1000:1000",
                                root_read_only=True, exit_code=0, oom=False,
                                mounts=[dict(Type="bind", Source=str(self.work),
                                             Destination="/paper", RW=False)])}

    def test_metadata_only_and_no_file_modification(self):
        before = {p: p.read_bytes() for p in self.work.iterdir()}
        r = review(self.snapshot, self.base, inspect=self.metadata)
        w = r["wallets"][0]
        self.assertEqual(w["status"], "STATIC_CONTAINER_CONFIGURATION_RECORDED")
        self.assertEqual(w["wallet_mounts_configured_read_only"], 1)
        self.assertEqual(w["configured_user"], "1000:1000")
        self.assertEqual(w["current_capture_error"], "NATIVE_PermissionError")
        self.assertFalse(r["worker_changes_authorized"])
        self.assertNotIn("Source", w["mounts"][0])
        self.assertEqual(before, {p: p.read_bytes() for p in self.work.iterdir()})

    def test_unverified_live_configuration_never_inspected(self):
        (self.work / "config.json").write_text('{"dry_run":false}', encoding="utf-8")
        result = review(self.snapshot, self.base, inspect=lambda _: self.fail("inspect invoked"))
        self.assertEqual(result["wallets"][0]["status"], "PAPER_WALLET_UNVERIFIED")

    def test_snapshot_forged_container_never_inspected(self):
        self.snapshot["engines"][0]["container"] = "atlas-other"
        r = review(self.snapshot, self.base, inspect=lambda _: self.fail("inspect invoked"))
        self.assertEqual(r["wallets"][0]["status"], "PAPER_WALLET_UNVERIFIED")

    def test_missing_docker_inspection_is_not_permission_evidence(self):
        r = review(self.snapshot, self.base, inspect=lambda _: {})
        self.assertEqual(r["wallets"][0]["status"], "CONTAINER_INSPECTION_UNAVAILABLE")

    def test_windows_docker_desktop_exact_paths(self):
        work = PureWindowsPath("C:/Users/example/Wallet")
        self.assertEqual(_source_relation("/run/desktop/mnt/host/c/Users/example/Wallet", work),
                         "EXACT_WALLET_PATH")
        self.assertEqual(_source_relation("/other/Users/example/Wallet", work),
                         "OTHER_PATH_OR_UNVERIFIED")

    def test_docker_command_is_inspect_only(self):
        stdout = json.dumps(dict(name="/" + self.name, running=False))
        with patch("tools.atlas_pr163_crypto_permission_review.shutil.which", return_value="docker"), \
             patch("tools.atlas_pr163_crypto_permission_review.subprocess.run",
                   return_value=SimpleNamespace(stdout=stdout)) as command:
            self.assertIn(self.name, inspect_containers({self.name}))
            args = command.call_args.args[0]
            self.assertEqual(args[:5], ["docker", "inspect", "--type", "container", "--format"])
            self.assertEqual(args[-1], self.name)
            self.assertNotIn(".Config.Env", args[5])
            self.assertNotIn(".Config.Cmd", args[5])

    def test_optional_log_classifier_redacts_raw_messages(self):
        raw = "PermissionError: /private/path\nAPI_SECRET=example\nSIGTERM\n"
        with patch("tools.atlas_pr163_crypto_permission_review.shutil.which", return_value="docker"), \
             patch("tools.atlas_pr163_crypto_permission_review.subprocess.run",
                   return_value=SimpleNamespace(stdout=raw, stderr="database is locked", returncode=0)) as command:
            result = read_log_evidence(self.name)
            self.assertEqual(result["matched_line_counts"], {
                "PERMISSION_ERROR":1, "PROCESS_TERMINATION":1, "SQLITE_ERROR":1})
            self.assertFalse(result["cause_proven"])
            self.assertNotIn("API_SECRET", json.dumps(result))
            self.assertNotIn("/private/path", json.dumps(result))
            self.assertEqual(command.call_args.args[0], ["docker", "logs", "--tail", "150", self.name])

    def test_failed_log_command_is_not_worker_permission_proof(self):
        with patch("tools.atlas_pr163_crypto_permission_review.shutil.which", return_value="docker"), \
             patch("tools.atlas_pr163_crypto_permission_review.subprocess.run",
                   return_value=SimpleNamespace(stdout="", stderr="permission denied", returncode=1)):
            self.assertEqual(read_log_evidence(self.name), {"status":"LOG_ACCESS_UNAVAILABLE"})

    def test_optional_logs_only_for_verified_stopped_wallet(self):
        calls = []
        def read(name):
            calls.append(name)
            return {"status":"NO_RETAINED_LOG_TAIL"}
        result = review(self.snapshot, self.base, inspect=self.metadata, log_reader=read)
        self.assertEqual(calls, [self.name])
        self.assertEqual(result["wallets"][0]["log_evidence"]["status"], "NO_RETAINED_LOG_TAIL")
        calls.clear()
        def running(names):
            rows = self.metadata(names)
            rows[self.name].update(running=True, state="running")
            return rows
        review(self.snapshot, self.base, inspect=running, log_reader=read)
        self.assertEqual(calls, [])
        self.snapshot["engines"][0]["container"] = "atlas-other"
        review(self.snapshot, self.base, inspect=self.metadata, log_reader=read)
        self.assertEqual(calls, [])

    def test_state_error_and_times_are_bounded_metadata(self):
        def metadata(names):
            rows = self.metadata(names)
            rows[self.name].update(state_error="permission denied: /sensitive/path",
                started_at="2026-12-29T10:00:00Z", finished_at="0001-01-01T00:00:00Z")
            return rows
        wallet = review(self.snapshot, self.base, inspect=metadata)["wallets"][0]
        self.assertEqual(wallet["state_error_categories"], {"PERMISSION_ERROR":1})
        self.assertEqual(wallet["started_at"], "2026-12-29T10:00:00+00:00")
        self.assertIsNone(wallet["finished_at"])
        self.assertNotIn("/sensitive/path", json.dumps(wallet))


if __name__ == "__main__":
    unittest.main()
