"""Watchdog regression: failed or unproven checks never report GREEN."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from scripts import system3_self_healing_watchdog as watchdog


class WatchdogTruthTests(unittest.TestCase):
    def check(self, statuses, expected, exit_code):
        funcs = (
            "check_broker_token",
            "check_scheduler_config",
            "check_gain_rank_today",
            "check_disk_pressure",
            "check_validation_freshness",
        )
        with tempfile.TemporaryDirectory() as directory:
            outfile = Path(directory) / "alert.json"
            patches = [
                patch.object(watchdog, name, return_value={
                    "check": name, "status": status, "detail": "fixture"
                })
                for name, status in zip(funcs, statuses)
            ]
            with patch.object(watchdog, "ALERT_FILE", outfile):
                for p in patches:
                    p.start()
                try:
                    actual = watchdog.main()
                finally:
                    for p in reversed(patches):
                        p.stop()
            payload = json.loads(outfile.read_text(encoding="utf-8"))
            self.assertEqual(actual, exit_code)
            self.assertEqual(payload["overall"], expected)
            self.assertEqual(payload["unresolved_checks"], [
                func for func, status in zip(funcs, statuses) if status != "OK"
            ])

    def test_all_ok(self):
        self.check(["OK"] * 5, "OK", 0)

    def test_missing_validation_directory_blocks_green(self):
        self.check(["OK", "OK", "OK", "OK", "MISSING"], "CRITICAL", 1)

    def test_token_error_blocks_green(self):
        self.check(["ERROR", "OK", "OK", "OK", "OK"], "CRITICAL", 1)

    def test_empty_validation_directory_blocks_green(self):
        self.check(["OK", "OK", "OK", "OK", "EMPTY"], "CRITICAL", 1)

    def test_not_run_yet_is_unknown_not_success(self):
        self.check(["OK", "OK", "NOT_RUN_YET", "OK", "OK"], "NOT_VERIFIED", 1)

    def test_cleanup_attempt_is_not_post_recovery_proof(self):
        self.check(["OK", "OK", "OK", "AUTO_FIXED", "OK"], "NOT_VERIFIED", 1)


if __name__ == "__main__":
    unittest.main()
