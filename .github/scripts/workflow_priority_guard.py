#!/usr/bin/env python3
"""Fail closed unless only the approved System3 priority workflows are active."""
from __future__ import annotations

import re
from pathlib import Path

WORKFLOW_DIR = Path(".github/workflows")
POLICY_PATH = Path("docs/SYSTEM3_WORKFLOW_PRIORITY_POLICY.md")

AUTOMATIC = {
    "ci.yml",
    "cloud-verify.yml",
    "codeql-security.yml",
    "command-center-access.yml",
    "frontend-runtime-smoke.yml",
    "live-proof-center.yml",
    "llm-council.yml",
    "nse_options_autopilot.yml",
    "repo-clean-forensic-toolkit.yml",
    "security-audit.yml",
    "sonarqube-audit.yml",
    "system3-preflight-control-plane.yml",
    "system3-runbook-audit.yml",
    "workflow-priority-guard.yml",
}
MANUAL_ONLY: set[str] = {"llm-council-trusted.yml"}
ALLOWED = AUTOMATIC | MANUAL_ONLY

FORENSIC_WORKFLOW = "workflow-priority-guard.yml"
SCHEDULED_AUTOPILOT_WORKFLOWS = {
    "nse_options_autopilot.yml",
}
EVENT_TRIGGER_WORKFLOWS = {
    FORENSIC_WORKFLOW,
}
FORENSIC_MONITORED_WORKFLOWS = {
    "Genesis System3 Global Safety CI",
    "Frontend Browser Runtime Smoke",
    "CodeQL Security Audit",
    "Security Audit Evidence",
    "SonarQube Audit",
}


def _top_level_on_block(text: str) -> str:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if re.match(r"^on\s*:\s*$", line):
            start = index + 1
            continue
        if start is not None and line.strip() and not line.lstrip().startswith("#"):
            current_indent = len(line) - len(line.lstrip())
            if current_indent == 0:
                return "\n".join(lines[start:index])
    return "\n".join(lines[start:]) if start is not None else ""


def main() -> int:
    files = sorted(
        p.name
        for pattern in ("*.yml", "*.yaml")
        for p in WORKFLOW_DIR.glob(pattern)
        if p.is_file()
    )
    actual = set(files)
    unexpected = sorted(actual - ALLOWED)
    missing = sorted(ALLOWED - actual)
    if unexpected or missing:
        raise SystemExit(
            f"WORKFLOW_ALLOWLIST_FAIL unexpected={unexpected} missing={missing} actual={files}"
        )

    if not POLICY_PATH.is_file():
        raise SystemExit(f"WORKFLOW_POLICY_MISSING {POLICY_PATH}")

    forbidden_trigger = re.compile(
        r"^\s*(schedule|repository_dispatch|issue_comment|issues)\s*:",
        re.IGNORECASE | re.MULTILINE,
    )
    self_hosted = re.compile(
        r"runs-on:\s*(?:\[[^\]]*)?self-hosted",
        re.IGNORECASE,
    )
    retired_runtime = re.compile(r"render\.com|api\.render\.com", re.IGNORECASE)
    live_enable = re.compile(
        r"LIVE_TRADING_ENABLED\s*[:=]\s*[\"']?(?:1|true|yes)|"
        r"SYSTEM3_LIVE_TRADING_ALLOWED\s*[:=]\s*[\"']?(?:1|true|yes)|"
        r"AUTO_EXECUTE_TRADES\s*[:=]\s*[\"']?(?:1|true|yes)",
        re.IGNORECASE,
    )
    event_trigger = re.compile(
        r"^\s*(workflow_run|deployment_status)\s*:",
        re.IGNORECASE | re.MULTILINE,
    )

    trigger_blocks: dict[str, str] = {}
    workflow_text: dict[str, str] = {}
    for name in files:
        text = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
        workflow_text[name] = text
        on_block = _top_level_on_block(text)
        trigger_blocks[name] = on_block
        if not on_block:
            raise SystemExit(f"WORKFLOW_TRIGGER_BLOCK_MISSING file={name}")
        match = forbidden_trigger.search(on_block)
        if match:
            if not (match.group(1).lower() == "schedule" and name in SCHEDULED_AUTOPILOT_WORKFLOWS):
                raise SystemExit(f"WORKFLOW_FORBIDDEN_TRIGGER file={name} match={match.group(1)!r}")
        event_match = event_trigger.search(on_block)
        if event_match and name not in EVENT_TRIGGER_WORKFLOWS:
            raise SystemExit(
                f"WORKFLOW_EVENT_TRIGGER_RESERVED file={name} match={event_match.group(1)!r}"
            )
        if self_hosted.search(text):
            raise SystemExit(f"WORKFLOW_SELF_HOSTED_FORBIDDEN file={name}")
        if retired_runtime.search(text):
            raise SystemExit(f"WORKFLOW_RETIRED_RUNTIME_REFERENCE file={name}")
        if live_enable.search(text):
            raise SystemExit(f"WORKFLOW_LIVE_TRADING_FORBIDDEN file={name}")

    ci_on = trigger_blocks["ci.yml"]
    if "pull_request:" not in ci_on or "push:" not in ci_on:
        raise SystemExit("GLOBAL_SAFETY_PRIORITY_TRIGGERS_MISSING")

    guard_on = trigger_blocks[FORENSIC_WORKFLOW]
    for required in ("pull_request:", "push:", "workflow_dispatch:", "workflow_run:", "deployment_status:"):
        if required not in guard_on:
            raise SystemExit(f"WORKFLOW_PRIORITY_GUARD_TRIGGER_MISSING trigger={required}")
    for monitored in sorted(FORENSIC_MONITORED_WORKFLOWS):
        if monitored not in guard_on:
            raise SystemExit(f"FORENSIC_MONITORED_WORKFLOW_MISSING workflow={monitored!r}")

    guard_text = workflow_text[FORENSIC_WORKFLOW]
    if re.search(
        r"^\s*(contents|actions|deployments|issues|pull-requests|checks|statuses):\s*write\s*$",
        guard_text,
        re.IGNORECASE | re.MULTILINE,
    ):
        raise SystemExit("FORENSIC_RESPONDER_WRITE_PERMISSION_FORBIDDEN")
    if "deployments: read" not in guard_text:
        raise SystemExit("FORENSIC_RESPONDER_DEPLOYMENTS_READ_MISSING")
    if "persist-credentials: false" not in guard_text:
        raise SystemExit("FORENSIC_RESPONDER_CHECKOUT_CREDENTIAL_PERSISTENCE_NOT_DISABLED")
    if re.search(
        r"ref:\s*\$\{\{\s*github\.event\.workflow_run\.(head_sha|head_branch)\s*\}\}",
        guard_text,
        re.IGNORECASE,
    ):
        raise SystemExit("FORENSIC_RESPONDER_UNTRUSTED_REF_CHECKOUT_FORBIDDEN")
    if not re.search(r"ref:\s*main\s*$", guard_text, re.MULTILINE):
        raise SystemExit("FORENSIC_RESPONDER_DEFAULT_BRANCH_CHECKOUT_MISSING")

    preflight_on = trigger_blocks["system3-preflight-control-plane.yml"]
    if "push:" not in preflight_on or not re.search(r"branches:\s*\[\s*main\s*\]", preflight_on):
        raise SystemExit("PREFLIGHT_CONTROL_PLANE_MAIN_TRIGGER_MISSING")
    if "workflow_dispatch:" not in preflight_on:
        raise SystemExit("PREFLIGHT_CONTROL_PLANE_MANUAL_TRIGGER_MISSING")

    proof_on = trigger_blocks["live-proof-center.yml"]
    proof_text = workflow_text["live-proof-center.yml"]
    if re.search(r"^\s*push\s*:", proof_on, re.MULTILINE):
        raise SystemExit("LIVE_PROOF_CENTER_AUTOMATIC_PUSH_TRIGGER_FORBIDDEN")
    if "workflow_dispatch:" not in proof_on:
        raise SystemExit("LIVE_PROOF_CENTER_MANUAL_TRIGGER_MISSING")
    if re.search(r"^\s*schedule\s*:", proof_on, re.MULTILINE):
        raise SystemExit("LIVE_PROOF_CENTER_SCHEDULE_FORBIDDEN")
    if "contents: write" in proof_text or "issues: write" in proof_text or "actions: write" in proof_text:
        raise SystemExit("LIVE_PROOF_CENTER_GITHUB_WRITE_FORBIDDEN")
    if re.search(r"(?m)^\s*git\s+push\b", proof_text) or "gh issue comment" in proof_text:
        raise SystemExit("LIVE_PROOF_CENTER_WRITEBACK_FORBIDDEN")
    if "persist-credentials: false" not in proof_text:
        raise SystemExit("LIVE_PROOF_CENTER_CHECKOUT_CREDENTIAL_PERSISTENCE_NOT_DISABLED")
    if "python scripts/system3_live_proof_center.py" not in proof_text:
        raise SystemExit("LIVE_PROOF_CENTER_CANONICAL_SCRIPT_MISSING")

    autopilot_text = workflow_text["nse_options_autopilot.yml"]
    autopilot_on = trigger_blocks["nse_options_autopilot.yml"]
    if "schedule:" not in autopilot_on or "workflow_dispatch:" not in autopilot_on:
        raise SystemExit("AUTOPILOT_TRIGGERS_MISSING")
    if re.search(
        r"^\s*(contents|actions|deployments|issues|pull-requests|checks|statuses):\s*write\s*$",
        autopilot_text,
        re.IGNORECASE | re.MULTILINE,
    ):
        raise SystemExit("AUTOPILOT_WRITE_PERMISSION_FORBIDDEN")
    if "persist-credentials: false" not in autopilot_text:
        raise SystemExit("AUTOPILOT_PERSIST_CREDENTIALS_NOT_DISABLED")
    if "python scripts/nse_options_autopilot_gha.py" not in autopilot_text:
        raise SystemExit("AUTOPILOT_CANONICAL_SCRIPT_MISSING")
    for lock_marker in ('ANALYZE_MODE: "1"', 'PAPER_MODE: "1"', 'LIVE_TRADING_ENABLED: "0"', 'LIVE_ORDER_AUTHORITY: "0"'):
        if lock_marker not in autopilot_text:
            raise SystemExit(f"AUTOPILOT_SAFETY_LOCK_MISSING marker={lock_marker}")

    for name in (
        "frontend-runtime-smoke.yml",
        "codeql-security.yml",
        "security-audit.yml",
        "sonarqube-audit.yml",
        "repo-clean-forensic-toolkit.yml",
        "command-center-access.yml",
    ):
        if "pull_request:" not in trigger_blocks[name]:
            raise SystemExit(f"FOCUSED_PRIORITY_PR_TRIGGER_MISSING file={name}")

    print(
        "WORKFLOW_PRIORITY_POLICY=PASS",
        {
            "active_workflow_count": len(files),
            "automatic": sorted(AUTOMATIC),
            "manual_only": sorted(MANUAL_ONLY),
            "unexpected": [],
            "self_hosted": False,
            "retired_runtime_workflows": False,
            "scheduled_github_workflows": sorted(SCHEDULED_AUTOPILOT_WORKFLOWS),
            "event_forensic_responder": FORENSIC_WORKFLOW,
            "event_monitored_workflow_count": len(FORENSIC_MONITORED_WORKFLOWS),
            "event_responder_write_permissions": False,
            "live_trading": False,
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
