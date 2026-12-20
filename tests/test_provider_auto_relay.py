"""
tests/test_provider_auto_relay.py - v0.9.0 Step 3: Ordered Provider Fallback & Mid-Task HTTP 429 Auto-Relay.

Validates:
1. Multi-step TaskContract where Provider #1 succeeds on Step 1 (receipt persisted in state_store.py)
   and returns HTTP 429 on Step 2.
2. Relay controller preserves exact locked TaskContract and Step 1 receipt, switches to Provider #2,
   resumes at Step 2 WITHOUT re-executing Step 1, and records the relay event
   (from_provider, to_provider, reason="HTTP 429", timestamp) in the audit log.
3. If all configured providers fail/exhaust, task halts cleanly with partial checkpoint preserved
   (no infinite loop; respects MAX_SUB_AGENT_CYCLES = 3).
4. Node main.js wires providerFallbackChain and dev-only Simulate 429 on Step 2 toggle.
"""

from pathlib import Path
import pytest

from protocol import TaskContract, TaskContractStatus, TierLevel, VerificationReceipt
from state_store import StateStore
from provider_relay import (
    MAX_SUB_AGENT_CYCLES,
    ProviderRateLimitError,
    ProviderRelayController,
)

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_mid_task_429_relay_preserves_step1_and_resumes_step2(tmp_path):
    store = StateStore(db_path=tmp_path / "relay_state.db")
    contract = TaskContract(
        goal="Two-step synthetic report task",
        constraints={"sandboxOnly": True, "lockedByClarification": True},
        tierCeiling=TierLevel.T1,
        status=TaskContractStatus.ACTIVE,
    )
    store.save_contract(contract)

    executed_calls = []

    def step_executor(step_index: int, step_name: str, provider: str, active_contract: TaskContract) -> VerificationReceipt:
        executed_calls.append((step_index, step_name, provider))
        assert active_contract.contractId == contract.contractId
        if step_index == 2 and provider == "groq":
            raise ProviderRateLimitError("HTTP 429 rate limit exceeded on groq")
        return VerificationReceipt(
            requestId=f"req-{step_index}-{provider}",
            contractId=active_contract.contractId,
            toolName=step_name,
            verified=True,
            predicateType="step_execution",
            stateDiff={"step_index": step_index, "step_name": step_name, "provider": provider},
        )

    controller = ProviderRelayController(
        provider_chain=["groq", "gemini", "ollama"],
        state_store=store,
        max_cycles=MAX_SUB_AGENT_CYCLES,
    )

    result = controller.run_steps(
        contract=contract,
        steps=["step_1_prepare", "step_2_synthesize"],
        executor=step_executor,
    )

    assert result.status == "COMPLETED"
    # Step 1 ran ONCE on groq; Step 2 failed on groq and resumed on gemini WITHOUT re-running Step 1
    assert executed_calls == [
        (1, "step_1_prepare", "groq"),
        (2, "step_2_synthesize", "groq"),
        (2, "step_2_synthesize", "gemini"),
    ]

    # Step receipts persisted in state_store.py
    stored_receipts = sorted(
        store.get_receipts(contract_id=contract.contractId),
        key=lambda r: r.stateDiff["step_index"],
    )
    assert len(stored_receipts) == 2
    assert stored_receipts[0].stateDiff["step_name"] == "step_1_prepare"
    assert stored_receipts[1].stateDiff["step_name"] == "step_2_synthesize"
    assert stored_receipts[1].stateDiff["provider"] == "gemini"

    # Relay audit log event recorded accurately
    assert len(result.relay_events) == 1
    ev = result.relay_events[0]
    assert ev["from_provider"] == "groq"
    assert ev["to_provider"] == "gemini"
    assert ev["reason"] == "HTTP 429"
    assert "timestamp" in ev and ev["timestamp"]
    assert result.provider_path == "groq -> (429 relay) -> gemini"


def test_all_providers_exhausted_halts_cleanly_with_partial_checkpoint(tmp_path):
    store = StateStore(db_path=tmp_path / "exhaust_state.db")
    contract = TaskContract(
        goal="Exhaustion test task",
        constraints={"sandboxOnly": True},
        tierCeiling=TierLevel.T1,
        status=TaskContractStatus.ACTIVE,
    )
    store.save_contract(contract)

    call_count = 0

    def always_429_step2(step_index: int, step_name: str, provider: str, active_contract: TaskContract) -> VerificationReceipt:
        nonlocal call_count
        call_count += 1
        if step_index == 2:
            raise ProviderRateLimitError(f"HTTP 429 from {provider}")
        return VerificationReceipt(
            requestId=f"req-{step_index}-{provider}",
            contractId=active_contract.contractId,
            toolName=step_name,
            verified=True,
            predicateType="step_execution",
            stateDiff={"step_index": step_index, "step_name": step_name, "provider": provider},
        )

    controller = ProviderRelayController(
        provider_chain=["groq", "gemini", "openai", "ollama"],
        state_store=store,
        max_cycles=3,
    )
    result = controller.run_steps(
        contract=contract,
        steps=["step_1_ok", "step_2_rate_limited"],
        executor=always_429_step2,
    )

    assert result.status == "HALTED_EXHAUSTED"
    assert result.completed_steps == 1
    assert result.checkpoint_path is not None and Path(result.checkpoint_path).is_file()
    # Respects MAX_SUB_AGENT_CYCLES = 3 (1 success + at most 3 attempts on step 2)
    assert call_count <= 1 + MAX_SUB_AGENT_CYCLES

    # Step 1 receipt remains preserved in state_store
    stored_receipts = store.get_receipts(contract_id=contract.contractId)
    assert len(stored_receipts) == 1
    assert stored_receipts[0].stateDiff["step_name"] == "step_1_ok"


def test_desktop_main_wires_fallback_chain_and_dev_simulate_429_toggle():
    main_js = (ROOT_DIR / "mycelium_desktop" / "main.js").read_text(encoding="utf-8")
    index_html = (ROOT_DIR / "mycelium_desktop" / "renderer" / "index.html").read_text(encoding="utf-8")

    assert "providerFallbackChain" in main_js
    assert "simulate429Step2" in main_js
    assert "Simulate 429 on Step 2" in index_html
