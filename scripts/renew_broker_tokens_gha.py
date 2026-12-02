"""Automated pre-market Dhan & Angel One TOTP/PIN token renewal for GitHub Actions.

Runs at 08:45 IST (03:15 UTC, Mon-Fri) inside `.github/workflows/nse_options_autopilot.yml`
with INR 0.00 cost on public GitHub Actions Linux runners.

SECURITY & SAFETY GUARANTEES:
- Strictly PAPER / ANALYZE locked: never calls any broker order endpoint.
- Uses stdlib RFC 6238 HMAC-SHA1 TOTP with 5-second rollover guard.
- NEVER prints, logs, or writes any token, JWT, PIN, TOTP code, or TOTP seed.
- Emits GitHub Actions `::add-mask::<secret>` before writing refreshed tokens to `$GITHUB_ENV`.
- Rate-limit safe: at most ONE renewal attempt per broker per run (no retry hammering on 401/429).
- Skips weekends and official NSE 2026 holidays (including 2026-12-25) automatically.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

# Ensure repo root is importable when invoked as `python scripts/renew_broker_tokens_gha.py`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.nse_options_autopilot_gha import (  # noqa: E402
    IST,
    check_nse_calendar,
    check_safety_locks,
)

TOTP_PERIOD_SECONDS = 30
TOTP_MIN_VALIDITY_SECONDS = 5.0
TOTP_ROLLOVER_GUARD_SECONDS = 0.1

DHAN_TOKEN_URL = "https://auth.dhan.co/app/generateAccessToken"
DHAN_PROFILE_URL = "https://api.dhan.co/v2/profile"
ANGEL_LOGIN_URL = "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword"


def generate_totp(
    secret: str,
    *,
    for_time: float | None = None,
    interval: int = TOTP_PERIOD_SECONDS,
    digits: int = 6,
) -> str:
    """Pure-stdlib RFC 6238 HMAC-SHA1 TOTP generator (Base32 secret)."""
    cleaned = "".join(str(secret or "").split()).upper()
    if not cleaned:
        raise ValueError("empty_totp_secret")
    pad = "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        key = base64.b32decode(cleaned + pad, casefold=True)
    except Exception as exc:
        raise ValueError("invalid_base32_totp_secret") from exc
    if len(key) < 10:
        raise ValueError("totp_secret_too_short")

    ts = float(time.time() if for_time is None else for_time)
    counter = int(ts // interval)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return str(code_int).zfill(digits)


def fresh_totp(
    secret: str,
    *,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> str:
    """Generate a TOTP code with >5s validity remaining so it survives HTTP transit."""
    now_fn = clock or time.time
    sleep_fn = sleeper or time.sleep
    ts = float(now_fn())
    remaining = TOTP_PERIOD_SECONDS - (ts % TOTP_PERIOD_SECONDS)
    if remaining <= TOTP_MIN_VALIDITY_SECONDS:
        sleep_fn(remaining + TOTP_ROLLOVER_GUARD_SECONDS)
        ts = float(now_fn())
    return generate_totp(secret, for_time=ts)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any] | None, float]:
    """Perform a single bounded HTTP request and return (status_code, parsed_json, latency_sec).

    NEVER returns raw exception strings that could contain query parameters or secrets.
    """
    req_headers = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
        req_headers.setdefault("Accept", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            elapsed = round(time.monotonic() - t0, 4)
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            return int(resp.status), parsed if isinstance(parsed, dict) else None, elapsed
    except urllib.error.HTTPError as exc:
        elapsed = round(time.monotonic() - t0, 4)
        return int(exc.code), None, elapsed
    except Exception:
        elapsed = round(time.monotonic() - t0, 4)
        return 0, None, elapsed


def check_dhan_token_valid(
    client_id: str,
    access_token: str,
    *,
    http_fn: Callable[..., tuple[int, dict[str, Any] | None, float]] = _http_request,
) -> tuple[bool, int, float]:
    """Single read-only GET /v2/profile check to test whether DHAN_ACCESS_TOKEN is currently valid."""
    if not client_id or not access_token:
        return False, 0, 0.0
    status, _, elapsed = http_fn(
        DHAN_PROFILE_URL,
        method="GET",
        headers={
            "access-token": access_token,
            "client-id": client_id,
            "Accept": "application/json",
        },
        timeout=12.0,
    )
    return status == 200, status, elapsed


def renew_dhan_token(
    client_id: str,
    pin: str,
    totp_secret: str,
    *,
    http_fn: Callable[..., tuple[int, dict[str, Any] | None, float]] = _http_request,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Renew Dhan accessToken via official TOTP+PIN endpoint (max 1 call, zero secret leaks)."""
    if not (client_id and pin and totp_secret):
        return None, {
            "broker": "dhan",
            "configured": False,
            "renewed": False,
            "status": "CREDENTIALS_INCOMPLETE",
            "http_status": None,
            "latency_sec": 0.0,
        }
    try:
        totp_code = fresh_totp(totp_secret, clock=clock, sleeper=sleeper)
    except ValueError as exc:
        return None, {
            "broker": "dhan",
            "configured": True,
            "renewed": False,
            "status": f"TOTP_ERROR:{exc}",
            "http_status": None,
            "latency_sec": 0.0,
        }

    qs = urllib.parse.urlencode(
        {"dhanClientId": client_id, "pin": pin, "totp": totp_code}
    )
    status, body, elapsed = http_fn(
        f"{DHAN_TOKEN_URL}?{qs}",
        method="POST",
        headers={"Accept": "application/json"},
        timeout=15.0,
    )
    token = None
    if status == 200 and isinstance(body, dict):
        tok_val = body.get("accessToken")
        if isinstance(tok_val, str) and tok_val.strip():
            token = tok_val.strip()

    if token:
        return token, {
            "broker": "dhan",
            "configured": True,
            "renewed": True,
            "status": "RENEWED_OK",
            "http_status": status,
            "latency_sec": elapsed,
            "token_len": len(token),
        }
    return None, {
        "broker": "dhan",
        "configured": True,
        "renewed": False,
        "status": f"RENEWAL_FAILED_HTTP_{status}" if status else "RENEWAL_NETWORK_ERROR",
        "http_status": status or None,
        "latency_sec": elapsed,
    }


def renew_angel_token(
    api_key: str,
    client_id: str,
    mpin: str,
    totp_secret: str,
    *,
    http_fn: Callable[..., tuple[int, dict[str, Any] | None, float]] = _http_request,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Renew Angel One SmartAPI JWT & feedToken via TOTP+MPIN (max 1 call, zero secret leaks)."""
    if not (api_key and client_id and mpin and totp_secret):
        return None, None, {
            "broker": "angel_one",
            "configured": False,
            "renewed": False,
            "status": "CREDENTIALS_INCOMPLETE",
            "http_status": None,
            "latency_sec": 0.0,
        }
    try:
        totp_code = fresh_totp(totp_secret, clock=clock, sleeper=sleeper)
    except ValueError as exc:
        return None, None, {
            "broker": "angel_one",
            "configured": True,
            "renewed": False,
            "status": f"TOTP_ERROR:{exc}",
            "http_status": None,
            "latency_sec": 0.0,
        }

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": "127.0.0.1",
        "X-MACAddress": "00:00:00:00:00:00",
        "X-PrivateKey": api_key,
    }
    status, body, elapsed = http_fn(
        ANGEL_LOGIN_URL,
        method="POST",
        headers=headers,
        json_body={"clientcode": client_id, "password": mpin, "totp": totp_code},
        timeout=20.0,
    )
    jwt_token = None
    feed_token = None
    if status == 200 and isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, dict):
            jt = data.get("jwtToken")
            ft = data.get("feedToken")
            if isinstance(jt, str) and jt.strip():
                jwt_token = jt.strip()
            if isinstance(ft, str) and ft.strip():
                feed_token = ft.strip()

    if jwt_token:
        return jwt_token, feed_token, {
            "broker": "angel_one",
            "configured": True,
            "renewed": True,
            "status": "RENEWED_OK",
            "http_status": status,
            "latency_sec": elapsed,
            "jwt_len": len(jwt_token),
            "feed_token_present": bool(feed_token),
        }
    return None, None, {
        "broker": "angel_one",
        "configured": True,
        "renewed": False,
        "status": f"RENEWAL_FAILED_HTTP_{status}" if status else "RENEWAL_NETWORK_ERROR",
        "http_status": status or None,
        "latency_sec": elapsed,
    }


def export_masked_github_env(
    updates: dict[str, str],
    *,
    github_env_path: str | None = None,
    emit_mask: Callable[[str], None] | None = None,
) -> list[str]:
    """Emit `::add-mask::` for every secret and append key=value to `$GITHUB_ENV`."""
    mask_fn = emit_mask or (lambda tok: print(f"::add-mask::{tok}", flush=True))
    env_file = github_env_path if github_env_path is not None else os.environ.get("GITHUB_ENV", "")
    exported: list[str] = []
    for key, val in updates.items():
        if not val or "\n" in val or "\r" in val:
            continue
        mask_fn(val)
        exported.append(key)
    if env_file and exported:
        with Path(env_file).open("a", encoding="utf-8") as fh:
            for key in exported:
                fh.write(f"{key}={updates[key]}\n")
    return exported


def run_renewal(
    *,
    mode: str = "dry-run",
    force_on_holiday: bool = False,
    out_dir: Path = Path("reports/latest/nse_options_autopilot"),
    now_ist: dt.datetime | None = None,
    http_fn: Callable[..., tuple[int, dict[str, Any] | None, float]] = _http_request,
    github_env_path: str | None = None,
    emit_mask: Callable[[str], None] | None = None,
    clock: Callable[[], float] | None = None,
    sleeper: Callable[[float], None] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute pre-market or auto-if-expired Dhan & Angel token renewal safely."""
    current_ist = now_ist or dt.datetime.now(IST)
    current_utc = current_ist.astimezone(dt.timezone.utc)

    # 1. Safety lock assertion (fail-closed)
    safety = check_safety_locks()
    if not safety.get("ok"):
        receipt = {
            "schema": "nse_options_autopilot_token_renewal_v1",
            "timestamp_ist": current_ist.isoformat(),
            "timestamp_utc": current_utc.isoformat(),
            "mode": mode,
            "status": "FAIL_SAFETY_LOCK",
            "safety": safety,
            "live_orders_placed": 0,
            "raw_secrets_exposed": False,
        }
        _write_receipt(out_dir, receipt)
        return 1, receipt

    # 2. NSE 2026 holiday / weekend guard
    cal = check_nse_calendar(current_ist)
    if not cal["is_trading_day"] and not force_on_holiday and mode != "dry-run":
        receipt = {
            "schema": "nse_options_autopilot_token_renewal_v1",
            "timestamp_ist": current_ist.isoformat(),
            "timestamp_utc": current_utc.isoformat(),
            "mode": mode,
            "status": "SKIPPED_MARKET_HOLIDAY_OR_WEEKEND",
            "calendar": cal,
            "safety": safety,
            "live_orders_placed": 0,
            "raw_secrets_exposed": False,
        }
        _write_receipt(out_dir, receipt)
        return 0, receipt

    dhan_cid = os.environ.get("DHAN_CLIENT_ID", "").strip()
    dhan_tok = os.environ.get("DHAN_ACCESS_TOKEN", "").strip()
    dhan_pin = os.environ.get("DHAN_PIN", "").strip()
    dhan_totp_sec = os.environ.get("DHAN_TOTP_SECRET", "").strip()

    angel_key = os.environ.get("ANGEL_API_KEY", "").strip()
    angel_cid = os.environ.get("ANGEL_CLIENT_ID", "").strip()
    angel_mpin = os.environ.get("ANGEL_MPIN", "").strip()
    angel_totp_sec = os.environ.get("ANGEL_TOTP_SECRET", "").strip()
    angel_jwt_existing = os.environ.get("ANGEL_JWT_TOKEN", "").strip()

    # 3. Dry-run mode: validate config & Base32 TOTP seeds WITHOUT calling live broker auth
    if mode == "dry-run":
        def _validate_seed(sec: str) -> tuple[bool, str]:
            if not sec:
                return False, "NOT_SET"
            try:
                _ = generate_totp(sec, for_time=1700000000.0)
                return True, "VALID_BASE32_RFC6238"
            except ValueError as exc:
                return False, str(exc)

        dhan_seed_ok, dhan_seed_status = _validate_seed(dhan_totp_sec)
        angel_seed_ok, angel_seed_status = _validate_seed(angel_totp_sec)
        dhan_ready = bool(dhan_cid and dhan_pin and dhan_seed_ok)
        angel_ready = bool(angel_key and angel_cid and angel_mpin and angel_seed_ok)

        receipt = {
            "schema": "nse_options_autopilot_token_renewal_v1",
            "timestamp_ist": current_ist.isoformat(),
            "timestamp_utc": current_utc.isoformat(),
            "mode": mode,
            "status": "DRY_RUN_READY" if (dhan_ready and angel_ready) else "DRY_RUN_PARTIAL_CREDENTIALS",
            "calendar": cal,
            "safety": safety,
            "dhan": {
                "client_id_present": bool(dhan_cid),
                "pin_present": bool(dhan_pin),
                "totp_seed_status": dhan_seed_status,
                "ready_for_auto_renew": dhan_ready,
                "broker_call_attempted": False,
            },
            "angel_one": {
                "api_key_present": bool(angel_key),
                "client_id_present": bool(angel_cid),
                "mpin_present": bool(angel_mpin),
                "totp_seed_status": angel_seed_status,
                "ready_for_auto_renew": angel_ready,
                "broker_call_attempted": False,
            },
            "exported_env_keys": [],
            "live_orders_placed": 0,
            "raw_secrets_exposed": False,
        }
        _write_receipt(out_dir, receipt)
        return 0, receipt

    # 4. Live renewal (`premarket-renew` or `auto-if-expired`)
    env_updates: dict[str, str] = {}
    dhan_res: dict[str, Any]
    angel_res: dict[str, Any]

    # 4a. Dhan
    if mode == "auto-if-expired":
        valid, prof_status, prof_latency = check_dhan_token_valid(dhan_cid, dhan_tok, http_fn=http_fn)
        if valid:
            dhan_res = {
                "broker": "dhan",
                "configured": True,
                "renewed": False,
                "status": "EXISTING_TOKEN_VALID",
                "http_status": prof_status,
                "latency_sec": prof_latency,
            }
        else:
            new_dhan_tok, dhan_res = renew_dhan_token(
                dhan_cid, dhan_pin, dhan_totp_sec,
                http_fn=http_fn, clock=clock, sleeper=sleeper,
            )
            if new_dhan_tok:
                env_updates["DHAN_ACCESS_TOKEN"] = new_dhan_tok
    else:
        new_dhan_tok, dhan_res = renew_dhan_token(
            dhan_cid, dhan_pin, dhan_totp_sec,
            http_fn=http_fn, clock=clock, sleeper=sleeper,
        )
        if new_dhan_tok:
            env_updates["DHAN_ACCESS_TOKEN"] = new_dhan_tok

    # 4b. Angel One
    if mode == "auto-if-expired" and angel_jwt_existing:
        angel_res = {
            "broker": "angel_one",
            "configured": True,
            "renewed": False,
            "status": "EXISTING_TOKEN_PRESENT",
            "http_status": None,
            "latency_sec": 0.0,
        }
    else:
        new_jwt, new_feed, angel_res = renew_angel_token(
            angel_key, angel_cid, angel_mpin, angel_totp_sec,
            http_fn=http_fn, clock=clock, sleeper=sleeper,
        )
        if new_jwt:
            env_updates["ANGEL_JWT_TOKEN"] = new_jwt
        if new_feed:
            env_updates["ANGEL_FEED_TOKEN"] = new_feed

    exported = export_masked_github_env(
        env_updates,
        github_env_path=github_env_path,
        emit_mask=emit_mask,
    )

    dhan_ok = dhan_res.get("status") in ("RENEWED_OK", "EXISTING_TOKEN_VALID")
    angel_ok = angel_res.get("status") in ("RENEWED_OK", "EXISTING_TOKEN_PRESENT")
    overall = "RENEWAL_PASS" if (dhan_ok and angel_ok) else "RENEWAL_PARTIAL_OR_FAILED"

    receipt = {
        "schema": "nse_options_autopilot_token_renewal_v1",
        "timestamp_ist": current_ist.isoformat(),
        "timestamp_utc": current_utc.isoformat(),
        "mode": mode,
        "status": overall,
        "calendar": cal,
        "safety": safety,
        "dhan": dhan_res,
        "angel_one": angel_res,
        "exported_env_keys": exported,
        "live_orders_placed": 0,
        "raw_secrets_exposed": False,
    }
    _write_receipt(out_dir, receipt)
    # Do not crash subsequent fail-closed autopilot health reporting if one broker is down;
    # the downstream 12-Gate check will fail-closed and report exact broker status.
    return 0, receipt


def _write_receipt(out_dir: Path, receipt: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "token_renewal_latest.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-market Dhan & Angel TOTP/PIN token renewal (GHA, INR 0.00)")
    parser.add_argument(
        "--mode",
        choices=["dry-run", "premarket-renew", "auto-if-expired"],
        default="dry-run",
    )
    parser.add_argument("--force-on-holiday", action="store_true")
    parser.add_argument("--out-dir", default="reports/latest/nse_options_autopilot")
    args = parser.parse_args(argv)

    rc, receipt = run_renewal(
        mode=args.mode,
        force_on_holiday=args.force_on_holiday,
        out_dir=Path(args.out_dir),
    )
    # Receipt contains ZERO secret values; safe to print summary
    print(json.dumps(receipt, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
