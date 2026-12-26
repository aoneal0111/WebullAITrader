"""PR163 offline lease-policy simulator; no production issuance or mutation authority.

The candidate is a test-only proof of identity/lifetime/revocation semantics.
Passing this policy cannot authorize any Atlas order or operational startup.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True, slots=True)
class RecoveryLeaseCandidate:
    account_id: str
    campaign_id: str
    startup_id: str
    issued_at: datetime
    expires_at: datetime
    generation: int
    historical_stop_provenance_verified: bool


@dataclass(frozen=True, slots=True)
class RecoveryLeaseContext:
    account_id: str
    campaign_id: str
    startup_id: str
    now: datetime
    current_generation: int
    revoked: bool
    active_exposure_verified_flat: bool
    prior_mutation_uncertainty_resolved: bool


def _utc(value: datetime) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
        and value.utcoffset() == timedelta(0)
    )


def assess_disposable_lease_candidate(
    *, candidate: RecoveryLeaseCandidate | None,
    context: RecoveryLeaseContext,
) -> dict[str, object]:
    """Evaluate a bounded simulated lease while denying all real authority."""
    blockers: list[str] = []
    if not isinstance(candidate, RecoveryLeaseCandidate):
        blockers.append("LEASE_CANDIDATE_MISSING")
    if (not _utc(context.now)
        or not isinstance(context.current_generation, int)
        or isinstance(context.current_generation, bool)
        or context.current_generation < 0):
        blockers.append("CURRENT_CLOCK_OR_REVOCATION_GENERATION_UNVERIFIED")

    if candidate is not None:
        if not all(
            isinstance(field, str) and field.strip()
            for field in (candidate.account_id, candidate.campaign_id,
                          candidate.startup_id, context.account_id,
                          context.campaign_id, context.startup_id)
        ):
            blockers.append("LEASE_SCOPE_INCOMPLETE")
        elif (candidate.account_id != context.account_id
              or candidate.campaign_id != context.campaign_id
              or candidate.startup_id != context.startup_id):
            blockers.append("LEASE_SCOPE_MISMATCH")
        if (not _utc(candidate.issued_at) or not _utc(candidate.expires_at)
            or not _utc(context.now)
            or candidate.issued_at >= candidate.expires_at
            or candidate.expires_at - candidate.issued_at > timedelta(minutes=5)
            or context.now < candidate.issued_at
            or context.now >= candidate.expires_at):
            blockers.append("LEASE_TIME_WINDOW_INVALID")
        if (type(candidate.generation) is not int
            or candidate.generation != context.current_generation):
            blockers.append("LEASE_REVOCATION_GENERATION_MISMATCH")
        if candidate.historical_stop_provenance_verified is not True:
            blockers.append("HISTORICAL_STOP_PROVENANCE_UNATTESTED")

    if context.revoked is not False:
        blockers.append("LEASE_REVOKED_OR_REVOCATION_UNKNOWN")
    if context.active_exposure_verified_flat is not True:
        blockers.append("ACTIVE_EXPOSURE_NOT_VERIFIED_FLAT")
    if context.prior_mutation_uncertainty_resolved is not True:
        blockers.append("PRIOR_MUTATION_UNCERTAINTY_UNRESOLVED")

    # Even a clean *simulated* candidate is not issued by an independent
    # authority and must never be consumed by production order paths.
    return {
        "mode": "PR163_DISPOSABLE_LEASE_POLICY_TEST_ONLY",
        "candidate_policy_satisfied": not blockers,
        "issues": tuple(blockers),
        "independent_issuer_implemented": False,
        "mutation_lease_issued": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        "merge_authorized": False,
    }
