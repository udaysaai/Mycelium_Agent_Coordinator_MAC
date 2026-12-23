"""
mac/live_browser_agent.py - Real Live Browser + Workspace Agent (Playwright + Real Configured LLM)

Zero mock portals, zero hardcoded selectors, zero personal browser profile attach.
Streams JSON-line events to stdout so the Electron main process relays every live step
directly into the Agent UI.

Supported LLM actions:
  - {"action": "goto", "url": "..."}
  - {"action": "click", "ref": 12, "reason": "..."}
  - {"action": "type", "ref": 5, "text": "...", "submit": false, "reason": "..."}
  - {"action": "scroll", "direction": "down|up"}
  - {"action": "extract_and_save", "filename": "result.md", "content": "...", "reason": "..."}
  - {"action": "ask_human", "reason": "login/captcha/otp needed"}
  - {"action": "done", "summary": "..."}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504, 529}


class ProviderCallError(RuntimeError):
    """Structured LLM provider error with clean human message."""

    def __init__(self, provider: str, status_code: Optional[int], message: str, transient: bool = False):
        self.provider = provider
        self.status_code = status_code
        self.clean_message = message
        self.transient = transient
        super().__init__(message)


def format_provider_error(provider: str, status_code: Optional[int], raw_detail: str) -> str:
    """Extract a concise single-line human error message from provider error bodies."""
    prov = (provider or "llm").lower().strip()
    detail_str = str(raw_detail or "").strip()
    extracted = ""

    if detail_str:
        # Try direct JSON parse, or locate embedded JSON object
        candidate = detail_str
        if not (candidate.startswith("{") and candidate.endswith("}")):
            m = re.search(r"\{[\s\S]*\}", candidate)
            if m:
                candidate = m.group(0)
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    extracted = str(err.get("message") or err.get("status") or "")
                elif isinstance(err, str):
                    extracted = err
                if not extracted:
                    for key in ("message", "detail", "reason"):
                        val = parsed.get(key)
                        if isinstance(val, str) and val.strip():
                            extracted = val
                            break
        except Exception:
            pass

    msg = re.sub(r"\s+", " ", (extracted or detail_str)).strip()
    if len(msg) > 220:
        msg = msg[:217] + "..."

    if status_code is not None:
        return f"{prov} HTTP {status_code}: {msg}" if msg else f"{prov} HTTP {status_code}"
    return f"{prov}: {msg}" if msg else f"{prov}: request failed"


def is_transient_error(exc: Exception) -> bool:
    """Return True for retryable rate-limit, overload, 5xx, or timeout errors."""
    if isinstance(exc, ProviderCallError):
        return bool(exc.transient)
    if isinstance(exc, (TimeoutError, socket.timeout, urllib.error.URLError)):
        return True
    txt = str(exc)
    if re.search(r"\bHTTP\s+(429|500|502|503|504|529)\b", txt, re.IGNORECASE):
        return True
    if re.search(r"\b(timed?\s*out|rate\s*limit|overloaded|high demand|temporarily unavailable)\b", txt, re.IGNORECASE):
        return True
    return False


def format_snapshot_elements(elements: List[Dict[str, Any]]) -> str:
    """Format captured DOM elements compactly, deduping links and stripping noise URLs."""
    lines: List[str] = []
    seen_pairs: set[tuple[str, str]] = set()
    for e in elements:
        ref = e.get("ref")
        tag = str(e.get("tag", "el")).lower()
        label = re.sub(r"\s+", " ", str(e.get("label") or "")).strip()[:80]
        href = str(e.get("href") or "").strip()
        if href.lower().startswith("javascript:") or href == "#":
            href = ""
        if len(href) > 120:
            href = href[:120]
        # Skip tiny noisy 1-char anchor icons (e.g., vote arrows)
        if tag == "a" and len(label) < 2 and not e.get("role") == "button":
            continue
        # Deduplicate repeated (label, href) pairs to trim token spend
        if label and href:
            key = (label.lower(), href)
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
        if label:
            line = f'[{ref}] {tag} "{label}"'
        else:
            line = f"[{ref}] {tag}"
        if href:
            line += f" -> {href}"
        lines.append(line)
    return "\n".join(lines)

MUTATING_LABEL_RE = re.compile(
    r"\b(submit|send|post|delete|remove|buy|purchase|pay|checkout|publish|confirm|login|sign\s*in|transfer|destroy)\b",
    re.IGNORECASE,
)

URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+", re.IGNORECASE)
DOMAIN_RE = re.compile(
    r"\b([a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.(?:com|org|net|io|dev|ai|in|co|edu|gov|tv|me|gg)(?:/[^\s<>'\"`)\]]*)?)\b",
    re.IGNORECASE,
)

KNOWN_SITES: Dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "youtu.be": "https://www.youtube.com",
    "hacker news": "https://news.ycombinator.com",
    "hackernews": "https://news.ycombinator.com",
    "github": "https://github.com",
    "reddit": "https://www.reddit.com",
    "wikipedia": "https://en.wikipedia.org",
    "google": "https://www.google.com",
    "stackoverflow": "https://stackoverflow.com",
    "stack overflow": "https://stackoverflow.com",
    "twitter": "https://x.com",
    "linkedin": "https://www.linkedin.com",
    "amazon": "https://www.amazon.com",
}

_LOCAL_FILE_OPEN_RE = re.compile(
    r"\b(?:open|read|edit|summarize|parse|check)\s+[\w.\-/\\]+\.(?:csv|xlsx|xls|md|txt|json|py|js|ts|html|css|pdf|docx|log|yml|yaml)\b",
    re.IGNORECASE,
)
_BROWSER_VERB_RE = re.compile(
    r"\b(go\s+to|goto|open|visit|browse|scrape|navigate\s+to|search\s+(?:on|for)|watch\s+(?:a\s+|the\s+)?(?:random\s+)?video|look\s+up)\b",
    re.IGNORECASE,
)


def is_browser_intent(goal: str) -> bool:
    """Detect natural-language web/browser tasks even without an explicit https:// URL."""
    text = (goal or "").strip()
    if not text:
        return False
    if URL_RE.search(text):
        return True
    lower = text.lower()
    if _LOCAL_FILE_OPEN_RE.search(text) and not any(site in lower for site in KNOWN_SITES):
        return False
    if DOMAIN_RE.search(text):
        return True
    if any(re.search(rf"\b{re.escape(site)}\b", lower) for site in KNOWN_SITES):
        return True
    if re.search(r"\b(wh?atch|play)\b.*\b(video|youtube|song|music|trailer)\b", lower):
        return True
    if re.search(r"^(browse|visit|scrape|search\s+the\s+web|google)\b", lower):
        return True
    return False


def emit_event(event_type: str, data: Dict[str, Any]) -> None:
    """Emit a single JSON-line event for Electron streaming."""
    payload = {"type": event_type, "ts": time.time(), **data}
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def extract_start_url(goal: str, explicit_url: Optional[str] = None) -> str:
    if explicit_url and explicit_url.strip().startswith(("http://", "https://")):
        return explicit_url.strip()
    text = (goal or "").strip()
    m = URL_RE.search(text)
    if m:
        return m.group(0).rstrip(".,;)")
    lower = text.lower()
    # Check bare domain names (e.g., "open news.ycombinator.com")
    dm = DOMAIN_RE.search(text)
    if dm:
        return "https://" + dm.group(1).rstrip(".,;)")
    # Map well-known site names safely
    for site, url in KNOWN_SITES.items():
        if re.search(rf"\b{re.escape(site)}\b", lower):
            return url
    query = urllib.parse.quote_plus(text[:120])
    return f"https://duckduckgo.com/?q={query}"


def sanitize_workspace_filename(filename: str) -> str:
    """Prevent path traversal while keeping clean relative filenames."""
    raw = str(filename or "result.md").replace("\\", "/").strip()
    name = Path(raw).name
    name = re.sub(r"[^a-zA-Z0-9._\-]", "_", name)
    if not name or name in (".", ".."):
        name = "result.md"
    return name


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_llm_action_json(raw_text: str) -> Dict[str, Any]:
    """Extract strict JSON action object from LLM output."""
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
    if not isinstance(data, dict) or "action" not in data:
        raise ValueError(f"LLM did not return a JSON action object: {raw_text[:200]}")
    return data


def call_real_llm(
    provider: str,
    model: str,
    api_key: str,
    messages: List[Dict[str, str]],
    base_url: str = "",
    timeout_s: int = 45,
) -> tuple[str, int]:
    """
    Call the REAL configured LLM provider over HTTP(S).
    Zero mocks, zero fake fallback resolvers.
    Returns (response_text, estimated_tokens).
    """
    prov = (provider or "groq").lower().strip()
    if prov == "anthropic":
        prov = "claude"

    def _http_post(url: str, headers: Dict[str, str], body_obj: Dict[str, Any]) -> Dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body_obj).encode("utf-8"),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            raw_body = e.read().decode("utf-8", errors="replace")
            clean = format_provider_error(prov, e.code, raw_body)
            raise ProviderCallError(
                provider=prov,
                status_code=e.code,
                message=clean,
                transient=e.code in TRANSIENT_HTTP_CODES,
            ) from e
        except (TimeoutError, socket.timeout) as e:
            clean = format_provider_error(prov, None, f"request timed out after {timeout_s}s")
            raise ProviderCallError(provider=prov, status_code=None, message=clean, transient=True) from e
        except urllib.error.URLError as e:
            clean = format_provider_error(prov, None, str(e.reason))
            raise ProviderCallError(provider=prov, status_code=None, message=clean, transient=True) from e

    if prov == "groq":
        if not api_key:
            raise RuntimeError("Missing Groq API key. Configure GROQ_API_KEY in Settings.")
        data = _http_post(
            "https://api.groq.com/openai/v1/chat/completions",
            {"Authorization": f"Bearer {api_key.strip()}"},
            {"model": model or "llama-3.3-70b-versatile", "messages": messages, "temperature": 0.1, "max_tokens": 2048},
        )
        text = data["choices"][0]["message"]["content"]
        tokens = int(data.get("usage", {}).get("total_tokens", len(text) // 4))
        return text, tokens

    if prov == "openai":
        if not api_key:
            raise RuntimeError("Missing OpenAI API key. Configure OPENAI_API_KEY in Settings.")
        data = _http_post(
            "https://api.openai.com/v1/chat/completions",
            {"Authorization": f"Bearer {api_key.strip()}"},
            {"model": model or "gpt-4o-mini", "messages": messages, "temperature": 0.1, "max_tokens": 2048},
        )
        text = data["choices"][0]["message"]["content"]
        tokens = int(data.get("usage", {}).get("total_tokens", len(text) // 4))
        return text, tokens

    if prov == "custom":
        host = (base_url or "https://openrouter.ai/api/v1").rstrip("/")
        headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key else {}
        data = _http_post(
            f"{host}/chat/completions",
            headers,
            {"model": model, "messages": messages, "temperature": 0.1, "max_tokens": 2048},
        )
        text = data["choices"][0]["message"]["content"]
        tokens = int(data.get("usage", {}).get("total_tokens", len(text) // 4))
        return text, tokens

    if prov == "gemini":
        if not api_key:
            raise RuntimeError("Missing Gemini API key. Configure GEMINI_API_KEY in Settings.")
        if not model:
            raise RuntimeError("No Gemini model selected. Open Settings -> Google Gemini and pick a live model.")
        sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
        contents = [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages
            if m["role"] != "system"
        ]
        body: Dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048},
        }
        if sys_txt:
            body["systemInstruction"] = {"parts": [{"text": sys_txt}]}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key.strip()}"
        data = _http_post(url, {}, body)
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        tokens = int(data.get("usageMetadata", {}).get("totalTokenCount", len(text) // 4))
        return text, tokens

    if prov == "claude":
        if not api_key:
            raise RuntimeError("Missing Anthropic API key. Configure ANTHROPIC_API_KEY in Settings.")
        sys_txt = "\n".join(m["content"] for m in messages if m["role"] == "system")
        chat_msgs = [
            {"role": "assistant" if m["role"] == "assistant" else "user", "content": m["content"]}
            for m in messages
            if m["role"] != "system"
        ]
        data = _http_post(
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": api_key.strip(), "anthropic-version": "2023-06-01"},
            {"model": model or "claude-3-5-sonnet-20241022", "system": sys_txt, "messages": chat_msgs, "max_tokens": 2048},
        )
        text = data["content"][0]["text"]
        usage = data.get("usage", {})
        tokens = int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))
        return text, tokens

    if prov == "ollama":
        host = (base_url or "http://localhost:11434").rstrip("/")
        data = _http_post(
            f"{host}/api/chat",
            {},
            {"model": model or "llama3.2", "messages": messages, "stream": False},
        )
        text = data.get("message", {}).get("content", "")
        return text, len(text) // 4

    raise RuntimeError(f"Unsupported LLM provider: {provider}")


def call_llm_with_retry_and_fallback(
    provider_chain: List[Dict[str, str]],
    messages: List[Dict[str, str]],
    llm_fn: Callable[..., tuple[str, int]] = call_real_llm,
    retry_delays: tuple[float, ...] = (1.5, 3.0),
    sleep_fn: Callable[[float], None] = time.sleep,
    emit_fn: Optional[Callable[[str, Dict[str, Any]], None]] = emit_event,
    step_num: int = 0,
) -> tuple[str, int, Dict[str, str], List[Dict[str, Any]]]:
    """
    Call LLM with short backoff retries on transient errors, then relay across
    remaining configured providers without losing browser tab or step history.
    Returns (response_text, tokens, active_provider_entry, relay_events).
    """
    if not provider_chain:
        raise ProviderCallError("llm", None, "No LLM provider configured.", transient=False)

    relay_events: List[Dict[str, Any]] = []
    last_exc: Optional[Exception] = None

    for idx, entry in enumerate(provider_chain):
        prov = str(entry.get("provider") or "groq").lower().strip()
        model = str(entry.get("model") or "")
        api_key = str(entry.get("api_key") or "")
        base_url = str(entry.get("base_url") or "")

        # Skip keyless non-local providers only if there are other entries to try
        if prov != "ollama" and not api_key and len(provider_chain) > 1:
            continue

        max_attempts = 1 + len(retry_delays)
        for attempt in range(max_attempts):
            try:
                text, tokens = llm_fn(
                    provider=prov,
                    model=model,
                    api_key=api_key,
                    messages=messages,
                    base_url=base_url,
                )
                return text, tokens, entry, relay_events
            except Exception as exc:
                last_exc = exc
                transient = is_transient_error(exc)
                status_code = exc.status_code if isinstance(exc, ProviderCallError) else None
                reason_tag = f"{prov} HTTP {status_code}" if status_code else f"{prov} error"

                if transient and attempt < len(retry_delays):
                    delay = retry_delays[attempt]
                    msg = f"[Retry] {reason_tag} -> retrying in {delay:.1f}s (attempt {attempt + 2}/{max_attempts}, same tab, Step {step_num})"
                    ev = {"step": step_num, "kind": "retry", "from_provider": prov, "status_code": status_code, "delay_s": delay, "message": msg}
                    relay_events.append(ev)
                    if emit_fn:
                        emit_fn("agent_relay", ev)
                    sleep_fn(delay)
                    continue

                if transient and idx + 1 < len(provider_chain):
                    nxt = provider_chain[idx + 1]
                    nxt_prov = str(nxt.get("provider") or "").lower().strip()
                    msg = f"[Relay] {reason_tag} -> switching to {nxt_prov} (same tab, Step {step_num})"
                    ev = {"step": step_num, "kind": "relay", "from_provider": prov, "to_provider": nxt_prov, "status_code": status_code, "message": msg}
                    relay_events.append(ev)
                    if emit_fn:
                        emit_fn("agent_relay", ev)
                    break

                raise exc

    if last_exc:
        raise last_exc
    raise ProviderCallError("llm", None, "All configured LLM providers failed.", transient=False)


SYSTEM_PROMPT = """You are a real live browser + workspace agent controlling Google Chrome via numbered DOM references.
On each turn you receive: user goal, step history, current URL, page title, numbered interactive elements [1]..[N] (including resolved href URLs for links), and a concise text excerpt.
Reply with STRICT JSON ONLY (one action object per turn, no prose outside JSON):
- {"action": "goto", "url": "https://..."}
- {"action": "click", "ref": 12, "reason": "..."}
- {"action": "type", "ref": 5, "text": "...", "submit": false, "reason": "..."}
- {"action": "scroll", "direction": "down"}
- {"action": "extract_and_save", "filename": "result.md", "content": "...", "reason": "..."}
- {"action": "ask_human", "reason": "login/captcha/otp needed"}
- {"action": "done", "summary": "..."}

Rules:
- Use ONLY real data visible on the page snapshot. Never invent facts, prices, links, or titles.
- If all requested items/links are already visible in the current snapshot, immediately call "extract_and_save" instead of scrolling unnecessarily.
- When the goal asks to save data to a file, call "extract_and_save" with real extracted content BEFORE calling "done".
- If a login, OTP, or CAPTCHA blocks progress, call "ask_human".
"""


class LiveBrowserAgent:
    """Real Playwright + real LLM autonomous browser loop."""

    def __init__(
        self,
        workspace_dir: Path,
        provider: str,
        model: str,
        api_key: str,
        base_url: str = "",
        headless: bool = False,
        max_steps: int = 15,
        step_timeout_ms: int = 12000,
        approval_fn: Optional[Callable[[str, str], bool]] = None,
        human_resume_fn: Optional[Callable[[str], None]] = None,
        fallback_chain: Optional[List[Dict[str, str]]] = None,
        retry_delays: tuple[float, ...] = (1.5, 3.0),
    ):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.provider = provider
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.headless = headless
        self.max_steps = max(1, min(int(max_steps), 40))
        self.step_timeout_ms = step_timeout_ms
        self.approval_fn = approval_fn
        self.human_resume_fn = human_resume_fn
        self.retry_delays = retry_delays
        self.provider_chain: List[Dict[str, str]] = [
            {"provider": provider, "model": model, "api_key": api_key, "base_url": base_url}
        ]
        if fallback_chain:
            for item in fallback_chain:
                p = str(item.get("provider") or "").lower().strip()
                if not p:
                    continue
                if any(existing["provider"].lower() == p for existing in self.provider_chain):
                    continue
                self.provider_chain.append({
                    "provider": p,
                    "model": str(item.get("model") or ""),
                    "api_key": str(item.get("api_key") or ""),
                    "base_url": str(item.get("base_url") or ""),
                })
        self._aborted = False
        self.recorded_steps: List[Dict[str, Any]] = []
        self.saved_files: List[Dict[str, Any]] = []
        self.relay_events: List[Dict[str, Any]] = []

    def abort(self) -> None:
        self._aborted = True

    def _capture_snapshot(self, page: Any) -> Dict[str, Any]:
        return page.evaluate(
            """() => {
                const selector = 'a[href], button, input, textarea, select, [role="button"]';
                const nodes = Array.from(document.querySelectorAll(selector));
                const scored = [];
                for (const el of nodes) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width < 2 || rect.height < 2) continue;
                    const style = window.getComputedStyle(el);
                    if (style.visibility === 'hidden' || style.display === 'none') continue;
                    const label = (
                        el.innerText ||
                        el.getAttribute('aria-label') ||
                        el.getAttribute('placeholder') ||
                        el.getAttribute('title') ||
                        el.getAttribute('value') ||
                        ''
                    ).replace(/\\s+/g, ' ').trim().slice(0, 80);
                    let href = '';
                    if (el.tagName === 'A') {
                        try {
                            const rawHref = el.href || new URL(el.getAttribute('href') || '', window.location.href).href || '';
                            href = (rawHref.startsWith('javascript:') || rawHref === window.location.href) ? '' : rawHref.slice(0, 120);
                        } catch (_e) {
                            href = (el.getAttribute('href') || '').slice(0, 120);
                        }
                    }
                    // Skip tiny single-char icon links to keep snapshots lean
                    if (el.tagName === 'A' && label.length < 2) continue;
                    // Prioritize main content links/inputs over tiny nav/footer chrome
                    let score = 0;
                    if (el.closest('main, article, [role="main"], .athing, .titleline')) score += 40;
                    if (el.closest('footer')) score -= 25;
                    if (el.closest('nav')) score -= 10;
                    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'BUTTON') score += 20;
                    if (label.length >= 20) score += 20;
                    else if (label.length >= 8) score += 10;
                    if (href && /^https?:\\/\\//i.test(href) && !href.startsWith(window.location.origin + '/vote')) score += 10;
                    if (rect.top >= 0 && rect.top <= window.innerHeight * 2) score += 5;
                    scored.push({ el, score, label, href, tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || el.tagName.toLowerCase() });
                }
                // Sort by score descending while preserving DOM order for ties
                const selected = scored
                    .map((item, idx) => ({ ...item, idx }))
                    .sort((a, b) => (b.score - a.score) || (a.idx - b.idx))
                    .slice(0, 80)
                    .sort((a, b) => a.idx - b.idx);
                const elements = [];
                let ref = 1;
                for (const item of selected) {
                    item.el.setAttribute('data-mac-ref', String(ref));
                    elements.push({
                        ref,
                        tag: item.tag,
                        role: item.role,
                        label: item.label,
                        href: item.href
                    });
                    ref++;
                }
                const textExcerpt = (document.body ? document.body.innerText : '')
                    .replace(/\\n{3,}/g, '\\n\\n')
                    .trim()
                    .slice(0, 3000);
                return {
                    url: window.location.href,
                    title: document.title || '',
                    elements,
                    textExcerpt
                };
            }"""
        )

    def _precheck_ref_unblocked(self, page: Any, ref: int) -> Dict[str, Any]:
        return page.evaluate(
            """(r) => {
                const el = document.querySelector(`[data-mac-ref="${r}"]`);
                if (!el) return { ok: false, reason: 'REF_NOT_FOUND' };
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 || rect.height === 0) return { ok: false, reason: 'NOT_VISIBLE' };
                const cx = rect.left + rect.width / 2;
                const cy = rect.top + rect.height / 2;
                const top = document.elementFromPoint(cx, cy);
                if (top && !(top === el || el.contains(top))) {
                    return { ok: false, reason: 'OBSCURED_BY_OVERLAY' };
                }
                return {
                    ok: true,
                    label: (el.innerText || el.getAttribute('aria-label') || el.getAttribute('value') || '').trim().slice(0, 80),
                    css: el.id ? '#' + el.id : ''
                };
            }""",
            ref,
        )

    def run(self, goal: str, start_url: Optional[str] = None) -> Dict[str, Any]:
        from playwright.sync_api import sync_playwright

        target_url = extract_start_url(goal, start_url)
        history: List[str] = []
        total_tokens = 0
        started_at = time.time()

        emit_event("agent_start", {"goal": goal, "startUrl": target_url, "provider": self.provider, "model": self.model, "workspace": str(self.workspace_dir)})

        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(channel="chrome", headless=self.headless)
            except Exception:
                browser = pw.chromium.launch(headless=self.headless)

            context = browser.new_context()
            page = context.new_page()
            page.set_default_timeout(self.step_timeout_ms)

            try:
                t_nav = time.time()
                page.goto(target_url, wait_until="domcontentloaded")
                nav_ms = int((time.time() - t_nav) * 1000)
                emit_event("agent_step", {"step": 0, "action": "goto", "url": page.url, "title": page.title(), "browserMs": nav_ms, "llmMs": 0, "latencyMs": nav_ms})

                for step_num in range(1, self.max_steps + 1):
                    if self._aborted:
                        emit_event("agent_aborted", {"step": step_num})
                        return {"ok": False, "status": "ABORTED", "steps": step_num - 1, "total_tokens": total_tokens, "saved_files": self.saved_files}

                    t_snap = time.time()
                    snapshot = self._capture_snapshot(page)
                    snap_ms = int((time.time() - t_snap) * 1000)
                    elem_lines = format_snapshot_elements(snapshot["elements"])
                    user_prompt = (
                        f"GOAL: {goal}\n"
                        f"WORKSPACE: {self.workspace_dir}\n"
                        f"CURRENT URL: {snapshot['url']}\n"
                        f"TITLE: {snapshot['title']}\n"
                        f"HISTORY:\n{chr(10).join(history[-8:]) or '(none)'}\n\n"
                        f"ELEMENTS:\n{elem_lines}\n\n"
                        f"VISIBLE TEXT EXCERPT:\n{snapshot['textExcerpt']}\n"
                    )

                    # Rotate active chain so the last working provider stays first
                    t_llm = time.time()
                    raw_reply, tok, active_entry, step_relays = call_llm_with_retry_and_fallback(
                        provider_chain=self.provider_chain,
                        messages=[
                            {"role": "system", "content": SYSTEM_PROMPT},
                            {"role": "user", "content": user_prompt},
                        ],
                        retry_delays=self.retry_delays,
                        emit_fn=emit_event,
                        step_num=step_num,
                    )
                    llm_ms = int((time.time() - t_llm) * 1000)
                    self.relay_events.extend(step_relays)
                    if active_entry["provider"] != self.provider:
                        self.provider = active_entry["provider"]
                        self.model = active_entry.get("model", "")
                        self.api_key = active_entry.get("api_key", "")
                        self.base_url = active_entry.get("base_url", "")
                        self.provider_chain = [active_entry] + [
                            e for e in self.provider_chain if e["provider"] != active_entry["provider"]
                        ]
                    total_tokens += tok

                    action_obj = parse_llm_action_json(raw_reply)
                    act = str(action_obj.get("action") or "").lower().strip()
                    t_act = time.time()

                    if act == "goto":
                        dest = str(action_obj.get("url") or "").strip()
                        if not dest.startswith(("http://", "https://")):
                            history.append(f"Step {step_num}: rejected invalid goto URL '{dest}'")
                            continue
                        page.goto(dest, wait_until="domcontentloaded")
                        browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                        history.append(f"Step {step_num}: goto {dest}")
                        emit_event("agent_step", {"step": step_num, "action": "goto", "url": page.url, "tokens": tok, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})
                        self.recorded_steps.append({"action_type": "navigate", "url": dest})

                    elif act == "click":
                        ref = int(action_obj.get("ref", -1))
                        chk = self._precheck_ref_unblocked(page, ref)
                        if not chk.get("ok"):
                            browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                            history.append(f"Step {step_num}: click [{ref}] blocked ({chk.get('reason')})")
                            emit_event("agent_step", {"step": step_num, "action": "click_blocked", "ref": ref, "reason": chk.get("reason"), "url": page.url, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})
                            continue
                        label = str(chk.get("label") or "")
                        if MUTATING_LABEL_RE.search(label) and self.approval_fn is not None:
                            if not self.approval_fn(f"Click '{label}' on {page.url}", label):
                                history.append(f"Step {step_num}: operator rejected click '{label}'")
                                emit_event("agent_step", {"step": step_num, "action": "click_rejected", "label": label})
                                continue
                        page.locator(f'[data-mac-ref="{ref}"]').first.click()
                        page.wait_for_timeout(500)
                        browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                        history.append(f"Step {step_num}: clicked [{ref}] '{label}' -> {page.url}")
                        emit_event("agent_step", {"step": step_num, "action": "click", "ref": ref, "label": label, "url": page.url, "tokens": tok, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})
                        self.recorded_steps.append({"action_type": "click", "css": chk.get("css", ""), "label": label, "url": page.url})

                    elif act == "type":
                        ref = int(action_obj.get("ref", -1))
                        text_val = str(action_obj.get("text") or "")
                        submit = bool(action_obj.get("submit", False))
                        chk = self._precheck_ref_unblocked(page, ref)
                        if not chk.get("ok"):
                            history.append(f"Step {step_num}: type [{ref}] blocked ({chk.get('reason')})")
                            continue
                        loc = page.locator(f'[data-mac-ref="{ref}"]').first
                        loc.fill(text_val)
                        if submit:
                            loc.press("Enter")
                            page.wait_for_timeout(600)
                        browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                        history.append(f"Step {step_num}: typed into [{ref}] (submit={submit})")
                        emit_event("agent_step", {"step": step_num, "action": "type", "ref": ref, "submit": submit, "url": page.url, "tokens": tok, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})

                    elif act == "scroll":
                        direction = str(action_obj.get("direction") or "down").lower()
                        delta = -600 if direction == "up" else 600
                        page.mouse.wheel(0, delta)
                        page.wait_for_timeout(300)
                        browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                        history.append(f"Step {step_num}: scrolled {direction}")
                        emit_event("agent_step", {"step": step_num, "action": "scroll", "direction": direction, "url": page.url, "tokens": tok, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})

                    elif act == "extract_and_save":
                        safe_name = sanitize_workspace_filename(str(action_obj.get("filename") or "result.md"))
                        content = str(action_obj.get("content") or "")
                        out_path = (self.workspace_dir / safe_name).resolve()
                        if not str(out_path).startswith(str(self.workspace_dir)):
                            raise RuntimeError(f"Blocked path traversal attempt: {safe_name}")
                        out_path.write_text(content, encoding="utf-8")
                        stat = out_path.stat()
                        digest = sha256_file(out_path)
                        browser_ms = snap_ms + int((time.time() - t_act) * 1000)
                        proof = {
                            "path": str(out_path),
                            "filename": safe_name,
                            "size_bytes": stat.st_size,
                            "sha256": digest,
                            "verified": stat.st_size > 0,
                        }
                        self.saved_files.append(proof)
                        history.append(f"Step {step_num}: saved {safe_name} ({stat.st_size} bytes, sha256={digest[:12]})")
                        emit_event("agent_file_saved", {"step": step_num, **proof, "preview": content[:400], "tokens": tok, "llmMs": llm_ms, "browserMs": browser_ms, "latencyMs": llm_ms + browser_ms})

                    elif act == "ask_human":
                        reason = str(action_obj.get("reason") or "Manual login or verification needed in Chrome window.")
                        emit_event("agent_ask_human", {"step": step_num, "reason": reason, "url": page.url})
                        if self.human_resume_fn:
                            self.human_resume_fn(reason)
                        history.append(f"Step {step_num}: human resumed after '{reason}'")

                    elif act == "done":
                        summary = str(action_obj.get("summary") or "Completed.")
                        elapsed_ms = int((time.time() - started_at) * 1000)
                        result = {
                            "ok": True,
                            "status": "VERIFIED" if self.saved_files else "COMPLETED",
                            "summary": summary,
                            "steps": step_num,
                            "total_tokens": total_tokens,
                            "elapsed_ms": elapsed_ms,
                            "saved_files": self.saved_files,
                            "recorded_steps": self.recorded_steps,
                            "final_url": page.url,
                        }
                        emit_event("agent_done", result)
                        return result

                    else:
                        history.append(f"Step {step_num}: unknown action '{act}'")

                return {
                    "ok": False,
                    "status": "MAX_STEPS_REACHED",
                    "steps": self.max_steps,
                    "total_tokens": total_tokens,
                    "saved_files": self.saved_files,
                    "final_url": page.url,
                }
            finally:
                try:
                    context.close()
                finally:
                    browser.close()


def _main_cli() -> None:
    parser = argparse.ArgumentParser(description="MAC Live Browser + Workspace Agent")
    parser.add_argument("--goal", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--start-url", default="")
    parser.add_argument("--provider", default="groq")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--max-steps", type=int, default=15)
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
    agent = LiveBrowserAgent(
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
        res = agent.run(goal=args.goal, start_url=args.start_url or None)
        if not res.get("ok"):
            sys.exit(1)
    except Exception as exc:
        clean_err = exc.clean_message if isinstance(exc, ProviderCallError) else format_provider_error(args.provider, None, str(exc))
        emit_event("agent_error", {"error": clean_err})
        sys.exit(1)


if __name__ == "__main__":
    _main_cli()
