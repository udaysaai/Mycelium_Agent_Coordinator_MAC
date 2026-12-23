"""
mac/freehand_agent.py - Single Free-Hand Agent Tool Loop (Zero Hardcoded Routing)

Every natural-language message in Agent mode goes straight to the active configured LLM
with a compact structured tool set. No hardcoded site maps or phrase triggers sit in
front of the model. Safety controls stay strictly at the execution boundary:
  - Workspace path confinement for file_read (T0) and file_write (T1)
  - HOL Guard approval gating for shell_run (T2)
  - Retry + provider fallback relay on transient 429/503/529/timeout errors
  - Out-of-band disk verification (0-action runs are never marked VERIFIED)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_browser_agent import (  # noqa: E402
    LiveBrowserAgent,
    ProviderCallError,
    call_llm_with_retry_and_fallback,
    call_real_llm,
    emit_event,
    format_provider_error,
    sha256_file,
)

FREEHAND_SYSTEM_PROMPT = """You are MAC, a free-hand AI agent running inside the user's desktop workspace.
You decide directly which tool (if any) to call for any user request in any language.
Reply with STRICT JSON ONLY (one JSON object per turn, no prose outside JSON):

Available tools:
1. {"tool": "web_open", "url": "https://...", "goal": "..."}
   Open ANY URL in isolated Google Chrome and perform the goal there (browse, watch video, extract links/data, save files).
2. {"tool": "web_search", "query": "...", "goal": "..."}
   Search the live web when no exact URL is known yet.
3. {"tool": "file_read", "path": "relative/path.ext"}
   Read a file inside the active workspace (T0).
4. {"tool": "file_write", "path": "relative/path.ext", "content": "..."}
   Write a file inside the active workspace (T1, verified on disk).
5. {"tool": "shell_run", "command": "..."}
   Request execution of a shell command inside the workspace (T2, gated by HOL Guard approval).
6. {"tool": "ask_user", "questions": [{"id": "q1", "label": "...", "options": ["A", "B"], "default": "A"}]}
   Ask 1-3 concise clickable clarifying questions ONLY when the request is genuinely ambiguous.
7. {"tool": "reply", "text": "..."}
   Answer directly when no tool is needed, or summarize after completing tool work.

Rules:
- Never fabricate tool results, file contents, URLs, or execution status.
- For browser tasks (opening websites, watching videos, scraping pages), call web_open or web_search directly.
- For risky/shell actions, call shell_run so HOL Guard asks the operator for approval before executing.
- Keep file paths relative to the workspace.
"""


def _resolve_workspace_path(workspace_dir: Path, raw_path: str) -> Path:
    """Resolve a relative path strictly inside workspace_dir (block traversal)."""
    root = workspace_dir.resolve()
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        raise ValueError("Empty file path.")
    candidate = (root / cleaned).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise RuntimeError(f"Blocked path traversal outside workspace: {cleaned}") from exc
    return candidate


def _parse_tool_call(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    if "```" in text:
        m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
        if m:
            text = m.group(1).strip()
    if not (text.startswith("{") and text.endswith("}")):
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            text = m.group(0)
    data = json.loads(text)
    if not isinstance(data, dict) or "tool" not in data:
        return {"tool": "reply", "text": raw_text.strip()}
    return data


def _compute_call_hash(command: str) -> str:
    return hashlib.sha256(str(command or "").encode("utf-8")).hexdigest()[:16]


class FreehandAgent:
    """LLM-directed tool loop with execution-boundary safety enforcement."""

    def __init__(
        self,
        workspace_dir: Path,
        provider: str,
        model: str,
        api_key: str,
        base_url: str = "",
        headless: bool = False,
        max_steps: int = 8,
        fallback_chain: Optional[List[Dict[str, str]]] = None,
        retry_delays: tuple[float, ...] = (1.5, 3.0),
        llm_fn: Callable[..., tuple[str, int]] = call_real_llm,
        sleep_fn: Callable[[float], None] = time.sleep,
        emit_fn: Callable[[str, Dict[str, Any]], None] = emit_event,
        approval_fn: Optional[Callable[[str, str], bool]] = None,
        browser_runner: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    ):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.provider = provider
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.headless = headless
        self.max_steps = max(1, min(int(max_steps), 20))
        self.retry_delays = retry_delays
        self.llm_fn = llm_fn
        self.sleep_fn = sleep_fn
        self.emit_fn = emit_fn
        self.approval_fn = approval_fn
        self.browser_runner = browser_runner
        self._aborted = False

        self.provider_chain: List[Dict[str, str]] = [
            {"provider": provider, "model": model, "api_key": api_key, "base_url": base_url}
        ]
        if fallback_chain:
            for item in fallback_chain:
                p = str(item.get("provider") or "").lower().strip()
                if not p or any(e["provider"].lower() == p for e in self.provider_chain):
                    continue
                self.provider_chain.append({
                    "provider": p,
                    "model": str(item.get("model") or ""),
                    "api_key": str(item.get("api_key") or ""),
                    "base_url": str(item.get("base_url") or ""),
                })

    def abort(self) -> None:
        self._aborted = True

    def _run_browser(self, goal: str, start_url: str) -> Dict[str, Any]:
        if self.browser_runner is not None:
            return self.browser_runner(goal, start_url)
        agent = LiveBrowserAgent(
            workspace_dir=self.workspace_dir,
            provider=self.provider,
            model=self.model,
            api_key=self.api_key,
            base_url=self.base_url,
            headless=self.headless,
            max_steps=15,
            fallback_chain=self.provider_chain[1:],
            retry_delays=self.retry_delays,
            approval_fn=self.approval_fn,
        )
        return agent.run(goal=goal, start_url=start_url)

    def run(self, user_prompt: str) -> Dict[str, Any]:
        history: List[str] = []
        total_tokens = 0
        verified_actions = 0
        saved_files: List[Dict[str, Any]] = []
        recorded_steps: List[Dict[str, Any]] = []
        relay_events: List[Dict[str, Any]] = []
        final_url = ""
        started_at = time.time()

        self.emit_fn(
            "freehand_start",
            {"prompt": user_prompt, "provider": self.provider, "model": self.model, "workspace": str(self.workspace_dir)},
        )

        for step_num in range(1, self.max_steps + 1):
            if self._aborted:
                self.emit_fn("freehand_aborted", {"step": step_num})
                return {"ok": False, "status": "ABORTED", "total_tokens": total_tokens, "saved_files": saved_files}

            prompt_body = (
                f"USER REQUEST: {user_prompt}\n"
                f"WORKSPACE: {self.workspace_dir}\n"
                f"HISTORY:\n{chr(10).join(history[-10:]) or '(none)'}\n"
            )

            t_llm = time.time()
            raw_reply, tok, active_entry, step_relays = call_llm_with_retry_and_fallback(
                provider_chain=self.provider_chain,
                messages=[
                    {"role": "system", "content": FREEHAND_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt_body},
                ],
                llm_fn=self.llm_fn,
                retry_delays=self.retry_delays,
                sleep_fn=self.sleep_fn,
                emit_fn=self.emit_fn,
                step_num=step_num,
            )
            llm_ms = int((time.time() - t_llm) * 1000)
            total_tokens += tok
            relay_events.extend(step_relays)
            if active_entry["provider"] != self.provider:
                self.provider = active_entry["provider"]
                self.model = active_entry.get("model", "")
                self.api_key = active_entry.get("api_key", "")
                self.base_url = active_entry.get("base_url", "")
                self.provider_chain = [active_entry] + [
                    e for e in self.provider_chain if e["provider"] != active_entry["provider"]
                ]

            call = _parse_tool_call(raw_reply)
            tool = str(call.get("tool") or "").lower().strip()
            t_tool = time.time()

            if tool == "web_open":
                url = str(call.get("url") or "").strip()
                if not url.startswith(("http://", "https://")):
                    history.append(f"Step {step_num}: rejected invalid URL '{url}' (must start with http/https)")
                    continue
                goal = str(call.get("goal") or user_prompt)
                self.emit_fn("freehand_tool", {"step": step_num, "tool": "web_open", "url": url, "tokens": tok, "llmMs": llm_ms})
                res = self._run_browser(goal=goal, start_url=url)
                tool_ms = int((time.time() - t_tool) * 1000)
                total_tokens += int(res.get("total_tokens", 0))
                if res.get("final_url"):
                    final_url = str(res["final_url"])
                if isinstance(res.get("saved_files"), list):
                    saved_files.extend(res["saved_files"])
                if isinstance(res.get("recorded_steps"), list):
                    recorded_steps.extend(res["recorded_steps"])
                if res.get("ok"):
                    verified_actions += 1
                    summary = str(res.get("summary") or f"Opened {final_url or url}")
                    history.append(f"Step {step_num}: web_open({url}) ok ({tool_ms}ms) -> {summary}")
                    result = {
                        "ok": True,
                        "status": "VERIFIED" if verified_actions > 0 else "UNVERIFIED",
                        "summary": summary,
                        "steps": step_num,
                        "total_tokens": total_tokens,
                        "elapsed_ms": int((time.time() - started_at) * 1000),
                        "saved_files": saved_files,
                        "recorded_steps": recorded_steps,
                        "final_url": final_url or url,
                        "workspace": str(self.workspace_dir),
                        "relay_events": relay_events,
                    }
                    self.emit_fn("freehand_done", result)
                    return result
                err = str(res.get("error") or res.get("status") or "browser failed")
                history.append(f"Step {step_num}: web_open({url}) failed: {err}")
                return {
                    "ok": False,
                    "status": "FAILED",
                    "error": err,
                    "total_tokens": total_tokens,
                    "workspace": str(self.workspace_dir),
                }

            if tool == "web_search":
                query = str(call.get("query") or user_prompt).strip()
                search_url = f"https://duckduckgo.com/?q={urllib.parse.quote_plus(query[:160])}"
                goal = str(call.get("goal") or user_prompt)
                self.emit_fn("freehand_tool", {"step": step_num, "tool": "web_search", "query": query, "url": search_url, "tokens": tok, "llmMs": llm_ms})
                res = self._run_browser(goal=goal, start_url=search_url)
                total_tokens += int(res.get("total_tokens", 0))
                if res.get("final_url"):
                    final_url = str(res["final_url"])
                if isinstance(res.get("saved_files"), list):
                    saved_files.extend(res["saved_files"])
                if isinstance(res.get("recorded_steps"), list):
                    recorded_steps.extend(res["recorded_steps"])
                if res.get("ok"):
                    verified_actions += 1
                    summary = str(res.get("summary") or f"Searched '{query}'")
                    result = {
                        "ok": True,
                        "status": "VERIFIED",
                        "summary": summary,
                        "steps": step_num,
                        "total_tokens": total_tokens,
                        "elapsed_ms": int((time.time() - started_at) * 1000),
                        "saved_files": saved_files,
                        "recorded_steps": recorded_steps,
                        "final_url": final_url or search_url,
                        "workspace": str(self.workspace_dir),
                        "relay_events": relay_events,
                    }
                    self.emit_fn("freehand_done", result)
                    return result
                err = str(res.get("error") or res.get("status") or "web search failed")
                return {
                    "ok": False,
                    "status": "FAILED",
                    "error": err,
                    "total_tokens": total_tokens,
                    "workspace": str(self.workspace_dir),
                }

            if tool == "file_read":
                rel = str(call.get("path") or "")
                try:
                    target = _resolve_workspace_path(self.workspace_dir, rel)
                    content = target.read_text(encoding="utf-8", errors="replace")[:4000]
                    verified_actions += 1
                    tool_ms = int((time.time() - t_tool) * 1000)
                    history.append(f"Step {step_num}: file_read({rel}) -> {len(content)} chars:\n{content}")
                    self.emit_fn("freehand_tool", {"step": step_num, "tool": "file_read", "path": rel, "bytes": len(content), "tokens": tok, "llmMs": llm_ms, "toolMs": tool_ms})
                except Exception as exc:
                    history.append(f"Step {step_num}: file_read({rel}) error: {exc}")
                    self.emit_fn("freehand_tool", {"step": step_num, "tool": "file_read_error", "path": rel, "error": str(exc), "tokens": tok, "llmMs": llm_ms})

            elif tool == "file_write":
                rel = str(call.get("path") or "")
                content = str(call.get("content") or "")
                try:
                    target = _resolve_workspace_path(self.workspace_dir, rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    size = target.stat().st_size
                    digest = sha256_file(target)
                    proof = {
                        "path": str(target),
                        "filename": target.name,
                        "size_bytes": size,
                        "sha256": digest,
                        "verified": size > 0,
                    }
                    saved_files.append(proof)
                    if size > 0:
                        verified_actions += 1
                    tool_ms = int((time.time() - t_tool) * 1000)
                    history.append(f"Step {step_num}: file_write({rel}) verified ({size} bytes, sha256={digest[:12]})")
                    self.emit_fn("agent_file_saved", {"step": step_num, **proof, "tokens": tok, "llmMs": llm_ms, "browserMs": tool_ms})
                except Exception as exc:
                    history.append(f"Step {step_num}: file_write({rel}) error: {exc}")
                    self.emit_fn("freehand_tool", {"step": step_num, "tool": "file_write_error", "path": rel, "error": str(exc), "tokens": tok, "llmMs": llm_ms})

            elif tool == "shell_run":
                command = str(call.get("command") or "").strip()
                if not command:
                    history.append(f"Step {step_num}: shell_run rejected (empty command)")
                    continue
                call_hash = _compute_call_hash(command)
                if self.approval_fn is None:
                    # Emit HOL Guard request so Electron UI blocks until operator approves
                    self.emit_fn(
                        "freehand_hol_required",
                        {
                            "step": step_num,
                            "command": command,
                            "callHash": call_hash,
                            "target": str(self.workspace_dir),
                            "tokens": tok,
                            "llmMs": llm_ms,
                        },
                    )
                    return {
                        "ok": True,
                        "status": "AWAITING_HOL_APPROVAL",
                        "command": command,
                        "callHash": call_hash,
                        "total_tokens": total_tokens,
                        "workspace": str(self.workspace_dir),
                    }
                approved = bool(self.approval_fn(command, call_hash))
                if not approved:
                    history.append(f"Step {step_num}: shell_run rejected by HOL Guard ({call_hash})")
                    self.emit_fn("freehand_tool", {"step": step_num, "tool": "shell_rejected", "command": command, "callHash": call_hash})
                    return {
                        "ok": True,
                        "status": "REJECTED_BY_OPERATOR",
                        "command": command,
                        "callHash": call_hash,
                        "total_tokens": total_tokens,
                        "workspace": str(self.workspace_dir),
                    }
                proc = subprocess.run(
                    command,
                    shell=True,
                    cwd=str(self.workspace_dir),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                out = (proc.stdout + proc.stderr).strip()[:3000]
                if proc.returncode == 0:
                    verified_actions += 1
                history.append(f"Step {step_num}: shell_run exit={proc.returncode}:\n{out}")
                self.emit_fn("freehand_tool", {"step": step_num, "tool": "shell_run", "command": command, "exit_code": proc.returncode, "tokens": tok, "llmMs": llm_ms})

            elif tool == "ask_user":
                questions = call.get("questions") if isinstance(call.get("questions"), list) else []
                self.emit_fn("freehand_ask_user", {"step": step_num, "questions": questions[:3], "tokens": tok, "llmMs": llm_ms})
                return {
                    "ok": True,
                    "status": "AWAITING_USER",
                    "questions": questions[:3],
                    "total_tokens": total_tokens,
                    "workspace": str(self.workspace_dir),
                }

            elif tool == "reply":
                reply_text = str(call.get("text") or "").strip()
                self.emit_fn("freehand_reply", {"step": step_num, "text": reply_text, "tokens": tok, "llmMs": llm_ms})
                status = "VERIFIED" if verified_actions > 0 else "UNVERIFIED"
                reason = "" if verified_actions > 0 else "Direct LLM reply (no file or browser action executed)."
                result = {
                    "ok": True,
                    "status": status,
                    "reason": reason,
                    "summary": reply_text,
                    "steps": step_num,
                    "total_tokens": total_tokens,
                    "elapsed_ms": int((time.time() - started_at) * 1000),
                    "saved_files": saved_files,
                    "recorded_steps": recorded_steps,
                    "final_url": final_url,
                    "workspace": str(self.workspace_dir),
                    "relay_events": relay_events,
                }
                self.emit_fn("freehand_done", result)
                return result

            else:
                history.append(f"Step {step_num}: unknown tool '{tool}'")

        return {
            "ok": False,
            "status": "MAX_STEPS_REACHED",
            "total_tokens": total_tokens,
            "saved_files": saved_files,
            "workspace": str(self.workspace_dir),
        }


def _main_cli() -> None:
    parser = argparse.ArgumentParser(description="MAC Free-Hand Agent Tool Loop")
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--provider", default="groq")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--max-steps", type=int, default=8)
    args = parser.parse_args()

    api_key = os.environ.get("MAC_AGENT_API_KEY", "")
    fallback_chain: List[Dict[str, str]] = []
    raw_chain = os.environ.get("MAC_AGENT_FALLBACK_CHAIN", "").strip()
    if raw_chain:
        try:
            parsed = json.loads(raw_chain)
            if isinstance(parsed, list):
                fallback_chain = [item for item in parsed if isinstance(item, dict)]
        except Exception:
            fallback_chain = []

    agent = FreehandAgent(
        workspace_dir=Path(args.workspace),
        provider=args.provider,
        model=args.model,
        api_key=api_key,
        base_url=args.base_url,
        headless=args.headless,
        max_steps=args.max_steps,
        fallback_chain=fallback_chain,
    )
    try:
        res = agent.run(args.prompt)
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        clean_err = exc.clean_message if isinstance(exc, ProviderCallError) else format_provider_error(args.provider, None, str(exc))
        emit_event("agent_error", {"error": clean_err})
        sys.exit(1)


if __name__ == "__main__":
    _main_cli()
