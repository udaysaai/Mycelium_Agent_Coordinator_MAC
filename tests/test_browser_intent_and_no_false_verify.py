"""Tests for natural-language browser intent routing, no false VERIFIED on empty plans, workspace sync, and token tally."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mac"))

from live_browser_agent import extract_start_url, format_snapshot_elements, is_browser_intent  # noqa: E402


def test_natural_language_youtube_prompt_routes_to_browser_without_https() -> None:
    prompt = "go to youtube whatch video on behalf of me random wahtever you want"
    assert is_browser_intent(prompt) is True
    assert extract_start_url(prompt) == "https://www.youtube.com"

    assert is_browser_intent("open hacker news and grab top 10 links") is True
    assert extract_start_url("open hacker news and grab top 10 links") == "https://news.ycombinator.com"

    assert is_browser_intent("open report.csv and summarize") is False


def test_empty_plan_never_returns_verified_verdict() -> None:
    script = """
const askUi = require('./mycelium_desktop/renderer/ask_first_ui.js');
const emptyPlan = { reads: [], writes: [], commands: [], tiers_required: ['T1'], estimated_steps: 1, verification_checks: [] };
const isEmpty = askUi.isEmptyPreflightPlan(emptyPlan);
const html = askUi.renderPreflightPlanCardHtml(emptyPlan, { contractId: 'ctr-empty' });
const receiptHtml = askUi.renderRunReceiptCardHtml({
  contractId: 'ctr-empty',
  verdict: 'UNVERIFIED',
  reason: 'No verifiable action or file change was executed.'
});
console.log(JSON.stringify({ isEmpty, html, receiptHtml }));
"""
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["isEmpty"] is True
    assert "Empty plan" in out["html"]
    assert "disabled" in out["html"]
    assert "UNVERIFIED" in out["receiptHtml"]
    assert "No verifiable action or file change was executed." in out["receiptHtml"]


def test_main_js_relay_and_workspace_sync_guards() -> None:
    main_js = (ROOT / "mycelium_desktop" / "main.js").read_text(encoding="utf-8")
    # Empty plan must not blindly return VERIFIED
    assert "hasVerifiableAction" in main_js
    assert "NO_ACTION" in main_js
    assert "No verifiable action or file change was executed." in main_js
    # Workspace tree refresh must fire when live agent saves a file
    assert "agent_file_saved" in main_js
    assert "handleNativeWorkspaceTree()" in main_js


def test_app_js_wires_token_tally_and_browser_intent_routing() -> None:
    app_js = (ROOT / "mycelium_desktop" / "renderer" / "app.js").read_text(encoding="utf-8")
    assert "updateTokenTally" in app_js
    assert "ev.tokens" in app_js
    assert "isBrowserIntent" in app_js
    assert "youtube" in app_js.lower()
    # Never default missing verdict to VERIFIED
    assert "|| 'VERIFIED'" not in app_js


def test_lean_snapshot_formatter_dedupes_and_skips_noise() -> None:
    elements = [
        {"ref": 1, "tag": "a", "label": "Show HN: Demo", "href": "https://example.com/demo"},
        {"ref": 2, "tag": "a", "label": "Show HN: Demo", "href": "https://example.com/demo"},
        {"ref": 3, "tag": "a", "label": "x", "href": "https://news.ycombinator.com/vote"},
        {"ref": 4, "tag": "a", "label": "Jump", "href": "javascript:void(0)"},
    ]
    text = format_snapshot_elements(elements)
    assert text.count("Show HN: Demo") == 1
    assert "javascript:void(0)" not in text
    assert " -> https://example.com/demo" in text
