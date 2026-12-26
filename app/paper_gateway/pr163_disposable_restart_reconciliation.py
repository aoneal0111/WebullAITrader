"""PR163 disposable restart coordinator: generation and intent isolation only.

This is an independent offline diagnostic across TWO disposable SQLite files.
There are no gateway, broker, mutation, lease issuance, or startup interfaces.
Reconciliation is never interpreted as permission to retry an uncertain order.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from .pr163_disposable_generation_fence import DisposableRecoveryGenerationFence
from .pr163_disposable_mutation_intents import DisposableMutationIntentLedger
from .pr163_synthetic_ack_comparison import compare_disposable_ack_evidence


class DisposableRestartReconciliation:
    def __init__(self, *, fence_path: str | Path, intent_path: str | Path) -> None:
        self.fence = DisposableRecoveryGenerationFence(fence_path)
        self.intents = DisposableMutationIntentLedger(intent_path)

    def inspect(
        self,
        *,
        intent_key: str,
        expected_generation: int,
        expected_account_id: str,
        expected_campaign_id: str,
        expected_startup_id: str,
        expected_order: Mapping[str, object],
        broker_observations: list[Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        """Read both stores; fail closed for races, mismatches or missing data."""
        blockers: list[str] = []
        fence_before = self.fence.snapshot()
        try:
            intent = self.intents.inspect(intent_key=intent_key)
        except KeyError:
            intent = None
            blockers.append("INTENT_NOT_FOUND")
        fence_after = self.fence.snapshot()
        if fence_before != fence_after:
            blockers.append("GENERATION_CHANGED_DURING_INSPECTION")
        if type(expected_generation) is not int or expected_generation < 0:
            blockers.append("EXPECTED_GENERATION_INVALID")
        if fence_after["generation"] != expected_generation:
            blockers.append("STALE_STARTUP_GENERATION")
        for key, value in (
            ("account_id", expected_account_id),
            ("campaign_id", expected_campaign_id),
            ("startup_id", expected_startup_id),
        ):
            if type(value) is not str or not value.strip():
                blockers.append("EXPECTED_SCOPE_INVALID")
                continue
            if fence_after[key] != value:
                blockers.append("FENCE_SCOPE_MISMATCH")
            if intent is None or intent.get(key) != value:
                blockers.append("INTENT_SCOPE_MISMATCH")
        if intent is None:
            comparison = None
        else:
            if intent["state"] != "UNCERTAIN":
                blockers.append("INTENT_NOT_IN_UNCERTAIN_QUARANTINE")
            comparison = compare_disposable_ack_evidence(
                intent=intent, expected_order=expected_order,
                broker_observations=broker_observations,
            )
            if not comparison["synthetic_fields_match"]:
                blockers.append("SYNTHETIC_ORDER_EVIDENCE_INCONCLUSIVE")
        blockers.extend((
            "INDEPENDENT_BROKER_ACK_NOT_ATTESTED",
            "INDEPENDENT_OPERATIONAL_MUTATION_LEASE_NOT_IMPLEMENTED",
        ))
        return {
            "mode": "PR163_DISPOSABLE_RESTART_RECONCILIATION_ONLY",
            "issues": tuple(dict.fromkeys(blockers)),
            "generation": fence_after["generation"],
            "intent_state": intent["state"] if intent is not None else "MISSING",
            "synthetic_fields_match": (
                comparison["synthetic_fields_match"]
                if comparison is not None else False
            ),
            "historical_stop_provenance_attested": False,
            "independent_broker_ack_attested": False,
            "automatic_retry_authorized": False,
            "mutation_lease_issued": False,
            "order_mutations_authorized": False,
            "operational_start_authorized": False,
            "paper_entries_authorized": False,
            "live_trading_enabled": False,
            "merge_authorized": False,
            "broker_dispatch_performed": False,
        }
