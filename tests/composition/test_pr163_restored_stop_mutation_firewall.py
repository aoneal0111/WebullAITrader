"""Regression: recovered synthetic protection stays immutable in inspection mode.

Only disposable local PAPER SQLite fixtures are used. There is no Webull client,
account-connected startup, operational capture, or trading authorization.
"""
from dataclasses import dataclass
from decimal import Decimal

import pytest

from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from tests.test_support.session_clock import (
    create_session_paper_composition,
    session_timestamp,
)
from tools.atlas_pr163_readonly_reconciliation import inspect_paper_order_book


@dataclass(frozen=True)
class _Signal:
    symbol: str = "PMI"
    entry_trigger: Decimal = Decimal("10")
    stop_price: Decimal = Decimal("9.50")
    lifecycle_id: str = "inspection-restored-stop"


def test_recovered_stop_cannot_be_amended_or_cancelled_by_inspection_gateway(tmp_path):
    path = tmp_path / "synthetic-protection.sqlite3"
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

    recovered = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("25"),
        order_mutations_enabled=False,
    )
    try:
        before = recovered.order_book.history()
        working = recovered.order_book.open_orders()
        assert len(working) == 1
        stop = working[0]
        report = inspect_paper_order_book(
            recovered.order_book,
            position_quantity_source=lambda _symbol: Decimal("25"),
            inventory_symbols=("PMI",),
        )
        assert report["working_stop_orders"] == 1
        assert report["order_ownership_verified"] is False
        assert report["exact_protection_reconciled"] is False
        assert report["operational_start_authorized"] is False

        cancel = recovered.order_command_factory.create_cancellation_request(
            stop.order_id, stop.request.client_order_id, source="inspection-only",
        )
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            recovered.gateway.cancel_order(cancel)
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            recovered.gateway.amend_protective_stop(
                stop.order_id, 25, Decimal("9.75"),
            )
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            recovered.gateway.reconcile_temporal_validity(at=session_timestamp(2))
        assert recovered.order_book.history() == before
        assert recovered.order_book.open_orders() == working
    finally:
        recovered.close()
