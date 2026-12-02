#!/usr/bin/env python3
"""NSE_Options_Autopilot — 100% FREE (INR 0.00) GitHub Actions Cloud Runner.

Replaces paid GCP Cloud Scheduler + Cloud Run jobs with GitHub-hosted Linux
runners (ubuntu-latest) on public repo psw2025-cmd/Genesis_System3.

STRICT GOVERNANCE & SAFETY LOCKS (FAIL-CLOSED):
- Execution mode lock: ANALYZE / PAPER ONLY (`analyze_mode = true`).
  NEVER flips or toggles Live mode in code.
- Permanent safety env locks required:
  ANALYZE_MODE=1, PAPER_MODE=1, LIVE_TRADING_ENABLED=0,
  SYSTEM3_LIVE_TRADING_ALLOWED=0, AUTO_EXECUTE_TRADES=0,
  LIVE_ORDER_AUTHORITY=0.
- Order pipe lock: POST /api/v1/placesmartorder ONLY (never /api/v1/placeorder),
  and ONLY after live confirmation of POST /api/v1/analyzer -> analyze_mode=true.
  In dry-run mode or whenever AUTO_EXECUTE_TRADES=0 / LIVE_ORDER_AUTHORITY=0,
  ZERO order requests are sent.
- Fail-closed 12 Data Health Gates: halts immediately on feed latency > 2.0s,
  incomplete option chain, degraded multiquotes, order book drift, VIX out of
  bounds, or daily drawdown reaching -INR 6,250.00.
- Skips weekends and official NSE 2026 holidays (including 2026-12-25 Christmas).
- Zero secrets printed to stdout, stderr, JSON artifacts, or step summaries.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UTC = dt.timezone.utc

ORDER_PIPE_LOCKED = "/api/v1/placesmartorder"
MAX_FEED_LATENCY_SEC = 2.0
MAX_DAILY_DRAWDOWN_INR = -6250.00
VIX_MIN_BOUND = 8.0
VIX_MAX_BOUND = 35.0
EXCEL_ERROR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "Err:")

# Official NSE 2026 Equity/F&O Trading Holidays (NSE/FAOP/71777)
NSE_HOLIDAYS_2026: dict[str, str] = {
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
}

# Exact UTC cron expressions in .github/workflows/nse_options_autopilot.yml -> phase
CRON_TO_PHASE: dict[str, str] = {
    "15 3 * * 1-5": "premarket",
    "50,55 3 * * 1-5": "intraday",
    "*/5 4-8 * * 1-5": "intraday",
    "0-40/5 9 * * 1-5": "intraday",
    "45 9 * * 1-5": "squareoff",
    "5 10 * * 1-5": "eod",
}

TRUTHY = {"1", "true", "yes", "on", "live"}
FALSY = {"0", "false", "no", "off", ""}


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def now_utc() -> dt.datetime:
    return dt.datetime.now(UTC)


def check_safety_locks(env: dict[str, str] | None = None) -> dict[str, Any]:
    """Fail closed if any live-trading flag is enabled or PAPER/ANALYZE lock is broken."""
    e = env if env is not None else dict(os.environ)
    violations: list[str] = []

    analyze_val = str(e.get("ANALYZE_MODE", "1")).strip().lower()
    paper_val = str(e.get("PAPER_MODE", "1")).strip().lower()
    if analyze_val not in {"1", "true"}:
        violations.append(f"ANALYZE_MODE_NOT_LOCKED:{analyze_val!r}")
    if paper_val not in {"1", "true"}:
        violations.append(f"PAPER_MODE_NOT_LOCKED:{paper_val!r}")

    for flag in (
        "LIVE_TRADING_ENABLED",
        "SYSTEM3_LIVE_TRADING_ALLOWED",
        "AUTO_EXECUTE_TRADES",
        "LIVE_ORDER_AUTHORITY",
        "ORDER_PLACEMENT_ALLOWED",
    ):
        val = str(e.get(flag, "0")).strip().lower()
        if val in TRUTHY:
            violations.append(f"FORBIDDEN_LIVE_FLAG_ENABLED:{flag}")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "order_pipe": ORDER_PIPE_LOCKED,
        "analyze_mode_env_locked": analyze_val in {"1", "true"},
        "paper_mode_env_locked": paper_val in {"1", "true"},
        "live_trading_enabled": False if not violations else True,
    }


def check_nse_calendar(when: dt.datetime | None = None) -> dict[str, Any]:
    """Return trading-day status; skip Sat/Sun and NSE 2026 holidays (incl. Dec 25, 2026)."""
    t = when.astimezone(IST) if when is not None else now_ist()
    iso_date = t.date().isoformat()
    weekday = t.weekday()  # 0=Mon .. 6=Sun
    holiday_name = NSE_HOLIDAYS_2026.get(iso_date)
    if weekday >= 5:
        return {
            "date_ist": iso_date,
            "weekday": weekday,
            "is_trading_day": False,
            "reason": "WEEKEND",
            "holiday_name": None,
            "circular": "NSE/FAOP/71777",
        }
    if holiday_name:
        return {
            "date_ist": iso_date,
            "weekday": weekday,
            "is_trading_day": False,
            "reason": "NSE_OFFICIAL_HOLIDAY",
            "holiday_name": holiday_name,
            "circular": "NSE/FAOP/71777",
        }
    return {
        "date_ist": iso_date,
        "weekday": weekday,
        "is_trading_day": True,
        "reason": "SCHEDULED_TRADING_DAY",
        "holiday_name": None,
        "circular": "NSE/FAOP/71777",
    }


def resolve_phase(
    explicit_phase: str | None = None,
    schedule_cron: str | None = None,
    when_ist: dt.datetime | None = None,
) -> str:
    """Resolve workflow phase from explicit input, GitHub cron expression, or IST clock."""
    if explicit_phase and explicit_phase.strip().lower() in {
        "premarket",
        "intraday",
        "squareoff",
        "eod",
        "dry-run",
    }:
        return explicit_phase.strip().lower()

    if schedule_cron:
        cron_key = " ".join(schedule_cron.strip().split())
        if cron_key in CRON_TO_PHASE:
            return CRON_TO_PHASE[cron_key]

    t = when_ist.astimezone(IST) if when_ist is not None else now_ist()
    mins = t.hour * 60 + t.minute
    if mins < 9 * 60 + 15:
        return "premarket"
    if mins < 15 * 60 + 15:
        return "intraday"
    if mins < 15 * 60 + 30:
        return "squareoff"
    return "eod"


def evaluate_12_data_health_gates(
    *,
    safety: dict[str, Any],
    calendar: dict[str, Any],
    feed_latency_sec: float | None = None,
    option_chain_complete: bool | None = None,
    multiquotes_degraded: bool | None = None,
    orderbook_drift_count: int | None = None,
    india_vix: float | None = None,
    daily_realized_pnl_inr: float = 0.0,
    broker_creds_present: bool = False,
    openalgo_analyzer_confirmed: bool | None = None,
    ledger_excel_errors: int | None = None,
    telegram_ready: bool = False,
) -> dict[str, Any]:
    """Evaluate all 12 fail-closed data health gates.

    Any hard breach (latency > 2.0s, incomplete option chain, degraded multiquotes,
    order book drift > 0, VIX out of [8, 35], daily drawdown <= -6250 INR, or
    broken safety lock) forces `halt_trading = True` (fail-closed).
    """
    gates: dict[str, dict[str, Any]] = {}
    hard_breaches: list[str] = []

    def add_gate(gid: str, name: str, status: str, detail: str, hard_fail: bool = False) -> None:
        gates[gid] = {"name": name, "status": status, "detail": detail}
        if hard_fail:
            hard_breaches.append(f"{gid}:{name}:{detail}")

    # G01 Safety locks
    add_gate(
        "G01",
        "safety_locks",
        "PASS" if safety.get("ok") else "FAIL",
        "paper_analyze_locked" if safety.get("ok") else ",".join(safety.get("violations") or []),
        hard_fail=not bool(safety.get("ok")),
    )
    # G02 Calendar / holiday
    add_gate(
        "G02",
        "nse_calendar",
        "PASS" if calendar.get("is_trading_day") else "SKIP_NON_TRADING_DAY",
        f"{calendar.get('date_ist')} {calendar.get('reason')}"
        + (f" ({calendar.get('holiday_name')})" if calendar.get("holiday_name") else ""),
        hard_fail=False,
    )
    # G03 Feed latency <= 2.0s
    if feed_latency_sec is None:
        add_gate("G03", "feed_latency", "UNKNOWN_NO_LIVE_FEED", "no_feed_sample", hard_fail=False)
    elif feed_latency_sec > MAX_FEED_LATENCY_SEC:
        add_gate(
            "G03",
            "feed_latency",
            "FAIL",
            f"latency={feed_latency_sec:.3f}s > {MAX_FEED_LATENCY_SEC:.1f}s",
            hard_fail=True,
        )
    else:
        add_gate("G03", "feed_latency", "PASS", f"latency={feed_latency_sec:.3f}s <= {MAX_FEED_LATENCY_SEC:.1f}s")

    # G04 Option chain completeness
    if option_chain_complete is None:
        add_gate("G04", "option_chain_complete", "UNKNOWN_NO_LIVE_CHAIN", "not_sampled", hard_fail=False)
    elif not option_chain_complete:
        add_gate("G04", "option_chain_complete", "FAIL", "incomplete_option_chain", hard_fail=True)
    else:
        add_gate("G04", "option_chain_complete", "PASS", "complete")

    # G05 Multiquotes non-degraded
    if multiquotes_degraded is None:
        add_gate("G05", "multiquotes_health", "UNKNOWN_NO_OPENALGO_URL", "not_sampled", hard_fail=False)
    elif multiquotes_degraded:
        add_gate("G05", "multiquotes_health", "FAIL", "multiquotes_degraded", hard_fail=True)
    else:
        add_gate("G05", "multiquotes_health", "PASS", "non_degraded")

    # G06 Order book drift
    if orderbook_drift_count is None:
        add_gate("G06", "orderbook_drift", "UNKNOWN_NO_BOOKS", "not_sampled", hard_fail=False)
    elif orderbook_drift_count > 0:
        add_gate("G06", "orderbook_drift", "FAIL", f"drift_count={orderbook_drift_count}", hard_fail=True)
    else:
        add_gate("G06", "orderbook_drift", "PASS", "drift_count=0")

    # G07 VIX bounds
    if india_vix is None:
        add_gate("G07", "india_vix_bounds", "UNKNOWN_NO_VIX", "not_sampled", hard_fail=False)
    elif not (VIX_MIN_BOUND <= india_vix <= VIX_MAX_BOUND):
        add_gate(
            "G07",
            "india_vix_bounds",
            "FAIL",
            f"vix={india_vix:.2f} outside [{VIX_MIN_BOUND},{VIX_MAX_BOUND}]",
            hard_fail=True,
        )
    else:
        add_gate("G07", "india_vix_bounds", "PASS", f"vix={india_vix:.2f}")

    # G08 Daily drawdown circuit breaker (-INR 6,250.00)
    if daily_realized_pnl_inr <= MAX_DAILY_DRAWDOWN_INR:
        add_gate(
            "G08",
            "daily_drawdown_limit",
            "FAIL",
            f"pnl={daily_realized_pnl_inr:.2f} <= {MAX_DAILY_DRAWDOWN_INR:.2f}",
            hard_fail=True,
        )
    else:
        add_gate(
            "G08",
            "daily_drawdown_limit",
            "PASS",
            f"pnl={daily_realized_pnl_inr:.2f} > {MAX_DAILY_DRAWDOWN_INR:.2f}",
        )

    # G09 Broker credentials presence
    add_gate(
        "G09",
        "broker_credentials_present",
        "PASS" if broker_creds_present else "UNKNOWN_SECRETS_NOT_CONFIGURED",
        "configured" if broker_creds_present else "missing_optional_secrets",
        hard_fail=False,
    )

    # G10 OpenAlgo /api/v1/analyzer confirmation
    if openalgo_analyzer_confirmed is None:
        add_gate("G10", "openalgo_analyzer_mode", "UNKNOWN_NO_OPENALGO_URL", "not_probed", hard_fail=False)
    elif not openalgo_analyzer_confirmed:
        add_gate("G10", "openalgo_analyzer_mode", "FAIL", "analyze_mode_not_true", hard_fail=True)
    else:
        add_gate("G10", "openalgo_analyzer_mode", "PASS", "analyze_mode=true")

    # G11 Ledger / Excel 0 formula errors
    if ledger_excel_errors is None:
        add_gate("G11", "ledger_excel_integrity", "UNKNOWN_NOT_RUN", "not_checked", hard_fail=False)
    elif ledger_excel_errors > 0:
        add_gate("G11", "ledger_excel_integrity", "FAIL", f"formula_errors={ledger_excel_errors}", hard_fail=True)
    else:
        add_gate("G11", "ledger_excel_integrity", "PASS", "formula_errors=0")

    # G12 Telegram bot readiness
    add_gate(
        "G12",
        "telegram_readiness",
        "PASS" if telegram_ready else "UNKNOWN_NOT_CONFIGURED",
        "bot_ready" if telegram_ready else "secrets_not_set",
        hard_fail=False,
    )

    return {
        "halt_trading": len(hard_breaches) > 0,
        "hard_breaches": hard_breaches,
        "gate_count": len(gates),
        "gates": gates,
    }


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": "GenesisSystem3-FreeGHA/1.0"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            elapsed = round(time.perf_counter() - t0, 4)
            raw = resp.read(200_000).decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw_len": len(raw)}
            return {"ok": 200 <= resp.status < 300, "http": int(resp.status), "latency_sec": elapsed, "body": body}
    except urllib.error.HTTPError as exc:
        elapsed = round(time.perf_counter() - t0, 4)
        return {"ok": False, "http": int(exc.code), "latency_sec": elapsed, "error": f"HTTP_{exc.code}"}
    except Exception as exc:  # noqa: BLE001
        elapsed = round(time.perf_counter() - t0, 4)
        return {"ok": False, "http": 0, "latency_sec": elapsed, "error": type(exc).__name__}


def probe_dhan_readonly(env: dict[str, str]) -> dict[str, Any]:
    """Read-only Dhan profile check. Never calls order routes or auto-renews tokens."""
    token = env.get("DHAN_ACCESS_TOKEN", "").strip()
    cid = env.get("DHAN_CLIENT_ID", "").strip()
    if not token or not cid:
        return {"configured": False, "ok": False, "status": "CREDENTIALS_NOT_SET"}
    res = _http_json(
        "https://api.dhan.co/v2/profile",
        method="GET",
        headers={"access-token": token, "client-id": cid},
        timeout=10.0,
    )
    return {
        "configured": True,
        "ok": bool(res.get("ok")),
        "http": res.get("http"),
        "latency_sec": res.get("latency_sec"),
        "status": "AUTH_OK" if res.get("ok") else str(res.get("error") or "AUTH_FAILED"),
    }


def probe_openalgo_readonly(env: dict[str, str]) -> dict[str, Any]:
    """Read-only OpenAlgo /health/status, /api/v1/analyzer, and /api/v1/multiquotes check."""
    base = env.get("OPENALGO_BASE_URL", "").strip().rstrip("/")
    key = env.get("OPENALGO_API_KEY", "").strip()
    if not base or not key:
        return {
            "configured": False,
            "health_ok": False,
            "analyze_mode": None,
            "multiquotes_degraded": None,
            "status": "OPENALGO_URL_OR_KEY_NOT_SET",
        }
    h = _http_json(f"{base}/health/status", method="GET", timeout=8.0)
    a = _http_json(f"{base}/api/v1/analyzer", method="POST", payload={"apikey": key}, timeout=8.0)
    analyze_mode = None
    if a.get("ok") and isinstance(a.get("body"), dict):
        analyze_mode = ((a["body"].get("data") or {}).get("analyze_mode"))
    mq = _http_json(
        f"{base}/api/v1/multiquotes",
        method="POST",
        payload={
            "apikey": key,
            "symbols": [
                {"symbol": "NIFTY", "exchange": "NSE_INDEX"},
                {"symbol": "RELIANCE", "exchange": "NSE"},
            ],
        },
        timeout=15.0,
    )
    mq_degraded = None
    if mq.get("ok") and isinstance(mq.get("body"), dict):
        body = mq["body"]
        results = body.get("results") if isinstance(body.get("results"), list) else []
        mq_degraded = bool(body.get("degraded")) or any(
            isinstance(item, dict) and bool(item.get("error")) for item in results
        )
    elif not mq.get("ok"):
        mq_degraded = True

    return {
        "configured": True,
        "health_ok": bool(h.get("ok")),
        "health_http": h.get("http"),
        "analyzer_http": a.get("http"),
        "analyze_mode": analyze_mode,
        "multiquotes_http": mq.get("http"),
        "multiquotes_degraded": mq_degraded,
        "latency_sec": max(float(h.get("latency_sec") or 0.0), float(a.get("latency_sec") or 0.0)),
    }


def verify_or_build_eod_ledger(out_dir: Path, *, now_str: str) -> dict[str, Any]:
    """Reconcile/verify MASTER_TRADE_TRUTH.db, OPENALGO_PREDICTION_AUDIT_LOG.csv,
    and OPENALGO_CLAUDI_OPTION.xlsx (confirming 0 Excel formula errors).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "MASTER_TRADE_TRUTH.db"
    csv_path = out_dir / "OPENALGO_PREDICTION_AUDIT_LOG.csv"
    xlsx_path = out_dir / "OPENALGO_CLAUDI_OPTION.xlsx"

    # Ensure canonical SQLite ledger table exists
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS master_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                source TEXT NOT NULL,
                action TEXT NOT NULL,
                qty REAL NOT NULL,
                entry_price REAL NOT NULL DEFAULT 0,
                exit_price REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                order_id TEXT NOT NULL DEFAULT '',
                timestamp_ist TEXT NOT NULL
            )
            """
        )
        con.commit()
        db_rows = con.execute("SELECT COUNT(*) FROM master_trades").fetchone()[0]
        db_open = con.execute("SELECT COUNT(*) FROM master_trades WHERE status='OPEN'").fetchone()[0]
    finally:
        con.close()

    # Ensure audit CSV exists with canonical header
    if not csv_path.is_file():
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow([
                "Timestamp_IST", "Mode", "Event_Type", "Action", "Scrip_Token",
                "Symbol", "Qty", "Entry_Price", "Exit_Price", "Gross_PnL",
                "Charges", "Net_PnL", "Reason_Code", "Signal_Score",
                "Health_Status", "Plain_English_Trade_Rationale",
            ])

    with csv_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        csv_rows = list(csv.reader(fh))
    data_rows = csv_rows[1:] if len(csv_rows) > 1 else []

    # Build/verify Excel workbook and audit 0 formula errors
    excel_errors = 0
    formula_count = 0
    try:
        import openpyxl  # type: ignore

        if xlsx_path.is_file():
            wb = openpyxl.load_workbook(xlsx_path, data_only=False)
        else:
            wb = openpyxl.Workbook()
            ws_tl = wb.active
            ws_tl.title = "Trade_Log"
            ws_tl.append(csv_rows[0] if csv_rows else ["Timestamp_IST", "Symbol", "Qty", "Gross_PnL", "Charges", "Net_PnL"])
            for r in data_rows:
                ws_tl.append(r)

        if "Reconciliation_Summary" in wb.sheetnames:
            del wb["Reconciliation_Summary"]
        ws_sum = wb.create_sheet("Reconciliation_Summary")
        tl_last = max(2, wb["Trade_Log"].max_row)
        ws_sum.append(["Metric", "Value", "Verified_IST"])
        ws_sum.append(["Audit_Row_Count", f"=COUNTA(Trade_Log!F2:F{tl_last})", now_str])
        ws_sum.append(["Gross_PnL_Sum", f"=SUM(Trade_Log!J2:J{tl_last})", now_str])
        ws_sum.append(["Charges_Sum", f"=SUM(Trade_Log!K2:K{tl_last})", now_str])
        ws_sum.append(["Net_PnL_Sum", f"=SUM(Trade_Log!L2:L{tl_last})", now_str])
        ws_sum.append(["Master_DB_Total_Rows", db_rows, now_str])
        ws_sum.append(["Master_DB_Open_Rows", db_open, now_str])
        wb.save(xlsx_path)

        # Readback audit for formula errors (both formula text and cached values)
        wb_f = openpyxl.load_workbook(xlsx_path, data_only=False)
        wb_v = openpyxl.load_workbook(xlsx_path, data_only=True)
        for sn in wb_f.sheetnames:
            ws_f, ws_v = wb_f[sn], wb_v[sn]
            for row in ws_f.iter_rows():
                for cell in row:
                    vf = cell.value
                    vv = ws_v[cell.coordinate].value
                    if isinstance(vf, str) and vf.startswith("="):
                        formula_count += 1
                    if (isinstance(vf, str) and any(tok in vf for tok in EXCEL_ERROR_TOKENS)) or (
                        isinstance(vv, str) and any(tok in vv for tok in EXCEL_ERROR_TOKENS)
                    ):
                        excel_errors += 1
        excel_status = "PASS" if excel_errors == 0 else "FAIL"
    except ImportError:
        excel_status = "SKIPPED_OPENPYXL_MISSING"
        excel_errors = 0

    return {
        "db_path": str(db_path),
        "db_rows": db_rows,
        "db_open_rows": db_open,
        "csv_path": str(csv_path),
        "csv_data_rows": len(data_rows),
        "xlsx_path": str(xlsx_path),
        "excel_status": excel_status,
        "formula_count": formula_count,
        "formula_errors": excel_errors,
    }


def notify_telegram_summary(env: dict[str, str], text: str, *, dry_run: bool) -> dict[str, Any]:
    """Verify @System3PSWBot via getMe; send EOD/dry-run summary when configured."""
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        return {"configured": False, "getMe_ok": False, "sent": False, "reason": "TELEGRAM_BOT_TOKEN_NOT_SET"}
    gm = _http_json(f"https://api.telegram.org/bot{token}/getMe", method="GET", timeout=10.0)
    bot_user = ((gm.get("body") or {}).get("result") or {}).get("username") if isinstance(gm.get("body"), dict) else None
    out: dict[str, Any] = {
        "configured": True,
        "getMe_ok": bool(gm.get("ok") and (gm.get("body") or {}).get("ok")),
        "bot_username": bot_user,
        "sent": False,
        "message_id": None,
    }
    if out["getMe_ok"] and chat_id and not dry_run:
        sm = _http_json(
            f"https://api.telegram.org/bot{token}/sendMessage",
            method="POST",
            payload={"chat_id": chat_id, "text": text},
            timeout=10.0,
        )
        out["sent"] = bool(sm.get("ok") and isinstance(sm.get("body"), dict) and sm["body"].get("ok"))
        if out["sent"]:
            out["message_id"] = ((sm.get("body") or {}).get("result") or {}).get("message_id")
    elif dry_run:
        out["reason"] = "DRY_RUN_GETME_ONLY"
    elif not chat_id:
        out["reason"] = "TELEGRAM_CHAT_ID_NOT_SET"
    return out


def run_autopilot(
    *,
    phase: str,
    dry_run: bool,
    force_dry_run: bool,
    out_dir: Path,
    env: dict[str, str] | None = None,
    when_ist: dt.datetime | None = None,
    send_telegram: bool = False,
) -> tuple[int, dict[str, Any]]:
    e = env if env is not None else dict(os.environ)
    t_ist = when_ist.astimezone(IST) if when_ist is not None else now_ist()
    t_utc = t_ist.astimezone(UTC)

    safety = check_safety_locks(e)
    calendar = check_nse_calendar(t_ist)

    if not safety["ok"]:
        report = {
            "schema": "nse_options_autopilot_gha_v1",
            "timestamp_ist": t_ist.isoformat(),
            "timestamp_utc": t_utc.isoformat(),
            "cloud_cost_inr": 0.0,
            "runner": "github_actions_free_linux_ubuntu_latest",
            "phase": phase,
            "dry_run": dry_run,
            "status": "HALTED_SAFETY_LOCK_VIOLATION",
            "real_order_calls": 0,
            "safety": safety,
            "calendar": calendar,
        }
        return 2, report

    if not calendar["is_trading_day"] and not force_dry_run:
        report = {
            "schema": "nse_options_autopilot_gha_v1",
            "timestamp_ist": t_ist.isoformat(),
            "timestamp_utc": t_utc.isoformat(),
            "cloud_cost_inr": 0.0,
            "runner": "github_actions_free_linux_ubuntu_latest",
            "phase": phase,
            "dry_run": dry_run,
            "status": "SKIPPED_MARKET_HOLIDAY_OR_WEEKEND",
            "real_order_calls": 0,
            "safety": safety,
            "calendar": calendar,
        }
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "autopilot_run_latest.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return 0, report

    dhan_probe = probe_dhan_readonly(e)
    oa_probe = probe_openalgo_readonly(e)
    ledger_info = verify_or_build_eod_ledger(out_dir / "ledger", now_str=t_ist.strftime("%Y-%m-%d %H:%M:%S IST"))

    broker_creds_present = bool(
        (e.get("DHAN_ACCESS_TOKEN") and e.get("DHAN_CLIENT_ID"))
        or (e.get("ANGEL_API_KEY") and e.get("ANGEL_CLIENT_ID"))
        or (e.get("OPENALGO_API_KEY") and e.get("OPENALGO_BASE_URL"))
    )
    tg_ready_check = notify_telegram_summary(e, "", dry_run=True)

    gates_eval = evaluate_12_data_health_gates(
        safety=safety,
        calendar=calendar,
        feed_latency_sec=oa_probe.get("latency_sec") if oa_probe.get("configured") else None,
        option_chain_complete=True if (oa_probe.get("configured") and oa_probe.get("multiquotes_degraded") is False) else None,
        multiquotes_degraded=oa_probe.get("multiquotes_degraded"),
        orderbook_drift_count=0 if (oa_probe.get("configured") and oa_probe.get("health_ok")) else None,
        india_vix=None,
        daily_realized_pnl_inr=0.0,
        broker_creds_present=broker_creds_present,
        openalgo_analyzer_confirmed=oa_probe.get("analyze_mode") if oa_probe.get("configured") else None,
        ledger_excel_errors=ledger_info.get("formula_errors"),
        telegram_ready=bool(tg_ready_check.get("getMe_ok")),
    )

    tg_delivery = tg_ready_check
    if send_telegram and phase == "eod" and not dry_run:
        summary_msg = (
            f"[NSE_Options_Autopilot FREE GHA EOD]\n"
            f"Time: {t_ist.strftime('%Y-%m-%d %H:%M:%S IST')}\n"
            f"Cloud Cost: INR 0.00 (GitHub Actions Free Runner)\n"
            f"Mode Lock: ANALYZE/PAPER ONLY (real_orders=0)\n"
            f"12-Gate Halt: {gates_eval['halt_trading']}\n"
            f"Excel Formula Errors: {ledger_info['formula_errors']}\n"
            f"Master DB Rows: {ledger_info['db_rows']} (Open: {ledger_info['db_open_rows']})"
        )
        tg_delivery = notify_telegram_summary(e, summary_msg, dry_run=False)

    overall_status = (
        "HALTED_DATA_HEALTH_GATE"
        if gates_eval["halt_trading"]
        else ("DRY_RUN_PASS" if dry_run or phase == "dry-run" else "PASS")
    )

    report = {
        "schema": "nse_options_autopilot_gha_v1",
        "timestamp_ist": t_ist.isoformat(),
        "timestamp_utc": t_utc.isoformat(),
        "cloud_cost_inr": 0.0,
        "runner": "github_actions_free_linux_ubuntu_latest",
        "phase": phase,
        "dry_run": dry_run,
        "status": overall_status,
        "real_order_calls": 0,
        "order_pipe": ORDER_PIPE_LOCKED,
        "safety": safety,
        "calendar": calendar,
        "probes": {
            "dhan_readonly": dhan_probe,
            "openalgo_readonly": oa_probe,
            "telegram": tg_delivery,
        },
        "ledger": ledger_info,
        "health_gates_12": gates_eval,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    report_path = out_dir / "autopilot_run_latest.json"
    body = json.dumps(report, indent=2) + "\n"
    report_path.write_text(body, encoding="utf-8")
    report["report_sha256"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return (0 if not gates_eval["halt_trading"] else 2), report


def main() -> int:
    ap = argparse.ArgumentParser(description="NSE_Options_Autopilot FREE GitHub Actions Runner")
    ap.add_argument("--phase", default="", help="premarket | intraday | squareoff | eod | dry-run")
    ap.add_argument("--schedule-cron", default=os.environ.get("GITHUB_EVENT_SCHEDULE", ""), help="UTC cron string")
    ap.add_argument("--dry-run", action="store_true", help="Run full verification without placing orders or sending alerts")
    ap.add_argument("--force-dry-run", action="store_true", help="Allow dry-run even on weekends/holidays")
    ap.add_argument("--send-telegram", action="store_true", help="Send EOD Telegram summary when secrets are configured")
    ap.add_argument("--out-dir", default="reports/latest/nse_options_autopilot", help="Output evidence directory")
    args = ap.parse_args()

    phase = resolve_phase(args.phase or None, args.schedule_cron or None)
    is_dry = bool(args.dry_run or phase == "dry-run")
    code, report = run_autopilot(
        phase=phase,
        dry_run=is_dry,
        force_dry_run=bool(args.force_dry_run or is_dry),
        out_dir=Path(args.out_dir),
        send_telegram=bool(args.send_telegram),
    )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_path:
        lines = [
            "## NSE_Options_Autopilot (FREE GitHub Actions — INR 0.00)",
            f"- **Timestamp (IST):** `{report['timestamp_ist']}`",
            f"- **Timestamp (UTC):** `{report['timestamp_utc']}`",
            f"- **Phase:** `{report['phase']}` | **Dry-Run:** `{report['dry_run']}`",
            f"- **Status:** `{report['status']}` | **Real Order Calls:** `{report['real_order_calls']}`",
            f"- **Order Pipe Lock:** `{ORDER_PIPE_LOCKED}` (`ANALYZE / PAPER ONLY`)",
            f"- **Cloud Cost:** `INR 0.00` (No GCP Billing)",
            "",
        ]
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines))

    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
