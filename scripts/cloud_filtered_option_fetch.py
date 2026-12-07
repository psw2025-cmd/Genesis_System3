#!/usr/bin/env python3
"""Cloud-Only Filtered Option Fetch (ATM +/- 10 strikes, current + next expiry).

Replaces the retired 79,721-contract local laptop download (`full_option_download.py`).
Runs strictly in the cloud via GitHub Actions (15:40 IST / 10:10 UTC Mon-Fri) or
Google Cloud Run Job (`asia-south1`, project `system3-openalgo-safe`).

Repository isolation:
- Repo 1: psw2025-cmd/Genesis_System3 | GCP: system3-openalgo-safe | Broker: Dhan (DhanHQ v2)
- Never mixes with Repo 2 (psw2025-cmd/angel-fno-scanner / fno-angel-prod-1790444589 / Angel One).

Permanent safety locks (fail-closed):
- PAPER_MODE=1, ANALYZE_MODE=1, LIVE_TRADING_ENABLED=0,
  SYSTEM3_LIVE_TRADING_ALLOWED=0, AUTO_EXECUTE_TRADES=0, LIVE_ORDER_AUTHORITY=0.
- Strictly read-only market/option-chain fetches; zero order routes ever called.
- Refuses any local Windows C:\\ output path; saves only to cloud destinations
  (Google Drive `NSE_Options_Autopilot/filtered_options/`, BigQuery when enabled,
  and GitHub Actions artifacts).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UTC = dt.timezone.utc

# Active liquid index underlyings + default active F&O stocks
DEFAULT_INDEX_UNDERLYINGS: tuple[str, ...] = (
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "SENSEX",
)

DEFAULT_ACTIVE_FNO_STOCKS: tuple[str, ...] = (
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
    "TCS",
    "SBIN",
    "AXISBANK",
    "KOTAKBANK",
    "BHARTIARTL",
    "LT",
    "ITC",
    "BAJFINANCE",
    "M&M",
    "SUNPHARMA",
    "TATAMOTORS",
    "MARUTI",
    "NTPC",
    "POWERGRID",
    "ADANIENT",
    "TATASTEEL",
)

# Typical strike intervals used as fallback when spot/step inference needs a default
DEFAULT_STRIKE_STEP: dict[str, float] = {
    "NIFTY": 50.0,
    "BANKNIFTY": 100.0,
    "FINNIFTY": 50.0,
    "MIDCPNIFTY": 25.0,
    "SENSEX": 100.0,
}

# DhanHQ v2 official read-only scrip master CSV (no order routes)
DHAN_SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"

# Official NSE 2026 holidays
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

DRIVE_MASTER_FOLDER = "NSE_Options_Autopilot"
DRIVE_SUBFOLDER = "filtered_options"
GCP_PROJECT_ID = "system3-openalgo-safe"
BQ_DATASET_DEFAULT = "system3_options"
BQ_TABLE_DEFAULT = "filtered_option_contracts"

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

    if str(e.get("ANALYZE_MODE", "1")).strip().lower() not in {"1", "true"}:
        violations.append(f"ANALYZE_MODE_NOT_LOCKED:{e.get('ANALYZE_MODE')!r}")
    if str(e.get("PAPER_MODE", "1")).strip().lower() not in {"1", "true"}:
        violations.append(f"PAPER_MODE_NOT_LOCKED:{e.get('PAPER_MODE')!r}")

    for flag in (
        "LIVE_TRADING_ENABLED",
        "SYSTEM3_LIVE_TRADING_ALLOWED",
        "AUTO_EXECUTE_TRADES",
        "LIVE_ORDER_AUTHORITY",
    ):
        val = str(e.get(flag, "0")).strip().lower()
        if val not in FALSY:
            violations.append(f"{flag}_MUST_BE_ZERO:{val!r}")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "paper_mode": True if not violations else False,
        "analyze_mode": True if not violations else False,
        "live_trading_enabled": False if not violations else True,
        "live_order_authority": 0 if not violations else 1,
    }


def assert_not_local_c_drive(path_str: str) -> None:
    """Block any attempt to write datasets to a local Windows C:\\ folder."""
    normalized = str(path_str).strip()
    if re.match(r"^[cC]:[\\/]", normalized) or normalized.lower().startswith("/mnt/c/"):
        raise ValueError(
            f"CLOUD_ONLY_VIOLATION: Refusing to write filtered option dataset to local C: path ({normalized}). "
            "Save only to Google Drive (NSE_Options_Autopilot/filtered_options), BigQuery, or cloud job artifacts."
        )


def parse_expiry_date(raw: str) -> dt.date | None:
    """Parse common NSE/Dhan/OpenAlgo expiry formats into a date."""
    s = str(raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(s.title() if "%b" in fmt else s, fmt).date()
        except ValueError:
            continue
    return None


def filter_liquid_contracts(
    contracts: list[dict[str, Any]],
    spot_prices: dict[str, float],
    *,
    allowed_symbols: set[str] | None = None,
    atm_strikes_each_side: int = 10,
    expiries_per_symbol: int = 2,
    as_of_date: dt.date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Filter raw option contracts strictly to ATM +/- N strikes and current + next expiry.

    Args:
        contracts: Raw option contract dicts with keys:
            symbol, name (underlying), exchange, expiry, strike, type (CE/PE)
        spot_prices: Mapping of underlying -> current spot/close price.
        allowed_symbols: Set of allowed underlyings (defaults to indices + active F&O stocks).
        atm_strikes_each_side: Number of strikes above and below ATM (default 10 => 21 strikes).
        expiries_per_symbol: Number of nearest upcoming expiries to keep (default 2: current + next).
        as_of_date: Reference date for upcoming expiries (defaults to today IST).

    Returns:
        (filtered_contracts, summary_stats)
    """
    ref_date = as_of_date or now_ist().date()
    allowed = allowed_symbols or set(DEFAULT_INDEX_UNDERLYINGS) | set(DEFAULT_ACTIVE_FNO_STOCKS)

    # Group valid option contracts by underlying -> expiry_date
    grouped: dict[str, dict[dt.date, list[dict[str, Any]]]] = {}
    raw_count = len(contracts)

    for row in contracts:
        name = str(row.get("name") or row.get("underlying") or "").strip().upper()
        opt_type = str(row.get("type") or row.get("option_type") or "").strip().upper()
        if name not in allowed or opt_type not in {"CE", "PE"}:
            continue
        exp = parse_expiry_date(str(row.get("expiry") or ""))
        if exp is None or exp < ref_date:
            continue
        try:
            strike = float(row.get("strike") or 0.0)
        except (TypeError, ValueError):
            continue
        if strike <= 0:
            continue
        normalized_row = dict(row)
        normalized_row["name"] = name
        normalized_row["type"] = opt_type
        normalized_row["strike"] = strike
        normalized_row["expiry_iso"] = exp.isoformat()
        grouped.setdefault(name, {}).setdefault(exp, []).append(normalized_row)

    filtered: list[dict[str, Any]] = []
    per_symbol_stats: dict[str, dict[str, Any]] = {}

    for name in sorted(grouped.keys()):
        exp_map = grouped[name]
        upcoming_expiries = sorted(exp_map.keys())[: max(1, expiries_per_symbol)]
        spot = spot_prices.get(name)

        sym_kept = 0
        for exp in upcoming_expiries:
            exp_rows = exp_map[exp]
            unique_strikes = sorted({r["strike"] for r in exp_rows})
            if not unique_strikes:
                continue

            # Determine ATM strike from spot price (or median strike if spot unavailable)
            if spot is not None and spot > 0:
                atm_idx = min(range(len(unique_strikes)), key=lambda i: abs(unique_strikes[i] - spot))
            else:
                atm_idx = len(unique_strikes) // 2

            lo = max(0, atm_idx - atm_strikes_each_side)
            hi = min(len(unique_strikes) - 1, atm_idx + atm_strikes_each_side)
            kept_strikes = set(unique_strikes[lo : hi + 1])

            for r in exp_rows:
                if r["strike"] in kept_strikes:
                    r["atm_strike"] = unique_strikes[atm_idx]
                    r["strike_rank_from_atm"] = unique_strikes.index(r["strike"]) - atm_idx
                    filtered.append(r)
                    sym_kept += 1

        per_symbol_stats[name] = {
            "spot_used": spot,
            "expiries_kept": [e.isoformat() for e in upcoming_expiries],
            "contracts_kept": sym_kept,
        }

    filtered.sort(key=lambda r: (r["name"], r["expiry_iso"], r["strike"], r["type"]))

    reduction_pct = round((1.0 - (len(filtered) / raw_count)) * 100.0, 2) if raw_count > 0 else 0.0
    stats = {
        "as_of_date": ref_date.isoformat(),
        "raw_contracts_input": raw_count,
        "filtered_contracts_output": len(filtered),
        "reduction_pct": reduction_pct,
        "atm_strikes_each_side": atm_strikes_each_side,
        "expiries_per_symbol": expiries_per_symbol,
        "underlyings_matched": len(per_symbol_stats),
        "per_symbol": per_symbol_stats,
    }
    return filtered, stats


def load_secret_from_gcp_or_env(secret_name: str, env_var: str, project_id: str = GCP_PROJECT_ID) -> tuple[str, str]:
    """Read credential from Google Cloud Secret Manager when enabled, else from environment.

    Never prints or logs secret values. Returns (value, source_label).
    """
    env_val = os.getenv(env_var, "").strip()
    use_sm = os.getenv("USE_GCP_SECRET_MANAGER", "0").strip().lower() in TRUTHY
    if use_sm:
        try:
            from google.cloud import secretmanager  # type: ignore

            client = secretmanager.SecretManagerServiceClient()
            name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
            resp = client.access_secret_version(request={"name": name})
            val = resp.payload.data.decode("utf-8").strip()
            if val:
                return val, f"gcp_secret_manager:{project_id}/{secret_name}"
        except Exception:
            # Fall back safely to env var (e.g. GitHub Actions auto-rotated secret)
            pass
    if env_val:
        return env_val, f"env:{env_var}"
    return "", "missing"


def fetch_dhan_scrip_master_options(timeout_sec: int = 60) -> list[dict[str, Any]]:
    """Download official DhanHQ scrip master CSV (read-only public instrument metadata)."""
    req = urllib.request.Request(
        DHAN_SCRIP_MASTER_URL,
        headers={"User-Agent": "GenesisSystem3-CloudFilteredOptionFetch/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        text = resp.read().decode("utf-8", errors="replace")

    rows: list[dict[str, Any]] = []
    reader = csv.DictReader(text.splitlines())
    for r in reader:
        inst = str(r.get("SEM_INSTRUMENT_NAME") or r.get("INSTRUMENT") or "").strip().upper()
        opt_type = str(r.get("SEM_OPTION_TYPE") or r.get("OPTION_TYPE") or "").strip().upper()
        if opt_type not in {"CE", "PE"}:
            continue
        if inst not in {"OPTIDX", "OPTSTK", ""}:
            continue
        exch = str(r.get("SEM_EXM_EXCH_ID") or r.get("EXCH_ID") or "NSE").strip().upper()
        seg = str(r.get("SEM_SEGMENT") or r.get("SEGMENT") or "D").strip().upper()
        if seg not in {"D", "F", ""}:
            continue
        underlying = str(
            r.get("UNDERLYING_SYMBOL")
            or r.get("SM_SYMBOL_NAME")
            or r.get("SEM_CUSTOM_SYMBOL")
            or ""
        ).strip().upper()
        # Normalize underlying root (e.g. "NIFTY 25 MAR 24000 CE" -> "NIFTY")
        underlying = underlying.split()[0] if underlying else ""
        rows.append(
            {
                "symbol": str(r.get("SEM_TRADING_SYMBOL") or r.get("SYMBOL_NAME") or "").strip(),
                "security_id": str(r.get("SEM_SMST_SECURITY_ID") or r.get("SECURITY_ID") or "").strip(),
                "name": underlying,
                "exchange": "BFO" if exch == "BSE" else "NFO",
                "expiry": str(r.get("SEM_EXPIRY_DATE") or r.get("EXPIRY_DATE") or "").strip(),
                "strike": r.get("SEM_STRIKE_PRICE") or r.get("STRIKE_PRICE") or 0,
                "type": opt_type,
                "lot_size": r.get("SEM_LOT_UNITS") or r.get("LOT_SIZE") or "",
            }
        )
    return rows


def upload_to_google_drive(local_files: list[Path], sa_json_str: str) -> dict[str, Any]:
    """Upload filtered option dataset files directly to Google Drive NSE_Options_Autopilot/filtered_options."""
    if not sa_json_str:
        return {"status": "SKIPPED", "reason": "no_service_account_json"}
    try:
        from google.oauth2 import service_account  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
        from googleapiclient.http import MediaFileUpload  # type: ignore

        info = json.loads(sa_json_str)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive"]
        )
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)

        # Find NSE_Options_Autopilot folder
        q_root = f"name='{DRIVE_MASTER_FOLDER}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
        res_root = svc.files().list(q=q_root, fields="files(id,name)", pageSize=5).execute()
        root_files = res_root.get("files", [])
        if not root_files:
            return {"status": "SKIPPED", "reason": f"drive_folder_not_shared:{DRIVE_MASTER_FOLDER}"}
        root_id = root_files[0]["id"]

        # Find or create filtered_options subfolder
        q_sub = (
            f"name='{DRIVE_SUBFOLDER}' and '{root_id}' in parents "
            "and mimeType='application/vnd.google-apps.folder' and trashed=false"
        )
        res_sub = svc.files().list(q=q_sub, fields="files(id,name)", pageSize=5).execute()
        sub_files = res_sub.get("files", [])
        if sub_files:
            sub_id = sub_files[0]["id"]
        else:
            created = svc.files().create(
                body={"name": DRIVE_SUBFOLDER, "mimeType": "application/vnd.google-apps.folder", "parents": [root_id]},
                fields="id",
            ).execute()
            sub_id = created["id"]

        uploaded: list[dict[str, str]] = []
        for fpath in local_files:
            media = MediaFileUpload(str(fpath), resumable=False)
            created_f = svc.files().create(
                body={"name": fpath.name, "parents": [sub_id]},
                media_body=media,
                fields="id,name",
            ).execute()
            uploaded.append({"name": created_f["name"], "id": created_f["id"]})

        return {
            "status": "UPLOADED",
            "drive_folder": f"{DRIVE_MASTER_FOLDER}/{DRIVE_SUBFOLDER}",
            "folder_id": sub_id,
            "files": uploaded,
        }
    except Exception as exc:
        return {"status": "ERROR", "reason": str(exc)[:200]}


def write_filtered_outputs(
    out_dir: Path,
    filtered: list[dict[str, Any]],
    stats: dict[str, Any],
    safety: dict[str, Any],
    extra_meta: dict[str, Any],
) -> tuple[Path, Path]:
    """Write filtered contracts CSV and JSON manifest to a cloud-safe output directory."""
    assert_not_local_c_drive(str(out_dir))
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_ist().strftime("%Y%m%d")

    csv_path = out_dir / f"filtered_options_atm10_{stamp}.csv"
    fieldnames = [
        "symbol",
        "security_id",
        "name",
        "exchange",
        "expiry_iso",
        "strike",
        "type",
        "atm_strike",
        "strike_rank_from_atm",
        "lot_size",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(filtered)

    manifest_path = out_dir / f"filtered_options_manifest_{stamp}.json"
    payload = {
        "generated_at_ist": now_ist().isoformat(timespec="seconds"),
        "generated_at_utc": now_utc().isoformat(timespec="seconds"),
        "repository": "psw2025-cmd/Genesis_System3",
        "gcp_project": GCP_PROJECT_ID,
        "broker": "Dhan (DhanHQ v2 read-only)",
        "destination_drive": f"{DRIVE_MASTER_FOLDER}/{DRIVE_SUBFOLDER}",
        "destination_bigquery": f"{GCP_PROJECT_ID}.{BQ_DATASET_DEFAULT}.{BQ_TABLE_DEFAULT}",
        "safety_locks": safety,
        "filter_stats": stats,
        "meta": extra_meta,
    }
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return csv_path, manifest_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cloud-only filtered option fetch (ATM +/- 10 strikes).")
    parser.add_argument("--out-dir", default="reports/latest/filtered_options", help="Cloud-safe output directory")
    parser.add_argument("--atm-strikes", type=int, default=10, help="Strikes each side of ATM (default: 10)")
    parser.add_argument("--expiries", type=int, default=2, help="Number of nearest expiries (default: 2)")
    parser.add_argument("--dry-run", action="store_true", help="Run without live broker/Drive network calls")
    parser.add_argument("--upload-drive", action="store_true", help="Upload filtered files to Google Drive")
    args = parser.parse_args(argv)

    safety = check_safety_locks()
    if not safety["ok"]:
        print(f"SAFETY_LOCK_VIOLATION: {safety['violations']}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    assert_not_local_c_drive(str(out_dir))

    today_ist = now_ist().date()
    if not args.dry_run and (today_ist.weekday() >= 5 or today_ist.isoformat() in NSE_HOLIDAYS_2026):
        reason = NSE_HOLIDAYS_2026.get(today_ist.isoformat(), "Weekend")
        print(f"MARKET_CLOSED_SKIP: {today_ist.isoformat()} ({reason})")
        return 0

    _, dhan_token_src = load_secret_from_gcp_or_env("dhan-access-token", "DHAN_ACCESS_TOKEN")
    _, dhan_client_src = load_secret_from_gcp_or_env("system3-dhan-client-id", "DHAN_CLIENT_ID")
    sa_json, sa_src = load_secret_from_gcp_or_env("gcp-drive-sa-key", "GCP_SERVICE_ACCOUNT_JSON")
    if not sa_json:
        sa_json, sa_src = load_secret_from_gcp_or_env("gcp-drive-sa-key", "GCP_SA_KEY")

    if args.dry_run:
        # Synthetic deterministic dry-run fixture for CI / smoke verification
        next_thu = today_ist + dt.timedelta(days=(3 - today_ist.weekday()) % 7 or 7)
        following_thu = next_thu + dt.timedelta(days=7)
        raw_contracts: list[dict[str, Any]] = []
        spots = {"NIFTY": 24500.0, "BANKNIFTY": 52000.0, "FINNIFTY": 23800.0, "MIDCPNIFTY": 12400.0, "SENSEX": 80500.0}
        for sym, spot in spots.items():
            step = DEFAULT_STRIKE_STEP[sym]
            for exp in (next_thu, following_thu, following_thu + dt.timedelta(days=28)):
                for offset in range(-25, 26):
                    strike = spot + offset * step
                    for opt in ("CE", "PE"):
                        raw_contracts.append(
                            {
                                "symbol": f"{sym}{exp.strftime('%d%b%y').upper()}{int(strike)}{opt}",
                                "security_id": f"DRY_{sym}_{int(strike)}_{opt}",
                                "name": sym,
                                "exchange": "BFO" if sym == "SENSEX" else "NFO",
                                "expiry": exp.isoformat(),
                                "strike": strike,
                                "type": opt,
                                "lot_size": 75,
                            }
                        )
        source_mode = "dry_run_fixture"
    else:
        raw_contracts = fetch_dhan_scrip_master_options()
        spots = {}
        source_mode = "dhan_scrip_master_readonly"

    filtered, stats = filter_liquid_contracts(
        raw_contracts,
        spots,
        atm_strikes_each_side=args.atm_strikes,
        expiries_per_symbol=args.expiries,
        as_of_date=today_ist,
    )

    extra_meta: dict[str, Any] = {
        "source_mode": source_mode,
        "credential_sources": {
            "dhan_token": dhan_token_src,
            "dhan_client_id": dhan_client_src,
            "drive_sa": sa_src,
        },
    }
    csv_path, manifest_path = write_filtered_outputs(out_dir, filtered, stats, safety, extra_meta)

    if args.upload_drive and not args.dry_run:
        drive_res = upload_to_google_drive([csv_path, manifest_path], sa_json)
        extra_meta["drive_upload"] = drive_res
        # Rewrite manifest with upload receipt
        write_filtered_outputs(out_dir, filtered, stats, safety, extra_meta)

    print(
        json.dumps(
            {
                "status": "OK",
                "mode": source_mode,
                "raw_contracts": stats["raw_contracts_input"],
                "filtered_contracts": stats["filtered_contracts_output"],
                "reduction_pct": stats["reduction_pct"],
                "csv_path": str(csv_path),
                "manifest_path": str(manifest_path),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
