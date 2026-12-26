"""Disposable generation fences survive restarts without issuing trading leases."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.paper_gateway.pr163_disposable_generation_fence import (
    DisposableRecoveryGenerationFence,
)
from app.paper_gateway.pr163_disposable_lease_policy import (
    RecoveryLeaseCandidate, RecoveryLeaseContext,
    assess_disposable_lease_candidate,
)


def make_fence(tmp_path):
    folder = tmp_path / "atlas-pr163-lease-synthetic"
    folder.mkdir()
    return folder / "lease-test.sqlite3"


def context_for(candidate, generation, startup_id):
    return RecoveryLeaseContext(
        candidate.account_id, candidate.campaign_id, startup_id,
        candidate.issued_at + timedelta(seconds=1),
        generation, False, True, True,
    )


def test_restart_invalidates_previous_candidate_without_authorizing_orders(tmp_path):
    path = make_fence(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    first = fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a", startup_id="process-a",
    )
    issued = datetime(2026, 12, 24, 16, tzinfo=timezone.utc)
    candidate = RecoveryLeaseCandidate(
        "paper-account", "campaign-a", "process-a",
        issued, issued + timedelta(seconds=30), first, True,
    )
    assert assess_disposable_lease_candidate(
        candidate=candidate, context=context_for(candidate, first, "process-a"),
    )["candidate_policy_satisfied"] is True

    # Reopen SQLite from scratch and invalidate the old generation atomically.
    reopened = DisposableRecoveryGenerationFence(path)
    next_generation = reopened.invalidate(
        account_id="paper-account", campaign_id="campaign-a", startup_id="process-b",
    )
    assert next_generation == first + 1
    snapshot = DisposableRecoveryGenerationFence(path).snapshot()
    assert snapshot["generation"] == next_generation
    assert snapshot["startup_id"] == "process-b"
    assert snapshot["mutation_lease_issued"] is False
    assert snapshot["operational_start_authorized"] is False
    assert snapshot["order_mutations_authorized"] is False

    result = assess_disposable_lease_candidate(
        candidate=candidate,
        context=context_for(candidate, snapshot["generation"], snapshot["startup_id"]),
    )
    assert "LEASE_SCOPE_MISMATCH" in result["issues"]
    assert "LEASE_REVOCATION_GENERATION_MISMATCH" in result["issues"]
    assert result["order_mutations_authorized"] is False


def test_revocation_invalidates_even_in_same_startup(tmp_path):
    path = make_fence(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    first = fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a", startup_id="process-a",
    )
    second = fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a", startup_id="process-a",
    )
    assert second == first + 1
    assert DisposableRecoveryGenerationFence(path).snapshot()["generation"] == second


def test_scope_and_missing_directory_cannot_create_fence(tmp_path):
    with pytest.raises(ValueError, match="PATH_REQUIRED"):
        DisposableRecoveryGenerationFence(tmp_path / "paper-execution.sqlite3")
    assert not (tmp_path / "paper-execution.sqlite3").exists()
    missing = tmp_path / "atlas-pr163-lease-missing" / "lease-test.sqlite3"
    with pytest.raises(ValueError, match="PATH_REQUIRED"):
        DisposableRecoveryGenerationFence(missing)
    assert not missing.exists()


def test_malformed_scope_does_not_advance_generation(tmp_path):
    fence = DisposableRecoveryGenerationFence(make_fence(tmp_path))
    with pytest.raises(ValueError, match="SCOPE_REQUIRED"):
        fence.invalidate(account_id="", campaign_id="campaign-a", startup_id="process-a")
    assert fence.snapshot()["generation"] == 0


def test_no_real_lease_or_gateway_construction_is_exposed(tmp_path):
    from app.paper_trading.command_composition import create_paper_trading_command_composition
    path = make_fence(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    fence.invalidate(account_id="paper-account", campaign_id="campaign-a", startup_id="process-a")
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            operational_recovery=True,
            persistence_path=str(tmp_path / "paper-execution.sqlite3"),
        )
    assert not (tmp_path / "paper-execution.sqlite3").exists()
