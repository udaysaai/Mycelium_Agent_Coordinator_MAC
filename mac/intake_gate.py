"""
US Neural - Mycelium Semantic Protocol & HOL Guard
Module: intake_gate.py
Description: Conversational Intake Gate & TaskContract Compiler.
             Filters greetings and conversational inquiries, fills required parameter
             slots via clickable clarification questions, and compiles valid intent
             into locked TaskContracts with pre-flight plans.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from protocol import TaskContract, TaskContractStatus, TierLevel, ReconciliationParameters


class IntakeOutcome(BaseModel):
    """
    Result of intake gate processing.
    """
    isConversational: bool = False
    responseMessage: str = ""
    isReadyForExecution: bool = False
    missingSlots: List[str] = Field(default_factory=list)
    clarification_questions: List[Dict[str, Any]] = Field(default_factory=list)
    preflight_plan: Optional[Dict[str, Any]] = None
    contract: Optional[TaskContract] = None


class IntakeGate:
    """
    Plane 1: Conversational Parameter Intake & Plan Gate.
    Handles conversational greetings deterministically, guides vague user prompts
    into machine-checkable TaskContracts with clickable clarification options,
    and locks down execution predicates before any tool runs.
    """

    GREETING_PATTERNS = [
        r"^(hi|hello|hey|hola|namaste|greetings|howdy)\b",
        r"^(good morning|good afternoon|good evening|good night)\b",
        r"^(who are you|what are you|what can you do|help me|help)\b",
        r"^(kaise ho|kya hal hai|kya kar sakte ho)\b",
    ]

    MUTATION_KEYWORDS = [
        "write", "create", "save", "make", "dump", "export", "generate", "record"
    ]

    RECONCILIATION_KEYWORDS = [
        "reconciliation", "reconcile", "tally", "cashbook", "bank statement",
        "जुळवणी", "मेळ", "समाधान"
    ]

    def __init__(self):
        pass

    def _build_reconciliation_questions(self, missing_keys: List[str]) -> List[Dict[str, Any]]:
        """Build up to 3 concise clickable clarification questions for reconciliation."""
        catalog = {
            "cashbook_file": {
                "id": "cashbook_file",
                "label": "Cashbook file path",
                "options": [
                    "pilot_demo/adarshgaon_gramnidhi_synthetic_2024_25.xlsx",
                    "workspace_sandbox/cashbook.csv",
                ],
                "default": "pilot_demo/adarshgaon_gramnidhi_synthetic_2024_25.xlsx",
            },
            "bank_statement_file": {
                "id": "bank_statement_file",
                "label": "Bank statement file path",
                "options": [
                    "pilot_demo/adarshgaon_bank_synthetic_2024_25.csv",
                    "workspace_sandbox/bank_statement.csv",
                ],
                "default": "pilot_demo/adarshgaon_bank_synthetic_2024_25.csv",
            },
            "period_range": {
                "id": "period_range",
                "label": "Reconciliation period (YYYY-MM-DD to YYYY-MM-DD)",
                "options": [
                    "2024-04-01 to 2025-03-31",
                    "2025-04-01 to 2026-03-31",
                    "2026-04-01 to 2026-04-30",
                ],
                "default": "2024-04-01 to 2025-03-31",
            },
        }
        questions: List[Dict[str, Any]] = []
        if "cashbook_file" in missing_keys:
            questions.append(catalog["cashbook_file"])
        if "bank_statement_file" in missing_keys:
            questions.append(catalog["bank_statement_file"])
        if "period_from" in missing_keys or "period_to" in missing_keys:
            questions.append(catalog["period_range"])
        return questions[:3]

    def _build_mutation_questions(self) -> List[Dict[str, Any]]:
        """Build up to 3 concise clickable clarification questions for file creation/mutation."""
        return [
            {
                "id": "file_path",
                "label": "Target file path",
                "options": [
                    "workspace_sandbox/summary_report.md",
                    "workspace_sandbox/output.txt",
                    "workspace_sandbox/report.json",
                ],
                "default": "workspace_sandbox/summary_report.md",
            },
            {
                "id": "write_mode",
                "label": "Write mode",
                "options": ["create_new", "overwrite_with_approval", "append"],
                "default": "create_new",
            },
            {
                "id": "verification_mode",
                "label": "Verification check",
                "options": ["file_exists_and_hash", "file_exists_only"],
                "default": "file_exists_and_hash",
            },
        ]

    def build_preflight_plan(
        self,
        contract: TaskContract,
        payload: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Construct a structured pre-flight plan preview prior to any tool execution."""
        payload = payload or {}
        reads: List[str] = []
        writes: List[str] = []
        commands: List[str] = []
        verification_checks: List[str] = []

        if contract.reconciliationParameters is not None:
            rp = contract.reconciliationParameters
            reads = [rp.cashbook_file, rp.bank_statement_file]
            writes = [
                f"{rp.output_folder}/reconciliation.xlsx",
                f"{rp.output_folder}/reconciliation_result.json",
                f"{rp.output_folder}/run_manifest.json",
            ]
            tiers = ["T1"]
            estimated_steps = 3
            verification_checks = [
                "input_immutability_sha256",
                "row_conservation",
                "sum_conservation",
                "manifest_sha256",
            ]
        else:
            target = str(payload.get("file_path") or payload.get("filePath") or "")
            if target:
                writes.append(target)
            cmd = payload.get("command")
            if cmd:
                commands.append(str(cmd))
            if payload.get("read_path"):
                reads.append(str(payload["read_path"]))

            tiers = [contract.tierCeiling.value]
            if not tiers:
                tiers = ["T1"]
            estimated_steps = max(1, len(reads) + len(writes) + len(commands))
            pred_type = contract.successPredicate.get("type") if isinstance(contract.successPredicate, dict) else None
            if pred_type:
                verification_checks.append(str(pred_type))
            verification_checks.append("run_manifest_sha256")

        return {
            "reads": reads,
            "writes": writes,
            "commands": commands,
            "tiers_required": tiers,
            "estimated_steps": estimated_steps,
            "verification_checks": verification_checks,
        }

    def evaluate_intent(self, intent: str, payload: Optional[Dict[str, Any]] = None) -> IntakeOutcome:
        """
        Evaluate user intent and either respond conversationally, request missing slots
        with clickable clarification options, or synthesize a compiled TaskContract.
        """
        raw_text = (intent or "").strip()
        lower_text = raw_text.lower()
        payload = dict(payload or {})

        # 1. Check conversational greetings & general queries
        for pattern in self.GREETING_PATTERNS:
            if re.search(pattern, lower_text):
                return IntakeOutcome(
                    isConversational=True,
                    responseMessage=(
                        "Hello! I am Mycelium Agent Coordinator (MAC)—your local-first governed execution harness. "
                        "I coordinate sandboxed code execution, local filesystem operations, and telemetry nodes under "
                        "strict out-of-band verification and Human-On-The-Loop quarantine gates. "
                        "How can I assist your workflow today?"
                    ),
                    isReadyForExecution=False
                )

        # 2. Check general conversational questions
        if lower_text.endswith("?") and not any(k in lower_text for k in ["file", "run", "write", "command", "check", "exec", "reconcile", "tally"]):
            return IntakeOutcome(
                isConversational=True,
                responseMessage=(
                    f"I received your inquiry: '{raw_text}'. As your local autonomous coordinator, "
                    "I can execute sandboxed filesystem mutations, introspect system telemetry, and govern multi-tier "
                    "actions. Specify a concrete task or target to compile an execution contract."
                ),
                isReadyForExecution=False
            )

        # 3. Dedicated Reconciliation Intent Gate
        is_recon_intent = (
            any(k in lower_text for k in self.RECONCILIATION_KEYWORDS)
            or "cashbook_file" in payload
            or "bank_statement_file" in payload
        )

        if is_recon_intent:
            cb_file = payload.get("cashbook_file")
            bs_file = payload.get("bank_statement_file")
            p_from = payload.get("period_from")
            p_to = payload.get("period_to")

            # Support combined period_range answer from UI chips
            period_range = payload.get("period_range")
            if period_range and isinstance(period_range, str) and " to " in period_range:
                parts = [p.strip() for p in period_range.split(" to ", 1)]
                if len(parts) == 2:
                    p_from = p_from or parts[0]
                    p_to = p_to or parts[1]

            # Try regex parsing if not in payload
            if not cb_file:
                m = re.search(r"cashbook(?:_file)?[:=\s]+['\"]?([\w\-./\\]+\.[a-zA-Z0-9]+)['\"]?", raw_text, re.IGNORECASE)
                if m:
                    cb_file = m.group(1)
            if not bs_file:
                m = re.search(r"(?:bank(?:_statement)?(?:_file)?|statement)[:=\s]+['\"]?([\w\-./\\]+\.[a-zA-Z0-9]+)['\"]?", raw_text, re.IGNORECASE)
                if m:
                    bs_file = m.group(1)

            missing_slots = []
            missing_keys = []
            if not cb_file:
                missing_slots.append("cashbook_file (path to cashbook ledger)")
                missing_keys.append("cashbook_file")
            if not bs_file:
                missing_slots.append("bank_statement_file (path to bank statement)")
                missing_keys.append("bank_statement_file")
            if not p_from:
                missing_slots.append("period_from (reconciliation start date YYYY-MM-DD)")
                missing_keys.append("period_from")
            if not p_to:
                missing_slots.append("period_to (reconciliation end date YYYY-MM-DD)")
                missing_keys.append("period_to")

            if missing_slots:
                return IntakeOutcome(
                    isConversational=False,
                    responseMessage=(
                        f"Reconciliation task requires missing parameters to compile execution contract: "
                        f"Please provide {', '.join(missing_slots)}."
                    ),
                    isReadyForExecution=False,
                    missingSlots=missing_slots,
                    clarification_questions=self._build_reconciliation_questions(missing_keys),
                )

            # All required slots present -> synthesize contract
            out_folder = payload.get("output_folder", "workspace_sandbox/reconciliation_output")
            recon_params = ReconciliationParameters(
                cashbook_file=str(cb_file),
                bank_statement_file=str(bs_file),
                period_from=str(p_from),
                period_to=str(p_to),
                opening_balance_source=payload.get("opening_balance_source", "cashbook"),
                date_tolerance_days=int(payload.get("date_tolerance_days", 3)),
                amount_exact=bool(payload.get("amount_exact", True)),
                output_folder=str(out_folder)
            )

            constraints: Dict[str, Any] = {
                "timeoutSeconds": 60.0,
                "sandboxOnly": True,
                "networkAllowed": False,
                "shellAllowed": False,
                "readOnlyInput": True,
                "writeOnlyOutput": True,
                "outputFolder": out_folder
            }
            if payload.get("_locked_by_clarification"):
                constraints["lockedByClarification"] = True
            if payload.get("_used_safe_defaults"):
                constraints["usedSafeDefaults"] = True

            contract = TaskContract(
                goal=raw_text,
                constraints=constraints,
                successPredicate={
                    "type": "reconciliation_verification",
                    "output_folder": out_folder,
                    "cashbook_file": str(cb_file),
                    "bank_statement_file": str(bs_file)
                },
                tierCeiling=TierLevel.T1,
                reconciliationParameters=recon_params,
                status=TaskContractStatus.ACTIVE
            )

            return IntakeOutcome(
                isConversational=False,
                responseMessage=f"Compiled Reconciliation TaskContract (ID: {contract.contractId[:8]}). Ready for execution.",
                isReadyForExecution=True,
                preflight_plan=self.build_preflight_plan(contract, payload),
                contract=contract
            )

        # 4. Slot-filling inspection for file creation/mutation intents
        is_mutation_intent = any(k in lower_text for k in self.MUTATION_KEYWORDS)
        if is_mutation_intent and not ("command" in payload) and payload.get("tool_name") != "execute_shell_command":
            has_path = bool(payload.get("file_path") or payload.get("filePath"))

            # Attempt regex extraction if payload is empty
            if not has_path:
                match = re.search(r"['\"]?([\w\-./\\]+\.[a-zA-Z0-9]+)['\"]?", raw_text)
                if match:
                    has_path = True
                    payload["file_path"] = match.group(1)

            missing_slots = []
            if not has_path:
                missing_slots.append("file_path (target path or filename)")

            if missing_slots:
                return IntakeOutcome(
                    isConversational=False,
                    responseMessage=(
                        f"Task intake requires missing parameters to compile execution contract: "
                        f"Please provide {', '.join(missing_slots)}."
                    ),
                    isReadyForExecution=False,
                    missingSlots=missing_slots,
                    clarification_questions=self._build_mutation_questions(),
                )

        # 5. Synthesize valid TaskContract
        target_path = payload.get("file_path", payload.get("filePath", ""))
        predicate: Dict[str, Any] = {}
        if target_path:
            predicate = {
                "type": "file_exists",
                "path": target_path,
                "min_bytes": 1
            }

        constraints = {"timeoutSeconds": 30.0, "sandboxOnly": True}
        if payload.get("_locked_by_clarification"):
            constraints["lockedByClarification"] = True
        if payload.get("_used_safe_defaults"):
            constraints["usedSafeDefaults"] = True
        if payload.get("write_mode"):
            constraints["writeMode"] = str(payload["write_mode"])
        if payload.get("verification_mode"):
            constraints["verificationMode"] = str(payload["verification_mode"])

        contract = TaskContract(
            goal=raw_text,
            constraints=constraints,
            successPredicate=predicate,
            tierCeiling=TierLevel.T2,
            status=TaskContractStatus.ACTIVE
        )

        return IntakeOutcome(
            isConversational=False,
            responseMessage=f"Compiled TaskContract (ID: {contract.contractId[:8]}). Ready for policy evaluation.",
            isReadyForExecution=True,
            preflight_plan=self.build_preflight_plan(contract, payload),
            contract=contract
        )

    def resolve_clarifications(
        self,
        intent: str,
        answers: Optional[Dict[str, Any]] = None,
        skip_defaults: bool = False,
        payload: Optional[Dict[str, Any]] = None
    ) -> IntakeOutcome:
        """
        Apply user-selected clarification answers (or safe defaults when skip_defaults=True)
        and return a locked TaskContract with a structured pre-flight plan.
        """
        merged_payload = dict(payload or {})
        initial = self.evaluate_intent(intent, payload=dict(merged_payload))

        if initial.isReadyForExecution and initial.contract is not None:
            return initial

        provided_answers = dict(answers or {})
        for q in initial.clarification_questions:
            qid = q["id"]
            if qid in provided_answers and provided_answers[qid] not in (None, ""):
                merged_payload[qid] = provided_answers[qid]
            elif skip_defaults:
                merged_payload[qid] = q["default"]

        merged_payload["_locked_by_clarification"] = True
        merged_payload["_used_safe_defaults"] = bool(skip_defaults)

        return self.evaluate_intent(intent, payload=merged_payload)
