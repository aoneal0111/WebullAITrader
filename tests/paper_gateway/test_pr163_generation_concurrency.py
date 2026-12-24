"""Concurrency and rollback properties of disposable PR163 revocation generations.

All writes are to tmp_path SQLite fixtures. No PAPER trading path is opened.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3
from threading import Barrier

import pytest

from app.paper_gateway.pr163_disposable_generation_fence import (
    DisposableRecoveryGenerationFence,
)
from app.paper_gateway.pr163_disposable_lease_policy import (
    RecoveryLeaseCandidate, RecoveryLeaseContext,
    assess_disposable_lease_candidate,
)


def make_path(tmp_path):
    folder = tmp_path / "atlas-pr163-lease-parallel"
    folder.mkdir()
    return folder / "lease-test.sqlite3"


def test_parallel_revocations_allocate_distinct_persistent_generations(tmp_path):
    path = make_path(tmp_path)
    DisposableRecoveryGenerationFence(path)
    workers = 8
    launch = Barrier(workers)

    def revoke(index):
        fence = DisposableRecoveryGenerationFence(path)
        launch.wait(timeout=10)
        return fence.invalidate(
            account_id="paper-account",
            campaign_id="campaign-a",
            startup_id="startup-" + str(index),
        )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(revoke, i) for i in range(workers)]
        generations = [future.result(timeout=20) for future in futures]

    assert sorted(generations) == list(range(1, workers + 1))
    snapshot = DisposableRecoveryGenerationFence(path).snapshot()
    assert snapshot["generation"] == workers
    assert snapshot["mutation_lease_issued"] is False
    assert snapshot["operational_start_authorized"] is False


def test_sqlite_abort_rolls_back_generation_and_scope_together(tmp_path):
    path = make_path(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    assert fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="startup-a",
    ) == 1
    previous = fence.snapshot()
    # Abort the UPDATE within its transaction; no partial generation increment
    # or scope replacement may remain when reopened after the exception.
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TRIGGER reject_generation_change "
            "BEFORE UPDATE ON generation_fence "
            "BEGIN SELECT RAISE(ABORT, 'disposable fault'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="disposable fault"):
        fence.invalidate(
            account_id="paper-account", campaign_id="campaign-b",
            startup_id="startup-b",
        )
    assert DisposableRecoveryGenerationFence(path).snapshot() == previous
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER reject_generation_change")
    assert fence.invalidate(
        account_id="paper-account", campaign_id="campaign-b",
        startup_id="startup-b",
    ) == 2


def test_old_candidate_fails_after_parallel_revocations(tmp_path):
    path = make_path(tmp_path)
    fence = DisposableRecoveryGenerationFence(path)
    generation = fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="startup-old",
    )
    issued = datetime(2026, 12, 24, 16, tzinfo=timezone.utc)
    candidate = RecoveryLeaseCandidate(
        "paper-account", "campaign-a", "startup-old",
        issued, issued + timedelta(seconds=60), generation, True,
    )
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda index: DisposableRecoveryGenerationFence(path).invalidate(
                account_id="paper-account", campaign_id="campaign-a",
                startup_id="startup-new-" + str(index),
            ),
            range(4),
        ))
    assert sorted(results) == [2, 3, 4, 5]
    snap = DisposableRecoveryGenerationFence(path).snapshot()
    context = RecoveryLeaseContext(
        "paper-account", "campaign-a", "startup-old",
        issued + timedelta(seconds=1), snap["generation"],
        False, True, True,
    )
    result = assess_disposable_lease_candidate(candidate=candidate, context=context)
    assert "LEASE_REVOCATION_GENERATION_MISMATCH" in result["issues"]
    assert result["mutation_lease_issued"] is False
    assert result["order_mutations_authorized"] is False
