"""Atomic decision simulator is bound to local generation transaction only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
import sqlite3
from contextlib import closing

import pytest

from app.paper_gateway.pr163_atomic_decision_simulation import (
    simulate_disposable_mutation_decision as decide,
)
from app.paper_gateway.pr163_disposable_generation_fence import (
    DisposableRecoveryGenerationFence,
)
from app.paper_gateway.pr163_disposable_lease_policy import (
    RecoveryLeaseCandidate, RecoveryLeaseContext,
)


def fixture(tmp_path):
    folder = tmp_path / "atlas-pr163-lease-atomic"
    folder.mkdir()
    path = folder / "lease-test.sqlite3"
    fence = DisposableRecoveryGenerationFence(path)
    generation = fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="startup-a",
    )
    now = datetime(2026, 12, 24, 16, tzinfo=timezone.utc)
    candidate = RecoveryLeaseCandidate(
        "paper-account", "campaign-a", "startup-a",
        now, now + timedelta(seconds=30), generation, True,
    )
    context = RecoveryLeaseContext(
        "paper-account", "campaign-a", "startup-a",
        now + timedelta(seconds=1), generation, False, True, True,
    )
    return path, candidate, context


def audit_rows(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT generation,startup_id,verdict FROM simulated_decisions"
        ).fetchall()


def assert_non_authorizing(report):
    for key in (
        "independent_issuer_implemented", "mutation_lease_issued",
        "operational_start_authorized", "order_mutations_authorized",
        "paper_entries_authorized", "broker_mutation_attempted",
        "merge_authorized",
    ):
        assert report[key] is False


def test_valid_synthetic_candidate_records_audit_not_order(tmp_path):
    path, candidate, context = fixture(tmp_path)
    report = decide(path=path, candidate=candidate, context=context)
    assert report["candidate_policy_satisfied"] is True
    assert_non_authorizing(report)
    assert audit_rows(path) == [(1, "startup-a", "POLICY_SATISFIED_ONLY")]


def test_revocation_before_decision_rejects_stale_candidate(tmp_path):
    path, candidate, context = fixture(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    assert fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="startup-b",
    ) == 2
    result = decide(path=path, candidate=candidate, context=context)
    assert "STALE_REVOCATION_SNAPSHOT" in result["issues"]
    assert "DURABLE_SCOPE_MISMATCH" in result["issues"]
    assert result["candidate_policy_satisfied"] is False
    assert audit_rows(path) == []
    assert_non_authorizing(result)


@pytest.mark.parametrize("altered", [
    "unattested_stop", "uncertain_ack", "wrong_campaign", "expired",
])
def test_stop_ack_and_scope_fail_closed(tmp_path, altered):
    from dataclasses import replace
    path, candidate, context = fixture(tmp_path)
    if altered == "unattested_stop":
        candidate = replace(candidate, historical_stop_provenance_verified=False)
    elif altered == "uncertain_ack":
        context = replace(context, prior_mutation_uncertainty_resolved=False)
    elif altered == "wrong_campaign":
        candidate = replace(candidate, campaign_id="other-campaign")
    else:
        context = replace(context, now=candidate.expires_at)
    result = decide(path=path, candidate=candidate, context=context)
    assert result["candidate_policy_satisfied"] is False
    assert audit_rows(path) == []
    assert_non_authorizing(result)


def test_revocation_race_is_serialized_with_synthetic_decision(tmp_path):
    path, candidate, context = fixture(tmp_path)
    launch = Barrier(2)

    def decision():
        launch.wait(timeout=10)
        return decide(path=path, candidate=candidate, context=context)

    def revoke():
        launch.wait(timeout=10)
        return DisposableRecoveryGenerationFence(path).invalidate(
            account_id="paper-account", campaign_id="campaign-a",
            startup_id="startup-b",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision_future = pool.submit(decision)
        revoke_future = pool.submit(revoke)
        result = decision_future.result(timeout=20)
        generation = revoke_future.result(timeout=20)
    assert generation == 2
    rows = audit_rows(path)
    if result["candidate_policy_satisfied"]:
        assert rows == [(1, "startup-a", "POLICY_SATISFIED_ONLY")]
    else:
        assert rows == []
        assert "STALE_REVOCATION_SNAPSHOT" in result["issues"]
    assert_non_authorizing(result)


def test_simulation_does_not_override_operational_hard_block(tmp_path):
    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    path, candidate, context = fixture(tmp_path)
    assert decide(path=path, candidate=candidate, context=context)[
        "candidate_policy_satisfied"
    ]
    real_path = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            operational_recovery=True, persistence_path=str(real_path),
        )
    assert not real_path.exists()
