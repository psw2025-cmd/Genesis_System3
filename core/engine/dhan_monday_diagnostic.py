"""
Dhan Index Options - Monday Morning Pre-Market Diagnostic

Runs comprehensive pre-market diagnostics before trading.
SAFE MODE ONLY - Read-only checks, no actions.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

PROJECT_ROOT = Path(__file__).parent.parent.parent


def run_pre_market_diagnostic() -> Dict[str, Any]:
    """
    Run comprehensive pre-market diagnostic.

    Returns:
        Dict with diagnostic results
    """
    print("=== DHAN INDEX OPTIONS - MONDAY MORNING PRE-MARKET DIAGNOSTIC ===")
    print("[INFO] SAFE MODE - Read-only checks only\n")

    diagnostics = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": {},
        "status": "PASS",
        "warnings": [],
        "errors": [],
        "ready_for_trading": False,
        "evidence_scope": "LOCAL_CONFIG_AND_FILE_EXISTENCE_ONLY",
    }

    # Check 1: Models exist
    models_dir = PROJECT_ROOT / "core" / "models" / "dhan"
    models = list(models_dir.glob("*_model.pkl")) if models_dir.exists() else []
    diagnostics["checks"]["models"] = {
        "status": "PASS" if len(models) == 5 else "FAIL",
        "count": len(models),
        "expected": 5,
    }
    if len(models) != 5:
        diagnostics["errors"].append(f"Expected 5 models, found {len(models)}")

    # Check 2: Configuration
    try:
        from core.engine.dhan_automation_config import AUTOMATION_CONFIG
        from core.engine.dhan_trade_config import DEFAULT_THRESHOLDS

        safe_automation = AUTOMATION_CONFIG.auto_execute_trades is False
        diagnostics["checks"]["config"] = {
            "status": "PASS" if safe_automation else "FAIL",
            "confidence": DEFAULT_THRESHOLDS.min_confidence,
            "score": DEFAULT_THRESHOLDS.min_abs_score,
            "auto_execute": AUTOMATION_CONFIG.auto_execute_trades,
            "auto_pnl": AUTOMATION_CONFIG.auto_simulate_pnl,
        }
        if not safe_automation:
            diagnostics["errors"].append("AUTO-EXECUTE MUST BE BOOLEAN FALSE")
    except Exception as e:
        diagnostics["checks"]["config"] = {"status": "FAIL", "error_type": type(e).__name__}
        diagnostics["errors"].append("Config check failed; trading readiness not proven")

    # Check 3: Ultra-Mode status
    try:
        # The legacy loader creates directories on import and silently replaces
        # corrupt JSON with defaults. Inspect the file directly without writes.
        config_path = PROJECT_ROOT / "storage" / "config" / "ultramode_config.json"
        config = {}
        if config_path.exists():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            if not isinstance(config, dict):
                raise ValueError("Ultra-Mode configuration must be an object")
        expected_flags = {
            "read_only_mode": True,
            "emergency_stop_enabled": True,
            "live_execution_enabled": False,
            "auto_trade_execution": False,
            "auto_threshold_update": False,
            "auto_model_retrain": False,
            "auto_pnl_simulation": False,
        }
        flags = {name: config.get(name, default) for name, default in expected_flags.items()}
        safe_ultramode = all(flags[name] is expected for name, expected in expected_flags.items())
        diagnostics["checks"]["ultramode"] = {
            "status": "PASS" if safe_ultramode else "FAIL",
            "read_only": flags["read_only_mode"],
            "auto_trade": flags["auto_trade_execution"],
            "flags": flags,
            "source": "CONFIG_FILE" if config_path.exists() else "SAFE_DEFAULTS",
        }
        if not safe_ultramode:
            diagnostics["errors"].append("ULTRA-MODE NOT IN SAFE MODE")
    except Exception as e:
        diagnostics["checks"]["ultramode"] = {"status": "FAIL", "error_type": type(e).__name__}
        diagnostics["errors"].append("Ultra-Mode configuration could not be verified")

    # Check 4: Data files
    signals_csv = PROJECT_ROOT / "storage" / "live" / "dhan_index_ai_signals.csv"
    diagnostics["checks"]["data_files"] = {
        "status": "PASS" if signals_csv.is_file() else "WARN",
        "signals_exists": signals_csv.is_file(),
        "freshness_verified": False,
    }
    if not signals_csv.is_file():
        diagnostics["warnings"].append("Signals CSV is missing; data freshness not verified")

    # Check 5: This local diagnostic does not perform authenticated broker reads.
    diagnostics["checks"]["broker"] = {
        "status": "UNKNOWN",
        "available": None,
        "reason": "Dhan connectivity not checked; no broker API was called",
    }
    diagnostics["warnings"].append("Dhan broker connectivity and market freshness are NOT PROVEN")

    statuses = {check["status"] for check in diagnostics["checks"].values()}
    diagnostics["status"] = "FAIL" if "FAIL" in statuses else "WARN" if statuses - {"PASS"} else "PASS"

    # Print results
    print("=== DIAGNOSTIC RESULTS ===\n")
    for check_name, check_result in diagnostics["checks"].items():
        status_icon = {"PASS": "[OK]", "WARN": "[WARN]", "FAIL": "[FAIL]"}.get(
            check_result.get("status"), "[UNKNOWN]"
        )
        print(f"{status_icon} {check_name.upper()}: {check_result.get('status', 'UNKNOWN')}")

    if diagnostics["warnings"]:
        print("\n=== WARNINGS ===")
        for warning in diagnostics["warnings"]:
            print(f"[WARN] {warning}")

    if diagnostics["errors"]:
        print("\n=== ERRORS ===")
        for error in diagnostics["errors"]:
            print(f"[ERROR] {error}")

    print(f"\n=== OVERALL STATUS: {diagnostics['status']} ===")

    return diagnostics


def main() -> int:
    """Return 1 for failed checks or 2 for incomplete readiness evidence."""
    result = run_pre_market_diagnostic()

    if result["status"] == "FAIL":
        print("\n[FAIL] DIAGNOSTIC FAILED - FIX ERRORS ABOVE")
        return 1
    print("\n[WARN] DIAGNOSTIC INCOMPLETE - TRADING READINESS NOT PROVEN")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
