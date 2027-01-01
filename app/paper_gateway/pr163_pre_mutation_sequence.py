"""PR163 pre-mutation startup sequencing dry run; never grants trading authority.

Evidence is externally supplied and synthetic or read-only. Steps must occur in
order, each explicitly verified. No broker, gateway, or database is opened.
"""
from __future__ import annotations

from collections.abc import Mapping

STEPS = (
    "VERIFY_PAPER_ONLY_MODE",
    "VERIFY_SOURCE_AND_ACCOUNT",
    "VERIFY_ACTIVE_EXPOSURE_FLAT",
    "VERIFY_HISTORICAL_RECORDS_QUARANTINED",
    "VERIFY_HISTORICAL_STOP_PROVENANCE",
    "VERIFY_PRIOR_MUTATION_ACKNOWLEDGEMENTS",
    "INVALIDATE_OLD_STARTUP_GENERATION",
    "VERIFY_INDEPENDENT_LEASE",
    "VERIFY_PRE_MUTATION_GATEWAY_BARRIER",
)


def assess_pre_mutation_startup(
    *, observations: Mapping[str, object],
    claimed_sequence: tuple[str, ...],
) -> dict[str, object]:
    """Inspect strict startup ordering; no sequence authorizes live/PAPER orders."""
    issues: list[str] = []
    if type(claimed_sequence) is not tuple or any(type(s) is not str for s in claimed_sequence):
        issues.append("STARTUP_SEQUENCE_INVALID")
        claimed_sequence = ()
    if claimed_sequence != STEPS:
        issues.append("STARTUP_SEQUENCE_OUT_OF_ORDER_OR_INCOMPLETE")
    for step in STEPS:
        if observations.get(step) is not True:
            issues.append(step + "_UNVERIFIED")
    # These claims cannot be assumed from a local test report. Their absence
    # must block readiness even when all preceding steps appear to pass.
    if observations.get("source_kind") != "DISPOSABLE":
        issues.append("NONDISPOSABLE_SOURCE_FORBIDDEN")
    if observations.get("operational_start_authorized") is not False:
        issues.append("OPERATIONAL_AUTHORITY_STATE_INVALID")
    if observations.get("order_mutations_authorized") is not False:
        issues.append("MUTATION_AUTHORITY_STATE_INVALID")
    return {
        "mode": "PR163_PRE_MUTATION_SEQUENCE_DRY_RUN_ONLY",
        "steps": STEPS,
        "issues": tuple(dict.fromkeys(issues)),
        "sequence_policy_satisfied": not issues,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
        "paper_entries_authorized": False,
        "live_trading_enabled": False,
        "mutation_lease_issued": False,
        "merge_authorized": False,
    }
