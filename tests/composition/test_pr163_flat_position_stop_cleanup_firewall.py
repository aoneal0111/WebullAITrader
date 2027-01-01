"""Synthetic flat-position cleanup must not cancel a recovered STOP in read-only mode.

This exercises the actual autonomous bridge reconciliation on a disposable
deterministic PAPER gateway. No broker, credentials, or operational database.
"""
from dataclasses import dataclass
from decimal import Decimal

from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.strategies.warrior_momentum.autonomous_paper import (
    AutonomousPaperExecutionBridge,
    AutonomousPaperReadiness,
)
from tests.test_support.session_clock import (
    create_session_paper_composition,
    session_timestamp,
)


@dataclass(frozen=True)
class _Signal:
    symbol: str = "PMI"
    entry_trigger: Decimal = Decimal("10")
    stop_price: Decimal = Decimal("9.50")
    lifecycle_id: str = "inspection-flat-stop-001"


def test_flat_position_cleanup_cannot_cancel_restored_stop_in_inspection(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-flat-stop.sqlite3"
    seed = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("25"),
    )
    try:
        bridge = AutonomousPaperExecutionBridge(
            seed.trading_service, seed.order_command_factory,
            order_book=seed.order_book,
        )
        assert bridge.submit_entry(_Signal(), 25, Decimal("12.50"))
        seed.gateway.process_market_event(MarketEvent(
            1, session_timestamp(1), "PMI", "test", MarketEventType.QUOTE,
            QuotePayload(Decimal("9.99"), Decimal("10"),
                         Decimal("100"), Decimal("100")),
        ))
        assert bridge.submit_exit("PMI", 25, Decimal("9.50"), "STOP")
        assert len(seed.order_book.open_orders()) == 1
    finally:
        seed.close()

    inspected = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("0"),
        order_mutations_enabled=False,
    )
    try:
        before = inspected.order_book.history()
        recovered = AutonomousPaperExecutionBridge(
            inspected.trading_service, inspected.order_command_factory,
            order_book=inspected.order_book,
            position_quantity_source=lambda _symbol: Decimal("0"),
        )
        # The bridge computes canonical quantity from durable fills, not the
        # injected position source. Override only that reducer for this focused
        # synthetic flat-inventory branch test (class-level patch for slots):
        # the persisted BUY remains filled
        # and we make no claim about real account reconciliation behavior.
        monkeypatch.setattr(AutonomousPaperExecutionBridge, "_authoritative_quantity", lambda self, _symbol: Decimal("0"))
        recovered.begin_reconciliation()
        outcome = recovered.reconcile()
        # Flat inventory plus a restored working SELL invokes cleanup;
        # the gateway denies cancellation and readiness must remain blocked.
        assert outcome is AutonomousPaperReadiness.BLOCKED
        assert recovered.readiness is AutonomousPaperReadiness.BLOCKED
        assert inspected.order_book.history() == before
        assert len(inspected.order_book.open_orders()) == 1
    finally:
        inspected.close()
