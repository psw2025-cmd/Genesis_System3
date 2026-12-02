"""Unit and negative-control tests for scripts/renew_broker_tokens_gha.py and workflow wiring."""
from __future__ import annotations

import base64
import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

from scripts.nse_options_autopilot_gha import IST
from scripts.renew_broker_tokens_gha import (
    generate_totp,
    run_renewal,
)

# Official RFC 6238 ASCII "12345678901234567890" encoded dynamically as Base32
RFC6238_VECTOR_B32 = base64.b32encode(b"12345678901234567890").decode("ascii")


def _set_safe_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYZE_MODE", "1")
    monkeypatch.setenv("PAPER_MODE", "1")
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "0")
    monkeypatch.setenv("SYSTEM3_LIVE_TRADING_ALLOWED", "0")
    monkeypatch.setenv("AUTO_EXECUTE_TRADES", "0")
    monkeypatch.setenv("LIVE_ORDER_AUTHORITY", "0")
    monkeypatch.setenv("ORDER_PLACEMENT_ALLOWED", "false")


def test_rfc6238_totp_official_vector() -> None:
    # Official RFC 6238 Table 1 (SHA-1, 8-digit = 94287082 -> 6-digit = 287082 at t=59)
    assert generate_totp(RFC6238_VECTOR_B32, for_time=59.0, digits=6) == "287082"


def test_invalid_base32_totp_seed_fails_closed() -> None:
    with pytest.raises(ValueError, match="invalid_base32_totp_secret"):
        generate_totp("NOT!VALID*BASE32", for_time=59.0)


def test_holiday_and_weekend_skip_zero_broker_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_safe_env(monkeypatch)
    calls: list[str] = []

    def fake_http(url: str, **_kwargs):
        calls.append(url)
        return 200, {}, 0.01

    # Dec 25, 2026 = Christmas NSE holiday
    rc, receipt = run_renewal(
        mode="premarket-renew",
        out_dir=tmp_path,
        now_ist=dt.datetime(2026, 12, 25, 8, 45, tzinfo=IST),
        http_fn=fake_http,
    )
    assert rc == 0
    assert receipt["status"] == "SKIPPED_MARKET_HOLIDAY_OR_WEEKEND"
    assert calls == []


def test_safety_lock_breach_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_safe_env(monkeypatch)
    monkeypatch.setenv("LIVE_TRADING_ENABLED", "1")
    calls: list[str] = []

    def fake_http(url: str, **_kwargs):
        calls.append(url)
        return 200, {}, 0.01

    rc, receipt = run_renewal(
        mode="premarket-renew",
        out_dir=tmp_path,
        now_ist=dt.datetime(2026, 12, 3, 8, 45, tzinfo=IST),
        http_fn=fake_http,
    )
    assert rc == 1
    assert receipt["status"] == "FAIL_SAFETY_LOCK"
    assert calls == []


def test_premarket_renew_masks_tokens_and_redacts_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_safe_env(monkeypatch)
    monkeypatch.setenv("DHAN_CLIENT_ID", "1100000001")
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_SECRET", RFC6238_VECTOR_B32)
    monkeypatch.setenv("ANGEL_API_KEY", "dummyKey1")
    monkeypatch.setenv("ANGEL_CLIENT_ID", "A123456")
    monkeypatch.setenv("ANGEL_MPIN", "9876")
    monkeypatch.setenv("ANGEL_TOTP_SECRET", RFC6238_VECTOR_B32)

    sample_dhan_val = "mock-dhan-session-999"
    sample_angel_val = "mock-angel-session-888"
    sample_feed_val = "mock-feed-session-777"

    def fake_http(url: str, **_kwargs):
        if "auth.dhan.co" in url:
            return 200, {"accessToken": sample_dhan_val}, 0.12
        if "apiconnect.angelone.in" in url:
            return 200, {"data": {"jwtToken": sample_angel_val, "feedToken": sample_feed_val}}, 0.15
        raise AssertionError(f"Unexpected URL: {url}")

    masked: list[str] = []
    env_file = tmp_path / "github_env.txt"
    rc, receipt = run_renewal(
        mode="premarket-renew",
        out_dir=tmp_path,
        now_ist=dt.datetime(2026, 12, 3, 8, 45, tzinfo=IST),
        http_fn=fake_http,
        github_env_path=str(env_file),
        emit_mask=masked.append,
        clock=lambda: 59.0,
        sleeper=lambda _s: None,
    )
    assert rc == 0
    assert receipt["status"] == "RENEWAL_PASS"
    assert receipt["dhan"]["renewed"] is True
    assert receipt["angel_one"]["renewed"] is True
    assert set(receipt["exported_env_keys"]) == {"DHAN_ACCESS_TOKEN", "ANGEL_JWT_TOKEN", "ANGEL_FEED_TOKEN"}
    assert sample_dhan_val in masked
    assert sample_angel_val in masked
    assert sample_feed_val in masked

    env_text = env_file.read_text(encoding="utf-8")
    assert f"DHAN_ACCESS_TOKEN={sample_dhan_val}" in env_text
    assert f"ANGEL_JWT_TOKEN={sample_angel_val}" in env_text

    # Critical redaction check: ZERO secrets in saved JSON receipt
    raw_receipt = (tmp_path / "token_renewal_latest.json").read_text(encoding="utf-8")
    for forbidden in (sample_dhan_val, sample_angel_val, sample_feed_val, RFC6238_VECTOR_B32, "123456", "9876", "287082"):
        assert forbidden not in raw_receipt


def test_auto_if_expired_reuses_valid_dhan_token_without_hammering(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_safe_env(monkeypatch)
    monkeypatch.setenv("DHAN_CLIENT_ID", "1100000001")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN", "already_valid_tok")
    monkeypatch.setenv("DHAN_PIN", "123456")
    monkeypatch.setenv("DHAN_TOTP_SECRET", RFC6238_VECTOR_B32)
    monkeypatch.setenv("ANGEL_JWT_TOKEN", "already_present_angel_jwt")

    called: list[str] = []

    def fake_http(url: str, **_kwargs):
        called.append(url)
        if "api.dhan.co/v2/profile" in url:
            return 200, {"dhanClientId": "1100000001"}, 0.05
        raise AssertionError(f"Should not call renewal when token is valid: {url}")

    rc, receipt = run_renewal(
        mode="auto-if-expired",
        out_dir=tmp_path,
        now_ist=dt.datetime(2026, 12, 3, 10, 0, tzinfo=IST),
        http_fn=fake_http,
    )
    assert rc == 0
    assert receipt["status"] == "RENEWAL_PASS"
    assert receipt["dhan"]["status"] == "EXISTING_TOKEN_VALID"
    assert receipt["dhan"]["renewed"] is False
    assert len(called) == 1


def test_workflow_yaml_syntax_and_token_renewal_step() -> None:
    wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "nse_options_autopilot.yml"
    raw = wf_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    assert doc["permissions"] == {"contents": "read"}
    assert doc["env"]["LIVE_TRADING_ENABLED"] == "0"
    assert doc["env"]["ANALYZE_MODE"] == "1"
    assert doc["env"]["ORDER_PLACEMENT_ALLOWED"] == "false"

    on_block = doc.get("on") or doc.get(True)
    crons = [item["cron"] for item in on_block["schedule"]]
    assert "15 3 * * 1-5" in crons
    assert len(crons) == 6

    steps = doc["jobs"]["nse-options-autopilot"]["steps"]
    renew_steps = [s for s in steps if "token renewal" in str(s.get("name", "")).lower()]
    assert len(renew_steps) == 1
    env_block = renew_steps[0]["env"]
    for req_key in ("DHAN_PIN", "DHAN_TOTP_SECRET", "ANGEL_MPIN", "ANGEL_TOTP_SECRET", "ANGEL_API_KEY", "ANGEL_CLIENT_ID"):
        assert req_key in env_block
    assert "scripts/renew_broker_tokens_gha.py" in renew_steps[0]["run"]
