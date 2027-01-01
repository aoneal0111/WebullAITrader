"""PR163 disposable atomic decision simulation, never broker or PAPER authority.

Serializes a synthetic mutation decision with the revocation generation in
one local SQLite transaction. This demonstrates local ordering ONLY; it does
not solve atomicity with an external order gateway and issues no real lease.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import sqlite3
from contextlib import closing
from pathlib import Path

from .pr163_disposable_generation_fence import DisposableRecoveryGenerationFence
from .pr163_disposable_lease_policy import (
    RecoveryLeaseCandidate,
    RecoveryLeaseContext,
    assess_disposable_lease_candidate,
)


def simulate_disposable_mutation_decision(
    *, path: str | Path,
    candidate: RecoveryLeaseCandidate,
    context: RecoveryLeaseContext,
) -> dict[str, object]:
    """Atomically assess the fence and append an audit-only synthetic decision."""
    fence = DisposableRecoveryGenerationFence(path)
    issues: list[str] = []
    with closing(sqlite3.connect(str(fence.path), timeout=5)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS simulated_decisions("
                "sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
                "generation INTEGER NOT NULL, "
                "startup_id TEXT NOT NULL, verdict TEXT NOT NULL)"
            )
            row = conn.execute(
                "SELECT generation,account_id,campaign_id,startup_id "
                "FROM generation_fence WHERE id=1"
            ).fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                issues.append("GENERATION_FENCE_INVALID")
            else:
                generation, account, campaign, startup = row
                if generation != context.current_generation:
                    issues.append("STALE_REVOCATION_SNAPSHOT")
                if (account != context.account_id
                    or campaign != context.campaign_id
                    or startup != context.startup_id):
                    issues.append("DURABLE_SCOPE_MISMATCH")
                policy = assess_disposable_lease_candidate(
                    candidate=candidate,
                    context=replace(context, current_generation=generation),
                )
                issues.extend(policy["issues"])
            permitted_in_simulation = not issues
            if permitted_in_simulation:
                conn.execute(
                    "INSERT INTO simulated_decisions(generation,startup_id,verdict)"
                    " VALUES(?,?,'POLICY_SATISFIED_ONLY')",
                    (generation, startup),
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return {
        "mode": "PR163_DISPOSABLE_ATOMIC_DECISION_SIMULATION",
        "candidate_policy_satisfied": permitted_in_simulation,
        "issues": tuple(dict.fromkeys(issues)),
        "independent_issuer_implemented": False,
        "mutation_lease_issued": False,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
        "paper_entries_authorized": False,
        "broker_mutation_attempted": False,
        "merge_authorized": False,
    }
