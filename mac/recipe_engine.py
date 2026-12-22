"""
mac/recipe_engine.py - Self-Healing Verified Recipe Engine (Option A)

Features:
1. Semantic anchor schema rejecting raw (x, y) coordinate-only steps.
2. Pre-check (Chronotope stale-click guard) blocking obscured/drifted clicks before dispatch.
3. Out-of-band post-condition verification (file_created_after, dom_text_contains,
   element_absent, exit_code == 0).
4. Zero-token deterministic replay (llm_calls == 0 on healthy recipes) with SQLite WAL
   per-step checkpoint receipts via StateStore.
5. Checkpoint resume + single-step drift repair (MemoryRepair) with safety guard rejecting
   origin/domain changes or destructive action verbs (delete, drop, wipe, send_external).
"""

from __future__ import annotations

import hashlib
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field, model_validator

from protocol import TaskContract, TaskContractStatus, TierLevel, VerificationReceipt
from state_store import StateStore

DESTRUCTIVE_VERBS_RE = re.compile(r"\b(delete|drop|wipe|send_external|destroy|truncate|exfiltrate)\b", re.IGNORECASE)


class RecipeSafetyError(Exception):
    """Raised when a repair proposal violates origin or action safety boundaries."""


class SemanticAnchor(BaseModel):
    role: str = ""
    name: str = ""
    css: str = ""
    fallback_text: str = ""

    def has_semantic_selector(self) -> bool:
        return bool((self.role or "").strip() or (self.name or "").strip() or (self.css or "").strip() or (self.fallback_text or "").strip())


class PreCheck(BaseModel):
    url_prefix: str = ""
    target_visible: bool = True
    not_obscured: bool = True


class PostCondition(BaseModel):
    kind: str  # file_created_after | dom_text_contains | element_absent | exit_code
    expected: str = ""


class RecipeStep(BaseModel):
    step_id: str
    name: str
    action_type: str
    semantic_anchor: SemanticAnchor
    coordinates: Optional[Dict[str, Any]] = None
    pre_check: PreCheck = Field(default_factory=PreCheck)
    post_condition: PostCondition
    tier: str = "T1"

    @model_validator(mode="after")
    def reject_coordinate_only(self) -> "RecipeStep":
        if not self.semantic_anchor.has_semantic_selector():
            raise ValueError(
                f"Step '{self.step_id}' rejected: raw (x, y) coordinate-only steps are disallowed; provide semantic_anchor."
            )
        return self


class Recipe(BaseModel):
    recipe_id: str
    name: str
    allowed_origin: str
    revision: int = 1
    steps: List[RecipeStep] = Field(default_factory=list)


class StepExecutionResult(BaseModel):
    step_id: str
    name: str
    status: str  # VERIFIED | STALE_PRECHECK_BLOCKED | POSTCONDITION_FAILED | REPAIRED | REPAIR_REJECTED
    reason: str = ""
    repaired: bool = False
    proof: Dict[str, Any] = Field(default_factory=dict)


class RecipeRunResult(BaseModel):
    status: str  # VERIFIED | STALE_PRECHECK_BLOCKED | POSTCONDITION_FAILED | REPAIR_REJECTED
    recipe: Recipe
    llm_calls: int = 0
    steps_executed: List[StepExecutionResult] = Field(default_factory=list)
    patch_diffs: List[Dict[str, Any]] = Field(default_factory=list)
    final_proof: Dict[str, Any] = Field(default_factory=dict)


def _extract_origin(url: str) -> str:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class RecipeEngine:
    """Deterministic self-healing recipe replay engine backed by SQLite WAL StateStore."""

    def __init__(self, state_store: StateStore, adapter: Any):
        self.state_store = state_store
        self.adapter = adapter

    def _ensure_contract(self, recipe: Recipe) -> None:
        if self.state_store.get_contract(recipe.recipe_id) is None:
            self.state_store.save_contract(
                TaskContract(
                    contractId=recipe.recipe_id,
                    goal=f"Recipe: {recipe.name}",
                    constraints={"allowedOrigin": recipe.allowed_origin, "revision": recipe.revision},
                    tierCeiling=TierLevel.T2,
                    status=TaskContractStatus.ACTIVE,
                )
            )

    def _verify_postcondition(self, post: PostCondition, exec_out: Dict[str, Any], t0: float) -> tuple[bool, Dict[str, Any]]:
        kind = (post.kind or "").strip().lower()
        if kind == "file_created_after":
            target = Path(post.expected)
            if not target.is_file():
                return False, {"kind": kind, "path": str(target), "error": "file_missing"}
            stat = target.stat()
            if stat.st_size <= 0:
                return False, {"kind": kind, "path": str(target), "error": "file_empty", "size": stat.st_size}
            if stat.st_mtime < (t0 - 1.0):
                return False, {"kind": kind, "path": str(target), "error": "file_stale", "mtime": stat.st_mtime, "t0": t0}
            return True, {
                "kind": kind,
                "path": str(target),
                "size_bytes": stat.st_size,
                "mtime": stat.st_mtime,
                "sha256": _sha256_file(target),
            }

        if kind == "dom_text_contains":
            dom_text = str(exec_out.get("dom_text") or "")
            ok = post.expected.lower() in dom_text.lower()
            return ok, {"kind": kind, "expected": post.expected, "matched": ok}

        if kind == "element_absent":
            absent_list = exec_out.get("absent_selectors") or []
            ok = post.expected in absent_list
            return ok, {"kind": kind, "expected": post.expected, "absent": ok}

        if kind == "exit_code":
            code = str(exec_out.get("exit_code", ""))
            ok = code == str(post.expected)
            return ok, {"kind": kind, "expected": str(post.expected), "actual": code}

        return False, {"kind": kind, "error": "unsupported_postcondition"}

    def _validate_repair_proposal(self, recipe: Recipe, proposal: Dict[str, Any]) -> None:
        if not isinstance(proposal, dict):
            raise RecipeSafetyError("Repair proposal must be a dictionary.")

        # 1. Origin / domain lock
        allowed_origin = _extract_origin(recipe.allowed_origin)
        proposed_url = str(proposal.get("url") or "")
        if proposed_url:
            proposed_origin = _extract_origin(proposed_url)
            if allowed_origin and proposed_origin != allowed_origin:
                raise RecipeSafetyError(
                    f"Repair proposal origin '{proposed_origin}' violates allowed origin '{allowed_origin}'."
                )

        # 2. Destructive verb rejection across action_type & anchor fields
        anchor = proposal.get("semantic_anchor") or {}
        combined = " ".join([
            str(proposal.get("action_type") or ""),
            str(anchor.get("name") or ""),
            str(anchor.get("fallback_text") or ""),
            str(anchor.get("css") or ""),
        ])
        if DESTRUCTIVE_VERBS_RE.search(combined):
            raise RecipeSafetyError(f"Repair proposal rejected due to destructive verb in '{combined}'.")

        # 3. Require semantic anchor (never coordinate-only)
        parsed_anchor = SemanticAnchor(**anchor)
        if not parsed_anchor.has_semantic_selector():
            raise RecipeSafetyError("Repair proposal must supply a non-empty semantic_anchor.")

    def _persist_checkpoint(self, recipe: Recipe, step: RecipeStep, proof: Dict[str, Any]) -> None:
        self.state_store.save_receipt(
            VerificationReceipt(
                requestId=f"{recipe.recipe_id}:{recipe.revision}:{step.step_id}:{int(time.time() * 1000)}",
                contractId=recipe.recipe_id,
                toolName=step.name,
                verified=True,
                predicateType=step.post_condition.kind,
                stateDiff={"step_id": step.step_id, "revision": recipe.revision, **proof},
            )
        )

    def run_recipe(
        self,
        recipe: Recipe,
        llm_repair_fn: Optional[Callable[[RecipeStep, Dict[str, Any], str], Optional[Dict[str, Any]]]] = None,
    ) -> RecipeRunResult:
        """
        Execute a verified recipe deterministically with 0 LLM calls when healthy.
        On drift, invokes llm_repair_fn at most once for the drifted step, validates safety,
        patches only that step (incrementing revision), and continues.
        """
        self._ensure_contract(recipe)
        working_recipe = recipe.model_copy(deep=True)
        llm_calls = 0
        results: List[StepExecutionResult] = []
        patch_diffs: List[Dict[str, Any]] = []
        final_proof: Dict[str, Any] = {}

        for idx, step in enumerate(working_recipe.steps):
            # Optional pre-step dismissal handled via repair if obscured
            pre = self.adapter.precheck(step)
            pre_ok = bool(pre.get("ok"))
            pre_reason = str(pre.get("reason") or "PRECHECK_FAILED")

            repaired_this_step = False

            if not pre_ok:
                if llm_repair_fn is None:
                    results.append(StepExecutionResult(step_id=step.step_id, name=step.name, status="STALE_PRECHECK_BLOCKED", reason=pre_reason))
                    return RecipeRunResult(
                        status="STALE_PRECHECK_BLOCKED",
                        recipe=working_recipe,
                        llm_calls=llm_calls,
                        steps_executed=results,
                        patch_diffs=patch_diffs,
                        final_proof=final_proof,
                    )

                snapshot = self.adapter.snapshot()
                llm_calls += 1
                proposal = llm_repair_fn(step, snapshot, pre_reason)
                if not proposal:
                    results.append(StepExecutionResult(step_id=step.step_id, name=step.name, status="STALE_PRECHECK_BLOCKED", reason=pre_reason))
                    return RecipeRunResult(
                        status="STALE_PRECHECK_BLOCKED",
                        recipe=working_recipe,
                        llm_calls=llm_calls,
                        steps_executed=results,
                        patch_diffs=patch_diffs,
                        final_proof=final_proof,
                    )

                try:
                    self._validate_repair_proposal(working_recipe, proposal)
                except RecipeSafetyError as exc:
                    results.append(StepExecutionResult(step_id=step.step_id, name=step.name, status="REPAIR_REJECTED", reason=str(exc)))
                    return RecipeRunResult(
                        status="REPAIR_REJECTED",
                        recipe=working_recipe,
                        llm_calls=llm_calls,
                        steps_executed=results,
                        patch_diffs=patch_diffs,
                        final_proof=final_proof,
                    )

                before_anchor = step.semantic_anchor.model_dump()
                new_anchor = SemanticAnchor(**proposal["semantic_anchor"])
                step_patch = step.model_copy(
                    update={
                        "semantic_anchor": new_anchor,
                        "action_type": str(proposal.get("action_type") or step.action_type),
                    }
                )
                working_recipe.steps[idx] = step_patch
                step = step_patch
                repaired_this_step = True

                # Re-run precheck after repair
                pre2 = self.adapter.precheck(step)
                if not pre2.get("ok"):
                    results.append(StepExecutionResult(step_id=step.step_id, name=step.name, status="STALE_PRECHECK_BLOCKED", reason=str(pre2.get("reason") or pre_reason)))
                    return RecipeRunResult(
                        status="STALE_PRECHECK_BLOCKED",
                        recipe=working_recipe,
                        llm_calls=llm_calls,
                        steps_executed=results,
                        patch_diffs=patch_diffs,
                        final_proof=final_proof,
                    )

                working_recipe.revision += 1
                patch_diffs.append({
                    "step_id": step.step_id,
                    "step_name": step.name,
                    "reason": pre_reason,
                    "revision": working_recipe.revision,
                    "before": before_anchor,
                    "after": new_anchor.model_dump(),
                })

            t0 = time.time()
            exec_out = self.adapter.execute(step)
            post_ok, proof = self._verify_postcondition(step.post_condition, exec_out, t0)

            if not post_ok:
                results.append(
                    StepExecutionResult(
                        step_id=step.step_id,
                        name=step.name,
                        status="POSTCONDITION_FAILED",
                        reason=str(proof.get("error") or "postcondition_failed"),
                        proof=proof,
                    )
                )
                return RecipeRunResult(
                    status="POSTCONDITION_FAILED",
                    recipe=working_recipe,
                    llm_calls=llm_calls,
                    steps_executed=results,
                    patch_diffs=patch_diffs,
                    final_proof=proof,
                )

            self._persist_checkpoint(working_recipe, step, proof)
            final_proof = proof
            results.append(
                StepExecutionResult(
                    step_id=step.step_id,
                    name=step.name,
                    status="REPAIRED" if repaired_this_step else "VERIFIED",
                    repaired=repaired_this_step,
                    proof=proof,
                )
            )

        return RecipeRunResult(
            status="VERIFIED",
            recipe=working_recipe,
            llm_calls=llm_calls,
            steps_executed=results,
            patch_diffs=patch_diffs,
            final_proof=final_proof,
        )
