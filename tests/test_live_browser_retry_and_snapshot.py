"""Focused tests for live_browser_agent retry/relay, href-aware snapshots, and clean errors."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mac"))

from live_browser_agent import (  # noqa: E402
    LiveBrowserAgent,
    ProviderCallError,
    SYSTEM_PROMPT,
    call_llm_with_retry_and_fallback,
    format_provider_error,
    format_snapshot_elements,
)


def test_503_triggers_backoff_retry_and_fallback_relay_without_losing_step() -> None:
    calls: List[str] = []
    sleeps: List[float] = []
    events: List[Dict[str, Any]] = []

    def fake_llm(provider: str, model: str, api_key: str, messages: List[Dict[str, str]], base_url: str = "") -> tuple[str, int]:
        calls.append(provider)
        if provider == "gemini":
            raise ProviderCallError(
                provider="gemini",
                status_code=503,
                message=format_provider_error(
                    "gemini",
                    503,
                    json.dumps({"error": {"code": 503, "message": "This model is currently experiencing high demand."}}),
                ),
                transient=True,
            )
        return json.dumps({"action": "extract_and_save", "filename": "hn.md", "content": "# Top\n"}), 120

    chain = [
        {"provider": "gemini", "model": "gemini-helium", "api_key": "fake-gemini", "base_url": ""},
        {"provider": "groq", "model": "openai/gpt-oss-120b", "api_key": "fake-groq", "base_url": ""},
    ]
    step_history = ["Step 1: goto https://news.ycombinator.com/"]
    text, tokens, active, relays = call_llm_with_retry_and_fallback(
        provider_chain=chain,
        messages=[{"role": "user", "content": "\n".join(step_history)}],
        llm_fn=fake_llm,
        retry_delays=(1.5, 3.0),
        sleep_fn=sleeps.append,
        emit_fn=lambda etype, payload: events.append({"type": etype, **payload}),
        step_num=2,
    )

    assert "extract_and_save" in text
    assert tokens == 120
    assert active["provider"] == "groq"
    # gemini tried 3 times (initial + 2 retries), then relayed to groq
    assert calls == ["gemini", "gemini", "gemini", "groq"]
    assert sleeps == [1.5, 3.0]
    assert step_history == ["Step 1: goto https://news.ycombinator.com/"]
    assert any(
        r.get("kind") == "relay" and r.get("from_provider") == "gemini" and r.get("to_provider") == "groq" and "Step 2" in r.get("message", "")
        for r in relays
    )
    assert any(ev.get("type") == "agent_relay" and "gemini HTTP 503 -> switching to groq" in ev.get("message", "") for ev in events)


def test_snapshot_formatter_and_prompt_include_resolved_href() -> None:
    elements = [
        {"ref": 12, "tag": "a", "label": "Show HN: Mycelium", "href": "https://example.com/mycelium"},
        {"ref": 13, "tag": "button", "label": "Next", "href": ""},
    ]
    formatted = format_snapshot_elements(elements)
    assert '[12] a "Show HN: Mycelium" -> https://example.com/mycelium' in formatted
    assert '[13] button "Next"' in formatted
    assert "immediately call \"extract_and_save\" instead of scrolling unnecessarily" in SYSTEM_PROMPT


def test_capture_snapshot_resolves_relative_href_in_real_browser(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    agent = LiveBrowserAgent(
        workspace_dir=tmp_path,
        provider="groq",
        model="openai/gpt-oss-120b",
        api_key="fake",
        headless=True,
    )
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(
            """<html><head><base href="https://news.ycombinator.com/"></head>
               <body><main>
                 <div class="athing"><span class="titleline"><a href="item?id=42">Sample Post Title</a></span></div>
               </main></body></html>"""
        )
        snap = agent._capture_snapshot(page)
        browser.close()

    links = [e for e in snap["elements"] if e["tag"] == "a"]
    assert len(links) >= 1
    assert links[0]["href"] == "https://news.ycombinator.com/item?id=42"


def test_format_provider_error_single_line_no_raw_json() -> None:
    raw = json.dumps(
        {
            "error": {
                "code": 503,
                "message": "This model is currently experiencing high demand.\nPlease try again later.",
                "status": "UNAVAILABLE",
            }
        }
    )
    clean = format_provider_error("gemini", 503, raw)
    assert clean == "gemini HTTP 503: This model is currently experiencing high demand. Please try again later."
    assert "{" not in clean
    assert "\n" not in clean
    assert "\\n" not in clean
