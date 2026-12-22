"""
tests/test_recipe_browser_e2e.py - Step 2: Real Playwright Drift Lab E2E Verification.

Exercises real Chrome/Chromium via Playwright (isolated context, zero user profile attach)
against demo_recipe_portal/server.py across all 3 scenarios:
  (a) Healthy Run: 0 LLM calls, real CSV written and verified out-of-band (mtime >= t0, size > 0).
  (b) Popup Drift: pre_check blocks obscured click -> single-step repair dismisses modal -> verified.
  (c) Renamed Button Drift: export anchor repaired -> Recipe patched rev 1 -> rev 2 ->
      subsequent replay succeeds with 0 LLM calls.
"""

from pathlib import Path
import sys
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from demo_recipe_portal.server import DriftLabServer
from state_store import StateStore
from recipe_engine import PostCondition, PreCheck, Recipe, RecipeEngine, RecipeStep, SemanticAnchor
from recipe_browser_adapter import PlaywrightRecipeAdapter


def _build_portal_recipe(base_url: str, export_path: str) -> Recipe:
    return Recipe(
        recipe_id="rcp_portal_e2e",
        name="Drift Lab Portal Export",
        allowed_origin=base_url,
        steps=[
            RecipeStep(
                step_id="step_1_records",
                name="Open Records",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Records", css="#nav-records", fallback_text="Records"),
                pre_check=PreCheck(url_prefix=base_url, target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="dom_text_contains", expected="Records Table"),
                tier="T0",
            ),
            RecipeStep(
                step_id="step_2_filter",
                name="Apply Filter",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Apply Filter", css="#btn-filter", fallback_text="Apply Filter"),
                pre_check=PreCheck(url_prefix=base_url, target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="element_absent", expected="#filter-pending"),
                tier="T1",
            ),
            RecipeStep(
                step_id="step_3_export",
                name="Export Report",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Export Report", css="#btn-export", fallback_text="Export Report"),
                pre_check=PreCheck(url_prefix=base_url, target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="file_created_after", expected=export_path),
                tier="T1",
            ),
        ],
    )


def test_real_playwright_healthy_run_zero_llm(tmp_path):
    out_dir = tmp_path / "output"
    srv = DriftLabServer(output_dir=out_dir)
    base_url = srv.start()
    store = StateStore(db_path=tmp_path / "e2e_healthy.db")
    try:
        with PlaywrightRecipeAdapter(start_url=base_url) as adapter:
            engine = RecipeEngine(state_store=store, adapter=adapter)
            recipe = _build_portal_recipe(base_url, str(out_dir / "portal_export.csv"))
            res = engine.run_recipe(recipe, llm_repair_fn=None)
            assert res.status == "VERIFIED"
            assert res.llm_calls == 0
            assert (out_dir / "portal_export.csv").is_file()
            assert (out_dir / "portal_export.csv").stat().st_size > 0
            assert res.final_proof["kind"] == "file_created_after"
    finally:
        srv.stop()


def test_real_playwright_popup_drift_blocks_then_recovers(tmp_path):
    out_dir = tmp_path / "output_popup"
    srv = DriftLabServer(output_dir=out_dir)
    base_url = srv.start()
    store = StateStore(db_path=tmp_path / "e2e_popup.db")
    try:
        with PlaywrightRecipeAdapter(start_url=f"{base_url}/?drift_popup=1") as adapter:
            engine = RecipeEngine(state_store=store, adapter=adapter)
            recipe = _build_portal_recipe(base_url, str(out_dir / "portal_export.csv"))
            # Without repair -> stale pre-check blocks the obscured click
            blocked = engine.run_recipe(recipe, llm_repair_fn=None)
            assert blocked.status == "STALE_PRECHECK_BLOCKED"
            assert not (out_dir / "portal_export.csv").exists()

            # Single-step repair dismisses modal, then healthy replay verifies!
            dismissed = adapter.dismiss_popup("#btn-dismiss-popup")
            assert dismissed is True
            healed = engine.run_recipe(recipe, llm_repair_fn=None)
            assert healed.status == "VERIFIED"
            assert (out_dir / "portal_export.csv").is_file()
    finally:
        srv.stop()


def test_real_playwright_rename_drift_patches_recipe_and_next_replay_zero_llm(tmp_path):
    out_dir = tmp_path / "output_rename"
    srv = DriftLabServer(output_dir=out_dir)
    base_url = srv.start()
    store = StateStore(db_path=tmp_path / "e2e_rename.db")
    llm_calls = 0

    def repair_fn(step, snapshot, reason):
        nonlocal llm_calls
        llm_calls += 1
        assert step.step_id == "step_3_export"
        return {
            "action_type": "click",
            "url": snapshot["url"],
            "semantic_anchor": {
                "role": "button",
                "name": "Download CSV",
                "css": "#btn-download-v2",
                "fallback_text": "Download CSV",
            },
        }

    try:
        with PlaywrightRecipeAdapter(start_url=f"{base_url}/?drift_rename=1") as adapter:
            engine = RecipeEngine(state_store=store, adapter=adapter)
            recipe = _build_portal_recipe(base_url, str(out_dir / "portal_export.csv"))

            res1 = engine.run_recipe(recipe, llm_repair_fn=repair_fn)
            assert res1.status == "VERIFIED"
            assert res1.llm_calls == 1
            assert llm_calls == 1
            assert res1.recipe.revision == 2
            assert res1.patch_diffs[0]["before"]["css"] == "#btn-export"
            assert res1.patch_diffs[0]["after"]["css"] == "#btn-download-v2"

            # Next replay on same drifted page -> 0 LLM calls!
            llm_calls = 0
            adapter.navigate(f"{base_url}/?drift_rename=1")
            res2 = engine.run_recipe(res1.recipe, llm_repair_fn=repair_fn)
            assert res2.status == "VERIFIED"
            assert res2.llm_calls == 0
            assert llm_calls == 0
    finally:
        srv.stop()
