"""PR163 duplicate-STOP recovery must block on rejected or uncertain cancellation.

All orders are synthetic, and the only backing store is disposable local PAPER
SQLite. An additional STOP is injected into the recovered *in-memory* order
book to model ambiguous duplicate protection; no broker orders are created.
"""
from dataclasses import dataclass, replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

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
    lifecycle_id: str = "inspection-duplicate-stop"


@pytest.mark.parametrize("cancellation_mode", ["gateway_denied", "uncertain_no_ack"])
def test_duplicate_recovered_stops_block_without_removing_protection(
    tmp_path, cancellation_mode,
):
    path = tmp_path / "duplicate-stop.sqlite3"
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
        order_mutations_enabled=False,
    )
    try:
        original = inspected.order_book.open_orders()[0]
        duplicate = replace(
            original,
            order_id="synthetic-second-stop",
            request=replace(original.request, client_order_id="synthetic-second-stop"),
        )
        inspected.order_book.restore(duplicate)
        before = inspected.order_book.history()
        assert len(inspected.order_book.open_orders()) == 2

        # A missing acknowledgement is not a successful cancellation. Neither
        # branch can silently reduce the duplicate order set or return READY.
        service = (
            inspected.trading_service
            if cancellation_mode == "gateway_denied"
            else SimpleNamespace(cancel_order=lambda _request: None)
        )
        recovered = AutonomousPaperExecutionBridge(
            service, inspected.order_command_factory,
            order_book=inspected.order_book,
            position_quantity_source=lambda _symbol: Decimal("25"),
        )
        recovered.begin_reconciliation()
        result = recovered.reconcile()
        assert result is AutonomousPaperReadiness.BLOCKED
        assert recovered.readiness is AutonomousPaperReadiness.BLOCKED
        assert inspected.order_book.history() == before
        assert len(inspected.order_book.open_orders()) == 2
    finally:
        inspected.close()
