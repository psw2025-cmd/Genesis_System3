"""A read-only diagnostic exception must not admit execution/configuration files."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class DiagnosticScopeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        source = Path(__file__).resolve().parents[1] / ".github/scripts/root_architecture_gate.py"
        spec = importlib.util.spec_from_file_location("architecture_gate_under_test", source)
        self.gate = importlib.util.module_from_spec(spec)
        with patch.object(Path, "cwd", return_value=Path(self.temp.name)):
            spec.loader.exec_module(self.gate)

    def test_exact_read_only_diagnostic_is_allowed(self):
        result = self.gate.check_protected_paths_not_changed(["core/engine/dhan_monday_diagnostic.py"])
        self.assertEqual(result["status"], "PASS")

    def test_execution_and_configuration_paths_remain_protected(self):
        paths = [
            "core/engine/dhan_trade_config.py",
            "core/engine/dhan_automation_config.py",
            "core/engine/dhan_ultramode_prep.py",
            "core/engine/order_executor.py",
            "services/orders.py",
            "brokers/dhan.py",
            "core/models/model.pkl",
        ]
        result = self.gate.check_protected_paths_not_changed(paths)
        self.assertEqual(result["status"], "FAIL")
        self.assertEqual(result["violations"], paths)

    def test_exception_is_not_a_prefix_allowance(self):
        paths = [
            "core/engine/dhan_monday_diagnostic.py.extra",
            "core/engine/dhan_monday_diagnostic.py/order.py",
        ]
        self.assertEqual(self.gate.check_protected_paths_not_changed(paths)["violations"], paths)


if __name__ == "__main__":
    unittest.main()
