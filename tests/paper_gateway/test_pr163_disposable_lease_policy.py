"""PR163 disposable lease simulation is scoped, expiring and non-authorizing."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.paper_gateway.pr163_disposable_lease_policy import (
    RecoveryLeaseCandidate, RecoveryLeaseContext,
    assess_disposable_lease_candidate as assess,
)


def fixture():
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    return (
        RecoveryLeaseCandidate(
            "paper-account", "active-campaign", "startup-a", now,
            now + timedelta(seconds=60), 4, True,
        ),
        RecoveryLeaseContext(
            "paper-account", "active-campaign", "startup-a",
            now + timedelta(seconds=1), 4, False, True, True,
        ),
    )


def safe(report):
    for key in ("mutation_lease_issued", "operational_start_authorized",
                "paper_entries_authorized", "order_mutations_authorized",
                "merge_authorized", "independent_issuer_implemented"):
        assert report[key] is False
    return report


def test_matching_short_lived_candidate_still_cannot_authorize_orders():
    candidate, context = fixture()
    report = safe(assess(candidate=candidate, context=context))
    assert report["candidate_policy_satisfied"] is True
    assert report["issues"] == ()


@pytest.mark.parametrize("field,value", [
    ("account_id", "other-account"),
    ("campaign_id", "previous-campaign"),
    ("startup_id", "previous-process"),
])
def test_scope_mismatch_rejected(field, value):
    candidate, context = fixture()
    report = safe(assess(candidate=replace(candidate, **{field: value}),
                         context=context))
    assert "LEASE_SCOPE_MISMATCH" in report["issues"]


def test_expiry_and_future_issue_rejected():
    candidate, context = fixture()
    for when in (candidate.expires_at, candidate.issued_at - timedelta(seconds=1)):
        result = safe(assess(candidate=candidate, context=replace(context, now=when)))
        assert "LEASE_TIME_WINDOW_INVALID" in result["issues"]


def test_oversized_lease_window_rejected():
    candidate, context = fixture()
    result = safe(assess(
        candidate=replace(candidate, expires_at=candidate.issued_at + timedelta(minutes=6)),
        context=context,
    ))
    assert "LEASE_TIME_WINDOW_INVALID" in result["issues"]


def test_revocation_and_generation_change_rejected():
    candidate, context = fixture()
    for altered in (replace(context, revoked=True),
                    replace(context, current_generation=5)):
        result = safe(assess(candidate=candidate, context=altered))
        assert result["candidate_policy_satisfied"] is False


def test_unknown_stop_history_or_mutation_ack_must_block():
    candidate, context = fixture()
    result = safe(assess(
        candidate=replace(candidate, historical_stop_provenance_verified=False),
        context=context,
    ))
    assert "HISTORICAL_STOP_PROVENANCE_UNATTESTED" in result["issues"]
    result = safe(assess(
        candidate=candidate,
        context=replace(context, prior_mutation_uncertainty_resolved=False),
    ))
    assert "PRIOR_MUTATION_UNCERTAINTY_UNRESOLVED" in result["issues"]


def test_nonflat_exposure_and_missing_candidate_rejected():
    candidate, context = fixture()
    result = safe(assess(candidate=candidate,
                         context=replace(context, active_exposure_verified_flat=False)))
    assert "ACTIVE_EXPOSURE_NOT_VERIFIED_FLAT" in result["issues"]
    result = safe(assess(candidate=None, context=context))
    assert "LEASE_CANDIDATE_MISSING" in result["issues"]


def test_bad_clock_rejected():
    candidate, context = fixture()
    result = safe(assess(
        candidate=candidate,
        context=replace(context, now=datetime(2026, 12, 24)),
    ))
    assert "CURRENT_CLOCK_OR_REVOCATION_GENERATION_UNVERIFIED" in result["issues"]


def test_operational_command_graph_refuses_even_matching_candidate(tmp_path):
    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    candidate, context = fixture()
    assert assess(candidate=candidate, context=context)["candidate_policy_satisfied"]
    target = tmp_path / "must-not-create.sqlite3"
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            persistence_path=str(target), operational_recovery=True,
        )
    assert not target.exists()
