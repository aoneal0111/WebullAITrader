"""PR163 disposable cross-connection revocation serialization; no broker orders."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import sqlite3

import pytest

from app.paper_gateway.pr163_disposable_atomic_revocation import (
    DisposableAtomicRevocationBarrier,
)
from app.paper_gateway.gateway import PaperOrderGateway
from app.paper_trading.order_book import PaperOrderBook


def make(tmp_path):
    d = tmp_path / "atlas-pr163-lease-atomic"
    d.mkdir()
    barrier = DisposableAtomicRevocationBarrier(d / "lease-test.sqlite3")
    first = barrier.revoke(
        account_id="account-a", campaign_id="campaign-a", startup_id="startup-a",
    )
    scope = dict(
        generation=first, account_id="account-a",
        campaign_id="campaign-a", startup_id="startup-a",
    )
    return barrier, scope


def test_revocation_waits_for_critical_section_and_invalidates_old_generation(tmp_path):
    barrier, scope = make(tmp_path)
    started = Event()
    finished = Event()

    def revoke_other_connection():
        started.set()
        value = DisposableAtomicRevocationBarrier(barrier.path).revoke(
            account_id="account-a", campaign_id="campaign-b",
            startup_id="startup-b",
        )
        finished.set()
        return value

    with ThreadPoolExecutor(max_workers=1) as executor:
        with barrier.hold_hypothetical_dispatch(**scope) as report:
            assert report["broker_dispatch_authorized"] is False
            assert report["order_mutations_authorized"] is False
            future = executor.submit(revoke_other_connection)
            assert started.wait(timeout=2)
            assert not finished.wait(timeout=0.15)
        assert future.result(timeout=5) == scope["generation"] + 1
    with pytest.raises(RuntimeError, match="STALE_OR_MISMATCHED"):
        with barrier.hold_hypothetical_dispatch(**scope):
            pytest.fail("revoked generation entered critical section")


def test_restart_with_same_scope_and_old_generation_is_rejected(tmp_path):
    barrier, scope = make(tmp_path)
    restarted = DisposableAtomicRevocationBarrier(barrier.path)
    restarted.revoke(
        account_id="account-a", campaign_id="campaign-a", startup_id="startup-a",
    )
    with pytest.raises(RuntimeError, match="STALE_OR_MISMATCHED"):
        with restarted.hold_hypothetical_dispatch(**scope):
            pytest.fail("replayed startup generation")


@pytest.mark.parametrize("changes", [
    {"generation": True}, {"generation": 0},
    {"account_id": "account-b"}, {"campaign_id": "campaign-b"},
    {"startup_id": "startup-b"},
])
def test_invalid_or_wrong_generation_cannot_enter_scope(tmp_path, changes):
    barrier, scope = make(tmp_path)
    scope.update(changes)
    with pytest.raises((ValueError, RuntimeError)):
        with barrier.hold_hypothetical_dispatch(**scope):
            pytest.fail("unverified scope entered")


def test_aborted_hypothetical_section_does_not_issue_lease(tmp_path):
    barrier, scope = make(tmp_path)
    with pytest.raises(ZeroDivisionError):
        with barrier.hold_hypothetical_dispatch(**scope) as report:
            assert report["broker_dispatch_authorized"] is False
            1 / 0
    # A crash/rollback in a synthetic section never creates real authority.
    with barrier.hold_hypothetical_dispatch(**scope) as report:
        assert report["operational_start_authorized"] is False


def test_real_gateway_rejects_disposable_barrier_installation(tmp_path):
    barrier, _ = make(tmp_path)
    with pytest.raises(TypeError, match="ONLY_UNISSUED_OPERATIONAL_BARRIER_SUPPORTED"):
        PaperOrderGateway(PaperOrderBook(), operational_dispatch_barrier=barrier)


def test_production_paper_database_cannot_be_used(tmp_path):
    candidate = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(ValueError, match="DISPOSABLE_LEASE_FENCE_PATH_REQUIRED"):
        DisposableAtomicRevocationBarrier(candidate)
    assert not candidate.exists()


def test_seed_generation_persists_after_connection_close_and_reopen(tmp_path):
    directory = tmp_path / "atlas-pr163-lease-persist"
    directory.mkdir()
    path = directory / "lease-test.sqlite3"

    DisposableAtomicRevocationBarrier(path)
    with sqlite3.connect(path) as reader:
        assert reader.execute(
            "SELECT generation,account_id,campaign_id,startup_id "
            "FROM simulated_fence WHERE id=1"
        ).fetchone() == (0, "", "", "")

    restarted = DisposableAtomicRevocationBarrier(path)
    generation = restarted.revoke(
        account_id="account-a", campaign_id="campaign-a",
        startup_id="startup-a",
    )
    assert generation == 1
    with sqlite3.connect(path) as reader:
        assert reader.execute(
            "SELECT generation,account_id,campaign_id,startup_id "
            "FROM simulated_fence WHERE id=1"
        ).fetchone() == (1, "account-a", "campaign-a", "startup-a")


def test_reopening_disposable_fence_does_not_reset_generation(tmp_path):
    barrier, scope = make(tmp_path)
    restarted = DisposableAtomicRevocationBarrier(barrier.path)
    with restarted.hold_hypothetical_dispatch(**scope) as report:
        assert report["order_mutations_authorized"] is False
    assert restarted.revoke(
        account_id="account-a", campaign_id="campaign-b",
        startup_id="startup-b",
    ) == scope["generation"] + 1
