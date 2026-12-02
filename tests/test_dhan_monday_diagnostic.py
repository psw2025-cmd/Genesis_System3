"""Offline regressions; fixtures never establish broker or market readiness."""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1] / "core/engine/dhan_monday_diagnostic.py"
SPEC = importlib.util.spec_from_file_location("diagnostic_under_test", SOURCE)
diagnostic = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(diagnostic)


class PreMarketDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.automation = types.ModuleType("core.engine.dhan_automation_config")
        self.automation.AUTOMATION_CONFIG = types.SimpleNamespace(
            auto_execute_trades=False, auto_simulate_pnl=False
        )
        thresholds = types.ModuleType("core.engine.dhan_trade_config")
        thresholds.DEFAULT_THRESHOLDS = types.SimpleNamespace(min_confidence=0.8, min_abs_score=0.3)
        ultra = types.ModuleType("core.engine.dhan_ultramode_prep")
        def legacy_loader():
            (self.root / "storage/config").mkdir(parents=True, exist_ok=True)
            return types.SimpleNamespace(read_only_mode=True, auto_trade_execution=False)

        ultra.load_ultramode_config = legacy_loader
        self.modules = {
            "core.engine.dhan_automation_config": self.automation,
            "core.engine.dhan_trade_config": thresholds,
            "core.engine.dhan_ultramode_prep": ultra,
        }
        self.addCleanup(patch.stopall)
        patch.object(diagnostic, "PROJECT_ROOT", self.root).start()
        patch.dict(sys.modules, self.modules).start()

    def local_files(self):
        models = self.root / "core/models/dhan"
        models.mkdir(parents=True)
        for index in range(5):
            (models / f"fixture_{index}_model.pkl").touch()
        signals = self.root / "storage/live/dhan_index_ai_signals.csv"
        signals.parent.mkdir(parents=True)
        signals.write_text("fixture_only\n", encoding="ascii")

    def config(self, payload):
        path = self.root / "storage/config/ultramode_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def run_check(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return diagnostic.run_pre_market_diagnostic()

    def test_missing_models_fail_overall(self):
        self.assertEqual(self.run_check()["status"], "FAIL")

    def test_unchecked_broker_never_proves_readiness(self):
        self.local_files()
        result = self.run_check()
        self.assertEqual(result["status"], "WARN")
        self.assertEqual(result["checks"]["broker"]["status"], "UNKNOWN")
        self.assertIs(result["ready_for_trading"], False)

    def test_missing_signals_are_explicit(self):
        self.local_files()
        (self.root / "storage/live/dhan_index_ai_signals.csv").unlink()
        result = self.run_check()
        self.assertEqual(result["checks"]["data_files"]["status"], "WARN")
        self.assertTrue(any("signals" in warning.lower() for warning in result["warnings"]))

    def test_live_execution_flag_fails(self):
        self.local_files()
        self.config({"live_execution_enabled": True})
        self.assertEqual(self.run_check()["status"], "FAIL")

    def test_non_boolean_safety_flags_fail_closed(self):
        self.local_files()
        for flag, bad_value in (("read_only_mode", "false"), ("auto_trade_execution", 0),
                                ("live_execution_enabled", "false"), ("emergency_stop_enabled", 1)):
            with self.subTest(flag=flag):
                self.config({flag: bad_value})
                self.assertEqual(self.run_check()["status"], "FAIL")

    def test_automation_configuration_requires_boolean_false(self):
        self.local_files()
        for value in (True, "false", 0, None):
            with self.subTest(value=value):
                self.automation.AUTOMATION_CONFIG.auto_execute_trades = value
                result = self.run_check()
                self.assertEqual(result["status"], "FAIL")
                self.assertEqual(result["checks"]["config"]["status"], "FAIL")

    def test_exception_payload_is_not_printed_or_returned(self):
        class BrokenConfig:
            @property
            def auto_execute_trades(self):
                raise RuntimeError("fixture-private-token-\U0001f680")

        self.automation.AUTOMATION_CONFIG = BrokenConfig()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = diagnostic.run_pre_market_diagnostic()
        self.assertEqual(result["status"], "FAIL")
        self.assertNotIn("fixture-private-token", output.getvalue() + json.dumps(result))

    def test_corrupt_ultramode_config_is_not_safe_defaults(self):
        self.local_files()
        path = self.config({})
        path.write_text("{broken", encoding="ascii")
        self.assertEqual(self.run_check()["status"], "FAIL")

    def test_non_object_ultramode_config_fails(self):
        self.local_files()
        self.config([])
        self.assertEqual(self.run_check()["status"], "FAIL")

    def test_read_only_check_does_not_create_config_directory(self):
        self.local_files()
        self.assertFalse((self.root / "storage/config").exists())
        self.run_check()
        self.assertFalse((self.root / "storage/config").exists())

    def test_timestamp_is_timezone_aware(self):
        self.assertIsNotNone(datetime.fromisoformat(self.run_check()["timestamp"]).tzinfo)

    def test_ascii_and_windows_console_output(self):
        self.local_files()
        for encoding in ("ascii", "cp1252"):
            with self.subTest(encoding=encoding):
                data = io.BytesIO()
                console = io.TextIOWrapper(data, encoding=encoding, errors="strict")
                with contextlib.redirect_stdout(console):
                    result = diagnostic.run_pre_market_diagnostic()
                    console.flush()
                self.assertFalse(result["ready_for_trading"])
                self.assertIn(b"DHAN", data.getvalue())
                console.detach()

    def test_failed_diagnostic_has_nonzero_cli_result(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(diagnostic.main(), 1)

    def test_incomplete_diagnostic_never_prints_ready(self):
        self.local_files()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(diagnostic.main(), 2)
        self.assertNotIn("SYSTEM READY", output.getvalue())
        self.assertIn("NOT PROVEN", output.getvalue())

    def test_real_script_entrypoint_exits_nonzero_without_runtime_evidence(self):
        # An isolated copy has no models/config/runtime. Test the actual __main__
        # guard instead of treating a returned integer as a process exit code.
        script = self.root / "diagnostic.py"
        script.write_bytes(SOURCE.read_bytes())
        result = subprocess.run(
            [sys.executable, "-I", str(script)], cwd=self.root,
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("SYSTEM READY", result.stdout)


if __name__ == "__main__":
    unittest.main()
