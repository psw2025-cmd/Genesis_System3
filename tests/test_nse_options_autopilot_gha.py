"""Regression & negative-control tests for the FREE GitHub Actions NSE_Options_Autopilot runner."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import openpyxl

from scripts.nse_options_autopilot_gha import (
    IST,
    check_nse_calendar,
    check_safety_locks,
    evaluate_12_data_health_gates,
    resolve_phase,
    run_autopilot,
    verify_or_build_eod_ledger,
)


def _safe_env() -> dict[str, str]:
    return {
        "ANALYZE_MODE": "1",
        "PAPER_MODE": "1",
        "LIVE_TRADING_ENABLED": "0",
        "SYSTEM3_LIVE_TRADING_ALLOWED": "0",
        "AUTO_EXECUTE_TRADES": "0",
        "LIVE_ORDER_AUTHORITY": "0",
        "ORDER_PLACEMENT_ALLOWED": "false",
    }


def test_cron_to_phase_exact_utc_mapping() -> None:
    assert resolve_phase(schedule_cron="15 3 * * 1-5") == "premarket"
    assert resolve_phase(schedule_cron="50,55 3 * * 1-5") == "intraday"
    assert resolve_phase(schedule_cron="*/5 4-8 * * 1-5") == "intraday"
    assert resolve_phase(schedule_cron="0-40/5 9 * * 1-5") == "intraday"
    assert resolve_phase(schedule_cron="45 9 * * 1-5") == "squareoff"
    assert resolve_phase(schedule_cron="5 10 * * 1-5") == "eod"


def test_skip_weekends_and_nse_2026_holidays_including_christmas() -> None:
    # Saturday Dec 5, 2026
    sat = dt.datetime(2026, 12, 5, 10, 0, tzinfo=IST)
    c_sat = check_nse_calendar(sat)
    assert c_sat["is_trading_day"] is False
    assert c_sat["reason"] == "WEEKEND"

    # Christmas Dec 25, 2026 (Friday)
    xmas = dt.datetime(2026, 12, 25, 10, 0, tzinfo=IST)
    c_xmas = check_nse_calendar(xmas)
    assert c_xmas["is_trading_day"] is False
    assert c_xmas["reason"] == "NSE_OFFICIAL_HOLIDAY"
    assert c_xmas["holiday_name"] == "Christmas"

    # Normal trading day Dec 2, 2026 (Wednesday)
    wed = dt.datetime(2026, 12, 2, 10, 0, tzinfo=IST)
    c_wed = check_nse_calendar(wed)
    assert c_wed["is_trading_day"] is True


def test_safety_lock_negative_controls_fail_closed() -> None:
    bad_env = _safe_env()
    bad_env["LIVE_TRADING_ENABLED"] = "1"
    s = check_safety_locks(bad_env)
    assert s["ok"] is False
    assert any("LIVE_TRADING_ENABLED" in v for v in s["violations"])

    bad_env2 = _safe_env()
    bad_env2["ANALYZE_MODE"] = "0"
    s2 = check_safety_locks(bad_env2)
    assert s2["ok"] is False


def test_12_data_health_gates_fail_closed_on_breaches() -> None:
    safety = check_safety_locks(_safe_env())
    cal = check_nse_calendar(dt.datetime(2026, 12, 2, 10, 0, tzinfo=IST))

    # Latency > 2.0s must halt
    g_lat = evaluate_12_data_health_gates(safety=safety, calendar=cal, feed_latency_sec=2.5)
    assert g_lat["halt_trading"] is True

    # Drawdown reaching -6250.00 INR must halt
    g_dd = evaluate_12_data_health_gates(safety=safety, calendar=cal, daily_realized_pnl_inr=-6250.00)
    assert g_dd["halt_trading"] is True

    # VIX out of bounds must halt
    g_vix = evaluate_12_data_health_gates(safety=safety, calendar=cal, india_vix=42.0)
    assert g_vix["halt_trading"] is True

    # Degraded multiquotes / incomplete chain / orderbook drift must halt
    g_mq = evaluate_12_data_health_gates(
        safety=safety,
        calendar=cal,
        option_chain_complete=False,
        multiquotes_degraded=True,
        orderbook_drift_count=2,
    )
    assert g_mq["halt_trading"] is True
    assert len(g_mq["hard_breaches"]) == 3


def test_eod_ledger_zero_formula_errors_and_negative_control(tmp_path: Path) -> None:
    res = verify_or_build_eod_ledger(tmp_path, now_str="2026-12-02 15:35:00 IST")
    assert res["excel_status"] == "PASS"
    assert res["formula_errors"] == 0
    assert res["formula_count"] >= 4
    assert Path(res["db_path"]).is_file()
    assert Path(res["csv_path"]).is_file()
    assert Path(res["xlsx_path"]).is_file()

    # Negative control: inject a #DIV/0! error into Trade_Log and confirm audit catches it
    wb = openpyxl.load_workbook(res["xlsx_path"])
    wb["Trade_Log"]["J2"] = "#DIV/0!"
    wb.save(res["xlsx_path"])
    res_bad = verify_or_build_eod_ledger(tmp_path, now_str="2026-12-02 15:36:00 IST")
    assert res_bad["excel_status"] == "FAIL"
    assert res_bad["formula_errors"] >= 1


def test_dry_run_end_to_end_zero_live_orders_and_holiday_skip(tmp_path: Path) -> None:
    # Holiday skip without force_dry_run
    xmas = dt.datetime(2026, 12, 25, 9, 30, tzinfo=IST)
    code_h, rep_h = run_autopilot(
        phase="intraday",
        dry_run=False,
        force_dry_run=False,
        out_dir=tmp_path / "xmas",
        env=_safe_env(),
        when_ist=xmas,
    )
    assert code_h == 0
    assert rep_h["status"] == "SKIPPED_MARKET_HOLIDAY_OR_WEEKEND"
    assert rep_h["real_order_calls"] == 0
    assert rep_h["cloud_cost_inr"] == 0.0

    # Dry-run on trading day
    wed = dt.datetime(2026, 12, 2, 15, 35, tzinfo=IST)
    code_d, rep_d = run_autopilot(
        phase="dry-run",
        dry_run=True,
        force_dry_run=True,
        out_dir=tmp_path / "dry",
        env=_safe_env(),
        when_ist=wed,
    )
    assert code_d == 0
    assert rep_d["status"] == "DRY_RUN_PASS"
    assert rep_d["real_order_calls"] == 0
    assert rep_d["cloud_cost_inr"] == 0.0
    assert rep_d["order_pipe"] == "/api/v1/placesmartorder"
    assert rep_d["ledger"]["formula_errors"] == 0
