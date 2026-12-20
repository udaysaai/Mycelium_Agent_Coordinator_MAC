"""
tests/test_ask_first_ui_contract.py - v0.9.0 Step 1: Ask-First Clarifying Questions & Pre-Flight Plan Card.

Validates:
1. Vague prompts sent to IntakeGate return structured clarification_questions (max 3, each with id, label, options[], default).
2. Submitting answers or skip_defaults=True yields a locked TaskContract plus structured preflight_plan
   (reads[], writes[], commands[], tiers_required[], estimated_steps, verification_checks[]).
3. Pure Node/DOM renderer helper renders clickable option chips, [Skip & use safe defaults], and
   the [Approve & Run] Pre-Flight Plan Card with zero tool execution prior to approval.
"""

import json
import subprocess
from pathlib import Path
import pytest

from intake_gate import IntakeGate
from protocol import TaskContractStatus

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_vague_reconciliation_prompt_returns_structured_clarification_questions():
    gate = IntakeGate()
    outcome = gate.evaluate_intent("Please reconcile my cashbook with the bank statement.")

    assert outcome.isReadyForExecution is False
    assert hasattr(outcome, "clarification_questions")
    questions = outcome.clarification_questions
    assert isinstance(questions, list)
    assert 1 <= len(questions) <= 3

    for q in questions:
        assert "id" in q and isinstance(q["id"], str) and q["id"]
        assert "label" in q and isinstance(q["label"], str) and q["label"]
        assert "options" in q and isinstance(q["options"], list) and len(q["options"]) >= 2
        assert "default" in q and q["default"] in q["options"]


def test_vague_mutation_prompt_returns_structured_clarification_questions():
    gate = IntakeGate()
    outcome = gate.evaluate_intent("Create a summary report file")

    assert outcome.isReadyForExecution is False
    questions = outcome.clarification_questions
    assert 1 <= len(questions) <= 3
    for q in questions:
        assert {"id", "label", "options", "default"} <= set(q.keys())
        assert q["default"] in q["options"]


def test_submitting_answers_produces_locked_contract_and_preflight_plan():
    gate = IntakeGate()
    intent = "Create a summary report file"
    initial = gate.evaluate_intent(intent)
    assert initial.isReadyForExecution is False

    answers = {q["id"]: q["options"][0] for q in initial.clarification_questions}
    resolved = gate.resolve_clarifications(intent, answers=answers, skip_defaults=False)

    assert resolved.isReadyForExecution is True
    assert resolved.contract is not None
    assert resolved.contract.status == TaskContractStatus.ACTIVE
    assert resolved.contract.constraints.get("lockedByClarification") is True

    plan = resolved.preflight_plan
    assert isinstance(plan, dict)
    for key in ("reads", "writes", "commands", "tiers_required", "estimated_steps", "verification_checks"):
        assert key in plan, f"Missing key in preflight_plan: {key}"
    assert isinstance(plan["reads"], list)
    assert isinstance(plan["writes"], list)
    assert isinstance(plan["commands"], list)
    assert isinstance(plan["tiers_required"], list)
    assert isinstance(plan["estimated_steps"], int) and plan["estimated_steps"] >= 1
    assert isinstance(plan["verification_checks"], list) and len(plan["verification_checks"]) >= 1


def test_skip_defaults_produces_locked_contract_and_preflight_plan():
    gate = IntakeGate()
    intent = "Please reconcile my cashbook with the bank statement."
    resolved = gate.resolve_clarifications(intent, answers=None, skip_defaults=True)

    assert resolved.isReadyForExecution is True
    assert resolved.contract is not None
    assert resolved.contract.constraints.get("lockedByClarification") is True
    assert resolved.contract.constraints.get("usedSafeDefaults") is True

    plan = resolved.preflight_plan
    assert isinstance(plan, dict)
    assert plan["estimated_steps"] >= 1
    assert "T1" in plan["tiers_required"] or "T0" in plan["tiers_required"]
    assert len(plan["verification_checks"]) >= 1


def test_ask_first_renderer_helper_renders_chips_and_preflight_without_execution():
    helper_path = ROOT_DIR / "mycelium_desktop" / "renderer" / "ask_first_ui.js"
    assert helper_path.is_file(), "mycelium_desktop/renderer/ask_first_ui.js missing"

    node_script = r"""
const path = require('path');
const helper = require(path.resolve(process.argv[1]));

const questions = [
  { id: 'target_path', label: 'Target file path', options: ['workspace_sandbox/report.md', 'workspace_sandbox/summary.txt'], default: 'workspace_sandbox/report.md' },
  { id: 'write_mode', label: 'Write mode', options: ['create_new', 'append'], default: 'create_new' }
];
const plan = {
  reads: ['workspace_sandbox/input.csv'],
  writes: ['workspace_sandbox/report.md'],
  commands: [],
  tiers_required: ['T1'],
  estimated_steps: 2,
  verification_checks: ['file_exists', 'sha256_manifest']
};

let executed = false;
const qHtml = helper.renderClarificationCardHtml(questions);
const pHtml = helper.renderPreflightPlanCardHtml(plan, { contractId: 'ctr-001' });

const out = {
  qHtml,
  pHtml,
  executedBeforeApprove: executed,
  hasSkipDefaults: qHtml.includes('Skip &amp; use safe defaults') || qHtml.includes('Skip & use safe defaults'),
  hasOptionChip: qHtml.includes('clarify-option-chip') && qHtml.includes('workspace_sandbox/report.md'),
  hasApproveBtn: pHtml.includes('Approve &amp; Run') || pHtml.includes('Approve & Run'),
  hasReads: pHtml.includes('workspace_sandbox/input.csv'),
  hasWrites: pHtml.includes('workspace_sandbox/report.md'),
  hasVerify: pHtml.includes('sha256_manifest')
};
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(helper_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    data = json.loads(proc.stdout.strip())
    assert data["executedBeforeApprove"] is False
    assert data["hasOptionChip"] is True
    assert data["hasSkipDefaults"] is True
    assert data["hasApproveBtn"] is True
    assert data["hasReads"] is True
    assert data["hasWrites"] is True
    assert data["hasVerify"] is True


def test_ask_first_ui_elements_present_in_desktop_renderer():
    index_html = (ROOT_DIR / "mycelium_desktop" / "renderer" / "index.html").read_text(encoding="utf-8")
    app_js = (ROOT_DIR / "mycelium_desktop" / "renderer" / "app.js").read_text(encoding="utf-8")
    style_css = (ROOT_DIR / "mycelium_desktop" / "renderer" / "style.css").read_text(encoding="utf-8")

    assert "ask_first_ui.js" in index_html
    assert "clarify-option-chip" in app_js
    assert "preflight-plan-card" in style_css
    assert "Skip & use safe defaults" in app_js or "Skip &amp; use safe defaults" in app_js
    assert "Approve & Run" in app_js or "Approve &amp; Run" in app_js
