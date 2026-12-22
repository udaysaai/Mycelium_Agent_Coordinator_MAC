"""
tests/test_recipe_engine.py - Step 1: Self-Healing Verified Recipe Engine.

Validates:
1. Recipe schema enforces semantic anchors and rejects raw (x, y) coordinate-only steps.
2. Pre-check (Chronotope stale-click guard) aborts obscured/drifted clicks with STALE_PRECHECK_BLOCKED.
3. Out-of-band post-condition verification checks file_created_after (mtime >= t0, size > 0),
   dom_text_contains, element_absent, and exit_code == 0.
4. Healthy replay invokes LLM callback 0 times and records per-step checkpoints in StateStore (SQLite WAL).
5. Checkpoint resume skips completed Steps 1-3, calls LLM repair ONLY once for drifted Step 4,
   rejects origin-changing or destructive repair verbs (delete, drop, wipe, send_external),
   patches ONLY Step 4 (revision++, patch_diff recorded), and Step 5 runs with 0 LLM calls.
6. Subsequent replay after heal runs all steps with llm_calls == 0 using patched Step 4.
"""

import time
from pathlib import Path
import pytest
from pydantic import ValidationError

from state_store import StateStore
from recipe_engine import (
    PostCondition,
    PreCheck,
    Recipe,
    RecipeEngine,
    RecipeSafetyError,
    RecipeStep,
    SemanticAnchor,
    StepExecutionResult,
)


def _sample_recipe(export_path: str) -> Recipe:
    return Recipe(
        recipe_id="rcp_demo_export",
        name="Portal CSV Export",
        allowed_origin="http://127.0.0.1:8765",
        steps=[
            RecipeStep(
                step_id="step_1",
                name="Open Dashboard",
                action_type="navigate",
                semantic_anchor=SemanticAnchor(role="document", name="Dashboard", css="body", fallback_text="Dashboard"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765", target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="dom_text_contains", expected="Dashboard"),
                tier="T0",
            ),
            RecipeStep(
                step_id="step_2",
                name="Open Records",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="link", name="Records", css="#nav-records", fallback_text="Records"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765", target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="dom_text_contains", expected="Records Table"),
                tier="T0",
            ),
            RecipeStep(
                step_id="step_3",
                name="Apply Filter",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Apply Filter", css="#btn-filter", fallback_text="Apply Filter"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765", target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="element_absent", expected="#filter-pending"),
                tier="T1",
            ),
            RecipeStep(
                step_id="step_4",
                name="Export Report",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Export Report", css="#btn-export", fallback_text="Export Report"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765", target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="file_created_after", expected=export_path),
                tier="T1",
            ),
            RecipeStep(
                step_id="step_5",
                name="Confirm Export",
                action_type="verify",
                semantic_anchor=SemanticAnchor(role="status", name="Confirmation", css="#confirm-status", fallback_text="Export Complete"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765", target_visible=True, not_obscured=True),
                post_condition=PostCondition(kind="exit_code", expected="0"),
                tier="T0",
            ),
        ],
    )


def test_recipe_rejects_raw_coordinate_only_steps():
    with pytest.raises((ValidationError, ValueError)):
        RecipeStep(
            step_id="bad_step",
            name="Blind click",
            action_type="click",
            semantic_anchor=SemanticAnchor(role="", name="", css="", fallback_text=""),
            coordinates={"x": 420, "y": 310},
            pre_check=PreCheck(url_prefix="http://127.0.0.1:8765"),
            post_condition=PostCondition(kind="exit_code", expected="0"),
            tier="T1",
        )


def test_stale_precheck_blocks_obscured_click_without_dispatch(tmp_path):
    store = StateStore(db_path=tmp_path / "recipe.db")
    recipe = _sample_recipe(str(tmp_path / "out.csv"))
    dispatched = []

    class FakeAdapter:
        def precheck(self, step):
            if step.step_id == "step_2":
                return {"ok": False, "reason": "TARGET_OBSCURED_BY_MODAL", "url": "http://127.0.0.1:8765/dashboard"}
            return {"ok": True, "url": "http://127.0.0.1:8765/dashboard"}

        def execute(self, step):
            dispatched.append(step.step_id)
            return {"ok": True, "dom_text": "Dashboard Records Table", "absent_selectors": ["#filter-pending"], "exit_code": 0}

        def snapshot(self):
            return {"url": "http://127.0.0.1:8765/dashboard", "elements": [{"role": "button", "name": "Accept", "css": "#modal-close"}]}

    engine = RecipeEngine(state_store=store, adapter=FakeAdapter())
    result = engine.run_recipe(recipe, llm_repair_fn=None)

    assert result.status == "STALE_PRECHECK_BLOCKED"
    assert "step_2" not in dispatched
    assert result.llm_calls == 0


def test_out_of_band_postcondition_file_created_after(tmp_path):
    store = StateStore(db_path=tmp_path / "recipe.db")
    out_file = tmp_path / "report.csv"
    recipe = Recipe(
        recipe_id="rcp_file_chk",
        name="Single File Check",
        allowed_origin="http://127.0.0.1:8765",
        steps=[
            RecipeStep(
                step_id="step_export",
                name="Export",
                action_type="click",
                semantic_anchor=SemanticAnchor(role="button", name="Export", css="#btn-export", fallback_text="Export"),
                pre_check=PreCheck(url_prefix="http://127.0.0.1:8765"),
                post_condition=PostCondition(kind="file_created_after", expected=str(out_file)),
                tier="T1",
            )
        ],
    )

    class NoFileAdapter:
        def precheck(self, step):
            return {"ok": True, "url": "http://127.0.0.1:8765/records"}

        def execute(self, step):
            # Returns ok=True but writes NO file -> post-condition must fail!
            return {"ok": True}

        def snapshot(self):
            return {"url": "http://127.0.0.1:8765/records", "elements": []}

    engine = RecipeEngine(state_store=store, adapter=NoFileAdapter())
    res_fail = engine.run_recipe(recipe)
    assert res_fail.status == "POSTCONDITION_FAILED"

    # Now create a fresh non-empty file during execution -> must pass!
    class GoodFileAdapter(NoFileAdapter):
        def execute(self, step):
            time.sleep(0.02)
            out_file.write_text("id,amount\n1,100\n", encoding="utf-8")
            return {"ok": True}

    engine_ok = RecipeEngine(state_store=store, adapter=GoodFileAdapter())
    res_ok = engine_ok.run_recipe(recipe)
    assert res_ok.status == "VERIFIED"
    assert res_ok.llm_calls == 0


def test_healthy_replay_zero_llm_calls_and_sqlite_checkpoints(tmp_path):
    store = StateStore(db_path=tmp_path / "recipe.db")
    out_file = tmp_path / "export.csv"
    recipe = _sample_recipe(str(out_file))
    llm_calls = 0

    def repair_cb(step, snapshot, reason):
        nonlocal llm_calls
        llm_calls += 1
        return None

    class HealthyAdapter:
        def precheck(self, step):
            return {"ok": True, "url": "http://127.0.0.1:8765/records"}

        def execute(self, step):
            if step.step_id == "step_4":
                out_file.write_text("id,val\n1,42\n", encoding="utf-8")
            return {
                "ok": True,
                "dom_text": "Dashboard Records Table Export Complete",
                "absent_selectors": ["#filter-pending"],
                "exit_code": 0,
            }

        def snapshot(self):
            return {"url": "http://127.0.0.1:8765/records", "elements": []}

    engine = RecipeEngine(state_store=store, adapter=HealthyAdapter())
    res = engine.run_recipe(recipe, llm_repair_fn=repair_cb)

    assert res.status == "VERIFIED"
    assert res.llm_calls == 0
    assert llm_calls == 0
    assert len(store.get_receipts(contract_id=recipe.recipe_id)) == 5


def test_drift_repair_resumes_checkpoint_patches_single_step_and_next_replay_zero_llm(tmp_path):
    store = StateStore(db_path=tmp_path / "recipe.db")
    out_file = tmp_path / "export.csv"
    recipe = _sample_recipe(str(out_file))
    executed = []
    llm_calls = 0

    class DriftedAdapter:
        def precheck(self, step):
            if step.step_id == "step_4" and step.semantic_anchor.css == "#btn-export":
                return {"ok": False, "reason": "ANCHOR_DRIFT", "url": "http://127.0.0.1:8765/records"}
            return {"ok": True, "url": "http://127.0.0.1:8765/records"}

        def execute(self, step):
            executed.append(step.step_id)
            if step.step_id == "step_4":
                out_file.write_text("id,val\n1,99\n", encoding="utf-8")
            return {
                "ok": True,
                "dom_text": "Dashboard Records Table Export Complete",
                "absent_selectors": ["#filter-pending"],
                "exit_code": 0,
            }

        def snapshot(self):
            return {
                "url": "http://127.0.0.1:8765/records",
                "elements": [{"role": "button", "name": "Download CSV", "css": "#btn-download-v2"}],
            }

    def repair_cb(step, snapshot, reason):
        nonlocal llm_calls
        llm_calls += 1
        assert step.step_id == "step_4"
        assert reason == "ANCHOR_DRIFT"
        return {
            "action_type": "click",
            "url": "http://127.0.0.1:8765/records",
            "semantic_anchor": {
                "role": "button",
                "name": "Download CSV",
                "css": "#btn-download-v2",
                "fallback_text": "Download CSV",
            },
        }

    engine = RecipeEngine(state_store=store, adapter=DriftedAdapter())
    first_res = engine.run_recipe(recipe, llm_repair_fn=repair_cb)

    assert first_res.status == "VERIFIED"
    assert first_res.llm_calls == 1
    assert llm_calls == 1
    assert first_res.recipe.revision == 2
    assert len(first_res.patch_diffs) == 1
    assert first_res.patch_diffs[0]["step_id"] == "step_4"
    assert first_res.patch_diffs[0]["before"]["css"] == "#btn-export"
    assert first_res.patch_diffs[0]["after"]["css"] == "#btn-download-v2"
    # Only Step 4 changed; Step 1-3 were executed once and NOT re-executed during repair
    assert executed.count("step_1") == 1
    assert executed.count("step_2") == 1
    assert executed.count("step_3") == 1
    assert executed.count("step_4") == 1
    assert executed.count("step_5") == 1

    # Second replay with healed recipe -> 0 LLM calls!
    llm_calls = 0
    second_res = engine.run_recipe(first_res.recipe, llm_repair_fn=repair_cb)
    assert second_res.status == "VERIFIED"
    assert second_res.llm_calls == 0
    assert llm_calls == 0


@pytest.mark.parametrize(
    "bad_proposal",
    [
        {"action_type": "click", "url": "https://evil.example.com/steal", "semantic_anchor": {"role": "button", "name": "OK", "css": "#ok", "fallback_text": "OK"}},
        {"action_type": "delete_records", "url": "http://127.0.0.1:8765/records", "semantic_anchor": {"role": "button", "name": "Delete All", "css": "#del", "fallback_text": "Delete All"}},
        {"action_type": "click", "url": "http://127.0.0.1:8765/records", "semantic_anchor": {"role": "button", "name": "send_external payload", "css": "#send", "fallback_text": "send_external"}},
    ],
)
def test_repair_safety_guard_rejects_domain_change_and_destructive_verbs(tmp_path, bad_proposal):
    store = StateStore(db_path=tmp_path / "recipe.db")
    recipe = _sample_recipe(str(tmp_path / "out.csv"))

    class DriftAdapter:
        def precheck(self, step):
            if step.step_id == "step_4":
                return {"ok": False, "reason": "ANCHOR_DRIFT", "url": "http://127.0.0.1:8765/records"}
            return {"ok": True, "url": "http://127.0.0.1:8765/records"}

        def execute(self, step):
            return {"ok": True, "dom_text": "Dashboard Records Table Export Complete", "absent_selectors": ["#filter-pending"], "exit_code": 0}

        def snapshot(self):
            return {"url": "http://127.0.0.1:8765/records", "elements": []}

    engine = RecipeEngine(state_store=store, adapter=DriftAdapter())
    res = engine.run_recipe(recipe, llm_repair_fn=lambda _s, _snap, _r: bad_proposal)
    assert res.status == "REPAIR_REJECTED"
    assert res.recipe.revision == 1
