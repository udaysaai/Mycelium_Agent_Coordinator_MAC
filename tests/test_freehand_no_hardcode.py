"""Tests verifying the Free-Hand Agent tool loop has zero hardcoded site routing and keeps HOL Guard."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "mac"))

from freehand_agent import FreehandAgent  # noqa: E402


def test_unseen_domain_lets_llm_choose_web_open_without_site_dict(tmp_path: Path) -> None:
    seen_browser: List[tuple[str, str]] = []
    events: List[Dict[str, Any]] = []

    def fake_llm(provider: str, model: str, api_key: str, messages: List[Dict[str, str]], base_url: str = "") -> tuple[str, int]:
        return json.dumps({
            "tool": "web_open",
            "url": "https://docs.python.org/3/tutorial/",
            "goal": "grab the tutorial title",
        }), 85

    def fake_browser(goal: str, start_url: str) -> Dict[str, Any]:
        seen_browser.append((goal, start_url))
        return {
            "ok": True,
            "summary": "The Python Tutorial",
            "final_url": start_url,
            "total_tokens": 210,
            "saved_files": [],
            "recorded_steps": [{"action_type": "navigate", "url": start_url}],
        }

    agent = FreehandAgent(
        workspace_dir=tmp_path,
        provider="groq",
        model="openai/gpt-oss-120b",
        api_key="fake",
        llm_fn=fake_llm,
        emit_fn=lambda etype, payload: events.append({"type": etype, **payload}),
        browser_runner=fake_browser,
    )
    res = agent.run("open docs.python.org and grab the tutorial title")

    assert res["ok"] is True
    assert res["status"] == "VERIFIED"
    assert res["total_tokens"] == 295
    assert seen_browser == [("grab the tutorial title", "https://docs.python.org/3/tutorial/")]
    assert any(ev["type"] == "freehand_tool" and ev["tool"] == "web_open" for ev in events)


def test_direct_reply_is_never_marked_verified(tmp_path: Path) -> None:
    def fake_llm(provider: str, model: str, api_key: str, messages: List[Dict[str, str]], base_url: str = "") -> tuple[str, int]:
        return json.dumps({"tool": "reply", "text": "Hello! What would you like to do?"}), 40

    agent = FreehandAgent(
        workspace_dir=tmp_path,
        provider="groq",
        model="openai/gpt-oss-120b",
        api_key="fake",
        llm_fn=fake_llm,
        emit_fn=lambda *_args, **_kw: None,
    )
    res = agent.run("namaste bhai")
    assert res["ok"] is True
    assert res["status"] == "UNVERIFIED"
    assert "no file or browser action" in res["reason"].lower()


def test_shell_run_always_triggers_hol_guard_without_executing(tmp_path: Path) -> None:
    events: List[Dict[str, Any]] = []

    def fake_llm(provider: str, model: str, api_key: str, messages: List[Dict[str, str]], base_url: str = "") -> tuple[str, int]:
        return json.dumps({"tool": "shell_run", "command": "dir"}), 32

    agent = FreehandAgent(
        workspace_dir=tmp_path,
        provider="groq",
        model="openai/gpt-oss-120b",
        api_key="fake",
        llm_fn=fake_llm,
        emit_fn=lambda etype, payload: events.append({"type": etype, **payload}),
        approval_fn=None,
    )
    res = agent.run("check files in this folder")

    assert res["ok"] is True
    assert res["status"] == "AWAITING_HOL_APPROVAL"
    assert res["command"] == "dir"
    assert len(res["callHash"]) == 16
    assert any(ev["type"] == "freehand_hol_required" and ev["command"] == "dir" for ev in events)


def test_file_write_verifies_on_disk_and_blocks_traversal(tmp_path: Path) -> None:
    calls = 0

    def fake_llm(provider: str, model: str, api_key: str, messages: List[Dict[str, str]], base_url: str = "") -> tuple[str, int]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.dumps({"tool": "file_write", "path": "../escape.txt", "content": "nope"}), 20
        if calls == 2:
            return json.dumps({"tool": "file_write", "path": "note.txt", "content": "hello world"}), 25
        return json.dumps({"tool": "reply", "text": "Saved note.txt"}), 15

    agent = FreehandAgent(
        workspace_dir=tmp_path,
        provider="groq",
        model="openai/gpt-oss-120b",
        api_key="fake",
        llm_fn=fake_llm,
        emit_fn=lambda *_args, **_kw: None,
    )
    res = agent.run("save hello world to note.txt")

    assert not (tmp_path.parent / "escape.txt").exists()
    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello world"
    assert res["status"] == "VERIFIED"
    assert res["saved_files"][0]["verified"] is True


def test_freehand_agent_has_no_hardcoded_site_dictionary() -> None:
    src = (ROOT / "mac" / "freehand_agent.py").read_text(encoding="utf-8")
    assert "KNOWN_SITES" not in src
    assert "youtube.com" not in src.lower()
    assert "reddit.com" not in src.lower()
