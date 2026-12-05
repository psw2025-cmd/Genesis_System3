"""Regression tests: health recovery must never fabricate a healthy heartbeat."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.engine import system3_auto_heal_orchestrator as heal


class HeartbeatTruthTests(unittest.TestCase):
    def test_missing_heartbeat_is_not_created(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "heartbeat.json"
            with patch.object(heal, "HEARTBEAT_FILE", path):
                engine = heal.AutoHealOrchestrator()
                self.assertIsNotNone(engine.detect_missing_heartbeat())
                self.assertFalse(engine.heal_heartbeat())
                self.assertFalse(path.exists(), "Recovery must not manufacture a healthy heartbeat")
                self.assertIn("HEARTBEAT_NOT_VERIFIED", engine.healing_report["errors"])
                self.assertEqual(engine.healing_report["actions_taken"][-1]["action"], "ALERT_ONLY")

    def test_stale_heartbeat_is_immutable(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "heartbeat.json"
            original = json.dumps({"timestamp": "2000-01-01T00:00:00", "status": "stopped"})
            path.write_text(original, encoding="utf-8")
            with patch.object(heal, "HEARTBEAT_FILE", path):
                engine = heal.AutoHealOrchestrator()
                self.assertIsNotNone(engine.detect_missing_heartbeat())
                self.assertFalse(engine.heal_heartbeat())
                self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_no_heartbeat_issue_when_recent_producer_timestamp(self):
        from datetime import datetime
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "heartbeat.json"
            path.write_text(json.dumps({"timestamp": datetime.now().isoformat(), "status": "running"}))
            with patch.object(heal, "HEARTBEAT_FILE", path):
                self.assertIsNone(heal.AutoHealOrchestrator().detect_missing_heartbeat())


if __name__ == "__main__":
    unittest.main()
