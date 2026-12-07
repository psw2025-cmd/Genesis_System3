"""Unit and negative-control tests for cloud-only filtered option fetch."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from scripts.cloud_filtered_option_fetch import (
    assert_not_local_c_drive,
    check_safety_locks,
    filter_liquid_contracts,
    main,
)


def test_safety_locks_pass_under_paper_analyze_defaults():
    res = check_safety_locks(
        {
            "ANALYZE_MODE": "1",
            "PAPER_MODE": "1",
            "LIVE_TRADING_ENABLED": "0",
            "SYSTEM3_LIVE_TRADING_ALLOWED": "0",
            "AUTO_EXECUTE_TRADES": "0",
            "LIVE_ORDER_AUTHORITY": "0",
        }
    )
    assert res["ok"] is True
    assert res["violations"] == []


@pytest.mark.parametrize(
    "bad_env",
    [
        {"ANALYZE_MODE": "0", "PAPER_MODE": "1"},
        {"ANALYZE_MODE": "1", "PAPER_MODE": "0"},
        {"ANALYZE_MODE": "1", "PAPER_MODE": "1", "LIVE_TRADING_ENABLED": "1"},
        {"ANALYZE_MODE": "1", "PAPER_MODE": "1", "LIVE_ORDER_AUTHORITY": "1"},
        {"ANALYZE_MODE": "1", "PAPER_MODE": "1", "AUTO_EXECUTE_TRADES": "true"},
    ],
)
def test_safety_locks_fail_closed_on_live_flag(bad_env):
    res = check_safety_locks(bad_env)
    assert res["ok"] is False
    assert len(res["violations"]) >= 1


@pytest.mark.parametrize("bad_path", [r"C:\openalgo\audit_results\full_options", r"c:/temp/options", "/mnt/c/options"])
def test_blocks_local_c_drive_writes(bad_path):
    with pytest.raises(ValueError, match="CLOUD_ONLY_VIOLATION"):
        assert_not_local_c_drive(bad_path)


def test_filter_liquid_contracts_enforces_atm_plus_minus_10_and_two_expiries():
    as_of = dt.date(2026, 12, 7)
    expiries = [
        dt.date(2026, 12, 3),   # expired -> must be dropped
        dt.date(2026, 12, 10),  # current -> keep
        dt.date(2026, 12, 17),  # next -> keep
        dt.date(2027, 3, 25),   # far dated -> must be dropped
    ]
    raw = []
    for exp in expiries:
        for offset in range(-25, 26):
            strike = 24500.0 + offset * 50.0
            for opt in ("CE", "PE"):
                raw.append(
                    {
                        "symbol": f"NIFTY{exp.isoformat()}{int(strike)}{opt}",
                        "name": "NIFTY",
                        "exchange": "NFO",
                        "expiry": exp.isoformat(),
                        "strike": strike,
                        "type": opt,
                    }
                )
    # Add an illiquid non-allowed symbol that must be dropped
    raw.append(
        {
            "symbol": "ILLIQUID10DEC26100CE",
            "name": "ILLIQUIDXYZ",
            "exchange": "NFO",
            "expiry": "2026-12-10",
            "strike": 100.0,
            "type": "CE",
        }
    )

    filtered, stats = filter_liquid_contracts(
        raw,
        {"NIFTY": 24500.0},
        atm_strikes_each_side=10,
        expiries_per_symbol=2,
        as_of_date=as_of,
    )

    # 21 strikes (ATM +/- 10) * 2 sides (CE/PE) * 2 expiries = 84 contracts
    assert len(filtered) == 84
    assert stats["per_symbol"]["NIFTY"]["expiries_kept"] == ["2026-12-10", "2026-12-17"]
    strikes = {r["strike"] for r in filtered}
    assert min(strikes) == 24000.0
    assert max(strikes) == 25000.0
    assert all(r["name"] == "NIFTY" for r in filtered)


def test_cli_dry_run_writes_manifest_and_csv(tmp_path: Path, monkeypatch):
    # Use a relative path inside cwd so assert_not_local_c_drive allows it on Windows test runners
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANALYZE_MODE", "1")
    monkeypatch.setenv("PAPER_MODE", "1")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "0")
    monkeypatch.setenv("SYSTEM3_LIVE_TRADING_ALLOWED", "0")
    monkeypatch.setenv("AUTO_EXECUTE_TRADES", "0")
    monkeypatch.setenv("LIVE_ORDER_AUTHORITY", "0")

    rc = main(["--out-dir", "cloud_out/filtered_options", "--dry-run"])
    assert rc == 0

    out_dir = tmp_path / "cloud_out" / "filtered_options"
    csv_files = list(out_dir.glob("filtered_options_atm10_*.csv"))
    json_files = list(out_dir.glob("filtered_options_manifest_*.json"))
    assert len(csv_files) == 1
    assert len(json_files) == 1

    manifest = json.loads(json_files[0].read_text(encoding="utf-8"))
    assert manifest["safety_locks"]["ok"] is True
    assert manifest["safety_locks"]["live_trading_enabled"] is False
    # 5 indices * 2 expiries * 21 strikes * 2 sides = 420 contracts (vs 1530 raw in fixture)
    assert manifest["filter_stats"]["filtered_contracts_output"] == 420
    assert manifest["filter_stats"]["reduction_pct"] > 70.0


def test_dhan_sm_expiry_date_schema_parses_nonzero_contracts(monkeypatch):
    """Regression test: Dhan detailed scrip master uses SM_EXPIRY_DATE (not SEM_EXPIRY_DATE)."""
    from scripts import cloud_filtered_option_fetch as mod

    sample_csv = (
        "EXCH_ID,SEGMENT,SECURITY_ID,INSTRUMENT,UNDERLYING_SYMBOL,SYMBOL_NAME,SM_EXPIRY_DATE,STRIKE_PRICE,OPTION_TYPE,LOT_SIZE\n"
        "NSE,D,1001,OPTIDX,NIFTY,NIFTY-Dec2026-24500-CE,2026-12-08,24500.0,CE,75\n"
        "NSE,D,1002,OPTIDX,NIFTY,NIFTY-Dec2026-24500-PE,2026-12-08,24500.0,PE,75\n"
    )

    class _Resp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return sample_csv.encode("utf-8")

    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda req, timeout=60: _Resp())
    rows = mod.fetch_dhan_scrip_master_options()
    assert len(rows) == 2
    assert rows[0]["expiry"] == "2026-12-08"
    filtered, stats = filter_liquid_contracts(rows, {"NIFTY": 24500.0}, as_of_date=dt.date(2026, 12, 7))
    assert len(filtered) == 2
    assert stats["underlyings_matched"] == 1

