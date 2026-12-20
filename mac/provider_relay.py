"""
mac/provider_relay.py - Ordered Provider Fallback & Mid-Task HTTP 429 Auto-Relay (v0.9.0)

Executes multi-step TaskContracts across an ordered provider fallback chain:
- Persists each completed step's VerificationReceipt in StateStore immediately.
- Never re-executes a step that already has a persisted receipt for the locked contract.
- On HTTP 429 (ProviderRateLimitError), relays cleanly to the next configured provider
  and records the relay event (from_provider, to_provider, reason="HTTP 429", timestamp).
- Halts cleanly with a persisted partial checkpoint if all providers fail or
  MAX_SUB_AGENT_CYCLES is reached.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field

from protocol import TaskContract, VerificationReceipt
from state_store import StateStore

MAX_SUB_AGENT_CYCLES = 3


class ProviderRateLimitError(Exception):
    """Raised when an LLM provider responds with HTTP 429 rate limiting."""


class RelayRunResult(BaseModel):
    """Summary returned by ProviderRelayController.run_steps."""
    status: str  # "COMPLETED" or "HALTED_EXHAUSTED"
    contract_id: str
    completed_steps: int = 0
    total_steps: int = 0
    provider_path: str = ""
    relay_events: List[Dict[str, Any]] = Field(default_factory=list)
    checkpoint_path: Optional[str] = None
    receipts: List[VerificationReceipt] = Field(default_factory=list)


class ProviderRelayController:
    """Ordered fallback relay controller with StateStore step-receipt resumption."""

    def __init__(
        self,
        provider_chain: List[str],
        state_store: StateStore,
        max_cycles: int = MAX_SUB_AGENT_CYCLES,
    ):
        cleaned = [str(p).strip() for p in (provider_chain or []) if str(p).strip()]
        if not cleaned:
            raise ValueError("provider_chain must contain at least one provider.")
        self.provider_chain = cleaned
        self.state_store = state_store
        self.max_cycles = max(1, min(int(max_cycles), MAX_SUB_AGENT_CYCLES))

    def _completed_step_indices(self, contract_id: str) -> Dict[int, VerificationReceipt]:
        done: Dict[int, VerificationReceipt] = {}
        for receipt in self.state_store.get_receipts(contract_id=contract_id):
            idx = None
            if isinstance(receipt.stateDiff, dict):
                idx = receipt.stateDiff.get("step_index")
            if isinstance(idx, int) and receipt.verified:
                done[idx] = receipt
        return done

    def run_steps(
        self,
        contract: TaskContract,
        steps: List[str],
        executor: Callable[[int, str, str, TaskContract], VerificationReceipt],
    ) -> RelayRunResult:
        """
        Execute steps sequentially against the ordered provider chain.
        Preserves the exact locked TaskContract and persisted step receipts across HTTP 429 relays.
        """
        provider_idx = 0
        relay_events: List[Dict[str, Any]] = []
        used_providers: List[str] = [self.provider_chain[provider_idx]]
        completed_map = self._completed_step_indices(contract.contractId)

        for step_index, step_name in enumerate(steps, start=1):
            if step_index in completed_map:
                continue

            step_succeeded = False
            attempts_for_step = 0

            while attempts_for_step < self.max_cycles and provider_idx < len(self.provider_chain):
                active_provider = self.provider_chain[provider_idx]
                attempts_for_step += 1

                try:
                    receipt = executor(step_index, step_name, active_provider, contract)
                    self.state_store.save_receipt(receipt)
                    completed_map[step_index] = receipt
                    step_succeeded = True
                    break
                except ProviderRateLimitError:
                    if attempts_for_step >= self.max_cycles or (provider_idx + 1) >= len(self.provider_chain):
                        # Exhausted chain or cycle budget — persist partial checkpoint and halt cleanly
                        ckpt_path = self.state_store.save_checkpoint()
                        return RelayRunResult(
                            status="HALTED_EXHAUSTED",
                            contract_id=contract.contractId,
                            completed_steps=len(completed_map),
                            total_steps=len(steps),
                            provider_path=" -> (429 relay) -> ".join(used_providers),
                            relay_events=relay_events,
                            checkpoint_path=str(ckpt_path),
                            receipts=[completed_map[k] for k in sorted(completed_map.keys())],
                        )

                    next_provider = self.provider_chain[provider_idx + 1]
                    relay_events.append({
                        "from_provider": active_provider,
                        "to_provider": next_provider,
                        "reason": "HTTP 429",
                        "step_index": step_index,
                        "step_name": step_name,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    })
                    provider_idx += 1
                    used_providers.append(next_provider)

            if not step_succeeded:
                ckpt_path = self.state_store.save_checkpoint()
                return RelayRunResult(
                    status="HALTED_EXHAUSTED",
                    contract_id=contract.contractId,
                    completed_steps=len(completed_map),
                    total_steps=len(steps),
                    provider_path=" -> (429 relay) -> ".join(used_providers),
                    relay_events=relay_events,
                    checkpoint_path=str(ckpt_path),
                    receipts=[completed_map[k] for k in sorted(completed_map.keys())],
                )

        return RelayRunResult(
            status="COMPLETED",
            contract_id=contract.contractId,
            completed_steps=len(completed_map),
            total_steps=len(steps),
            provider_path=" -> (429 relay) -> ".join(used_providers),
            relay_events=relay_events,
            receipts=[completed_map[k] for k in sorted(completed_map.keys())],
        )
