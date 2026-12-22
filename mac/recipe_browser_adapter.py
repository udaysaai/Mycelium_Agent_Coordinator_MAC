"""
mac/recipe_browser_adapter.py - Isolated Playwright Browser Adapter for RecipeEngine

Features:
- Uses an isolated headless browser context (never attaches to any user browser profile).
- Tries installed Google Chrome (channel="chrome") first, falling back to Chromium.
- Real obscured-element hit-test via document.elementFromPoint(cx, cy) during pre-check.
- Compact DOM/AX element snapshot extractor for single-step drift repair.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from playwright.sync_api import sync_playwright, Browser, BrowserContext, Page

from recipe_engine import RecipeStep


class PlaywrightRecipeAdapter:
    """Context-managed Playwright adapter compatible with RecipeEngine."""

    def __init__(self, start_url: str, headless: bool = True, timeout_ms: int = 5000):
        self.start_url = start_url
        self.headless = headless
        self.timeout_ms = timeout_ms
        self._pw = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    def __enter__(self) -> "PlaywrightRecipeAdapter":
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(channel="chrome", headless=self.headless)
        except Exception:
            self._browser = self._pw.chromium.launch(headless=self.headless)
        self._context = self._browser.new_context()
        self._page = self._context.new_page()
        self._page.set_default_timeout(self.timeout_ms)
        self._page.goto(self.start_url, wait_until="domcontentloaded")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if self._context:
                self._context.close()
        finally:
            try:
                if self._browser:
                    self._browser.close()
            finally:
                if self._pw:
                    self._pw.stop()

    def navigate(self, url: str) -> None:
        assert self._page is not None
        self._page.goto(url, wait_until="domcontentloaded")

    def dismiss_popup(self, selector: str = "#btn-dismiss-popup") -> bool:
        assert self._page is not None
        loc = self._page.locator(selector)
        if loc.count() > 0 and loc.first.is_visible():
            loc.first.click()
            return True
        return False

    def _hit_test_obscured(self, selector: str) -> bool:
        """Return True if the element center is covered by another element (e.g., modal overlay)."""
        assert self._page is not None
        return bool(
            self._page.evaluate(
                """(sel) => {
                    const el = document.querySelector(sel);
                    if (!el) return true;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) return true;
                    const cx = rect.left + rect.width / 2;
                    const cy = rect.top + rect.height / 2;
                    const topEl = document.elementFromPoint(cx, cy);
                    if (!topEl) return true;
                    return !(topEl === el || el.contains(topEl));
                }""",
                selector,
            )
        )

    def precheck(self, step: RecipeStep) -> Dict[str, Any]:
        assert self._page is not None
        cur_url = self._page.url

        if step.pre_check.url_prefix and not cur_url.startswith(step.pre_check.url_prefix):
            return {"ok": False, "reason": "URL_PREFIX_DRIFT", "url": cur_url}

        css = (step.semantic_anchor.css or "").strip()
        if not css:
            return {"ok": True, "url": cur_url}

        loc = self._page.locator(css)
        if loc.count() == 0:
            return {"ok": False, "reason": "ANCHOR_DRIFT", "url": cur_url}

        if step.pre_check.target_visible and not loc.first.is_visible():
            return {"ok": False, "reason": "TARGET_NOT_VISIBLE", "url": cur_url}

        if step.pre_check.not_obscured and self._hit_test_obscured(css):
            return {"ok": False, "reason": "TARGET_OBSCURED_BY_MODAL", "url": cur_url}

        return {"ok": True, "url": cur_url}

    def execute(self, step: RecipeStep) -> Dict[str, Any]:
        assert self._page is not None
        css = (step.semantic_anchor.css or "").strip()
        if step.action_type == "click" and css:
            self._page.locator(css).first.click()
            # Brief settle for fetch/DOM update (e.g. POST /api/export)
            self._page.wait_for_timeout(350)
        elif step.action_type == "navigate" and step.pre_check.url_prefix:
            self._page.goto(step.pre_check.url_prefix, wait_until="domcontentloaded")

        dom_text = self._page.inner_text("body")
        absent: List[str] = []
        if step.post_condition.kind == "element_absent" and step.post_condition.expected:
            if self._page.locator(step.post_condition.expected).count() == 0:
                absent.append(step.post_condition.expected)

        return {
            "ok": True,
            "url": self._page.url,
            "dom_text": dom_text,
            "absent_selectors": absent,
            "exit_code": 0,
            "ts": time.time(),
        }

    def snapshot(self) -> Dict[str, Any]:
        """Return a compact DOM/AX snapshot of visible interactive elements for repair."""
        assert self._page is not None
        elements = self._page.evaluate(
            """() => {
                const nodes = Array.from(document.querySelectorAll('button, a, input, [role="button"], [role="dialog"]'));
                return nodes.slice(0, 25).map(el => ({
                    role: el.getAttribute('role') || el.tagName.toLowerCase(),
                    name: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 60),
                    css: el.id ? '#' + el.id : el.tagName.toLowerCase()
                }));
            }"""
        )
        return {"url": self._page.url, "elements": elements}
