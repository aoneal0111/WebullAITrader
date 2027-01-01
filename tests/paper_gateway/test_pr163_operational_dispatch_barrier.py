"""PR163 real gateway denial seam: no synthetic lease can dispatch orders."""
from decimal import Decimal
from datetime import datetime, timezone

import pytest

from app.paper_gateway.gateway import PaperOrderGateway
from app.paper_gateway.pr163_operational_dispatch_barrier import (
    UnissuedOperationalMutationBarrier,
)
from app.paper_trading.order_book import PaperOrderBook
from app.paper_gateway.durable_store import DurablePaperExecutionStore
from tests.test_support.session_clock import create_session_paper_composition


def test_unissued_barrier_denies_direct_mutation_and_no_callback_bypass():
    barrier = UnissuedOperationalMutationBarrier()
    gateway = PaperOrderGateway(
        PaperOrderBook(), operational_dispatch_barrier=barrier,
    )
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED"):
        gateway.reconcile_temporal_validity()
    with pytest.raises(TypeError, match="ONLY_UNISSUED_OPERATIONAL_BARRIER_SUPPORTED"):
        PaperOrderGateway(
            PaperOrderBook(), operational_dispatch_barrier=lambda: None,
        )
    assert gateway.order_book.history() == ()


def test_disposable_paper_gateway_denies_before_any_recovery_write(tmp_path):
    path = tmp_path / "test-only-paper.sqlite3"
    original = DurablePaperExecutionStore(path, account_id="paper-account")
    original.close()
    baseline = path.read_bytes()
    readonly = DurablePaperExecutionStore(
        path, account_id="paper-account", read_only=True,
    )
    try:
        gateway = PaperOrderGateway(
            PaperOrderBook(), durable_store=readonly,
            order_mutations_enabled=False,
            operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
        )
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            gateway.reconcile_temporal_validity()
    finally:
        readonly.close()
    assert path.read_bytes() == baseline


def test_real_command_composition_with_explicit_barrier_denies_mutations(tmp_path):
    # Standalone temporary PAPER simulator only. The operational launcher
    # remains blocked; this test does not authorize actual PAPER trading.
    path = tmp_path / "test-only-orders.sqlite3"
    composition = create_session_paper_composition(
        persistence_path=str(path), order_mutations_enabled=False,
    )
    try:
        assert composition.gateway.order_mutations_enabled is False
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            composition.gateway.reconcile_temporal_validity()
    finally:
        composition.close()


def test_command_composition_uses_locked_pre_mutation_denial_barrier():
    composition = create_session_paper_composition(
        operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
        order_mutations_enabled=True,
    )
    try:
        with pytest.raises(
            RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED",
        ):
            composition.gateway.reconcile_temporal_validity()
        assert composition.order_book.history() == ()
    finally:
        composition.close()


def test_command_composition_rejects_untrusted_dispatch_callbacks():
    with pytest.raises(
        TypeError, match="ONLY_UNISSUED_OPERATIONAL_BARRIER_SUPPORTED",
    ):
        create_session_paper_composition(
            operational_dispatch_barrier=lambda: None,
        )


def test_dispatch_barrier_has_no_yielding_authority():
    barrier = UnissuedOperationalMutationBarrier()
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED",
    ):
        with barrier.hold():
            pytest.fail("unissued barrier yielded mutation authority")


def test_barrier_does_not_invoke_mutation_body_even_with_direct_gateway():
    gateway = PaperOrderGateway(
        PaperOrderBook(),
        operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
    )
    entered = []
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED",
    ):
        with gateway._mutation():
            entered.append("side-effect")
    assert entered == []
    assert gateway.order_book.history() == ()


def test_denied_dispatch_barrier_does_not_drain_queued_callbacks(monkeypatch):
    gateway = PaperOrderGateway(
        PaperOrderBook(),
        operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
    )
    invoked = []
    monkeypatch.setattr(gateway, "_drain_events", lambda: invoked.append("drained"))
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED",
    ):
        with gateway._mutation():
            pytest.fail("mutation unexpectedly entered")
    assert invoked == []


def test_denial_only_barrier_rejects_durable_startup_before_store_reads(tmp_path, monkeypatch):
    path = tmp_path / "denied-startup.sqlite3"
    store = DurablePaperExecutionStore(path, account_id="paper-account")
    before = path.read_bytes()
    called = []

    def unexpected_read(*args, **kwargs):
        called.append("read")
        raise AssertionError("denied durable startup accessed persisted state")

    monkeypatch.setattr(store, "orders", unexpected_read)
    monkeypatch.setattr(store, "events", unexpected_read)
    try:
        with pytest.raises(
            RuntimeError,
            match="PR163_DURABLE_STARTUP_DISPATCH_LEASE_NOT_ISSUED",
        ):
            PaperOrderGateway(
                PaperOrderBook(), durable_store=store,
                event_sink=lambda event: called.append("callback"),
                order_mutations_enabled=True,
                operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
            )
    finally:
        store.close()
    assert called == []
    assert path.read_bytes() == before


def test_denied_readonly_restoration_never_replays_callbacks(tmp_path):
    path = tmp_path / "readonly-replay.sqlite3"
    initial = create_session_paper_composition(
        persistence_path=str(path),
    )
    try:
        # Prove there really ARE durable events to replay, not merely an
        # empty database where callback suppression would be vacuous.
        from app.strategies.warrior_momentum.autonomous_paper import (
            AutonomousPaperExecutionBridge,
        )

        class Entry:
            symbol = "HISTORY"
            entry_trigger = Decimal("10")
            lifecycle_id = "replay-denial-test"

        bridge = AutonomousPaperExecutionBridge(
            initial.trading_service, initial.order_command_factory,
            order_book=initial.order_book,
        )
        assert bridge.submit_entry(Entry(), 10, Decimal("50"))
        assert len(initial.durable_store.events()) > 0
    finally:
        initial.close()
    before = path.read_bytes()
    reader = DurablePaperExecutionStore(
        path, account_id="paper-account", read_only=True,
    )
    called = []
    try:
        restored = PaperOrderGateway(
            PaperOrderBook(), durable_store=reader,
            order_mutations_enabled=False,
            event_sink=lambda event: called.append(event),
            operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
        )
        assert restored.order_mutations_enabled is False
        with pytest.raises(
            RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED",
        ):
            restored.reconcile_temporal_validity()
    finally:
        reader.close()
    assert called == []
    assert path.read_bytes() == before


def test_inspection_only_gateway_without_barrier_never_emits_replay_callbacks(tmp_path):
    """Read-only diagnostics may not re-drive old subscriber side effects."""
    from app.strategies.warrior_momentum.autonomous_paper import (
        AutonomousPaperExecutionBridge,
    )

    class Entry:
        symbol = "HISTORY"
        entry_trigger = Decimal("10")
        lifecycle_id = "readonly-no-barrier-test"

    path = tmp_path / "inspection-no-barrier.sqlite3"
    original = create_session_paper_composition(persistence_path=str(path))
    try:
        bridge = AutonomousPaperExecutionBridge(
            original.trading_service, original.order_command_factory,
            order_book=original.order_book,
        )
        assert bridge.submit_entry(Entry(), 10, Decimal("50"))
        assert len(original.durable_store.events()) > 0
    finally:
        original.close()

    baseline = path.read_bytes()
    store = DurablePaperExecutionStore(
        path, account_id="paper-account", read_only=True,
    )
    callbacks = []
    try:
        gateway = PaperOrderGateway(
            PaperOrderBook(), durable_store=store,
            order_mutations_enabled=False,
            event_sink=callbacks.append,
        )
        assert gateway.order_mutations_enabled is False
        assert gateway.order_book.history()
        with pytest.raises(
            RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED",
        ):
            gateway.reconcile_temporal_validity()
    finally:
        store.close()
    assert callbacks == []
    assert path.read_bytes() == baseline


def test_terminal_command_close_revokes_real_gateway_before_store_shutdown(tmp_path):
    composition = create_session_paper_composition(
        persistence_path=str(tmp_path / "terminal-close.sqlite3"),
    )
    gateway = composition.gateway
    assert gateway.order_mutations_enabled is True
    composition.close()
    assert gateway.order_mutations_enabled is False
    with pytest.raises(RuntimeError, match="PAPER_GATEWAY_DISPATCH_REVOKED"):
        gateway.reconcile_temporal_validity()
    composition.close()


def test_revoked_gateway_never_enters_late_mutations_or_drains_callbacks(monkeypatch):
    gateway = PaperOrderGateway(PaperOrderBook())
    gateway.revoke_dispatch()
    gateway.revoke_dispatch()  # terminal revocation is idempotent
    invoked = []
    monkeypatch.setattr(gateway, "_drain_events", lambda: invoked.append("drain"))
    with pytest.raises(RuntimeError, match="PAPER_GATEWAY_DISPATCH_REVOKED"):
        with gateway._mutation():
            invoked.append("mutation")
    assert invoked == []
    assert gateway.order_mutations_enabled is False


def test_terminal_revocation_serializes_with_inflight_local_mutation():
    from threading import Event, Thread

    gateway = PaperOrderGateway(PaperOrderBook())
    requested = Event()
    revoked = Event()

    def revoke():
        requested.set()
        gateway.revoke_dispatch()
        revoked.set()

    worker = Thread(target=revoke, daemon=True)
    with gateway._mutation():
        worker.start()
        assert requested.wait(2)
        # Revocation cannot complete while the mutation owns the gateway lock.
        assert not revoked.is_set()
    worker.join(2)
    assert revoked.is_set()
    assert not worker.is_alive()
    with pytest.raises(RuntimeError, match="PAPER_GATEWAY_DISPATCH_REVOKED"):
        with gateway._mutation():
            pytest.fail("late mutation entered after terminal revocation")
