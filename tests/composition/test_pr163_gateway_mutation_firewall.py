"""Real deterministic gateway mutation firewall tests; never use Webull."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from app.services.order_command_factory import OrderEntryCommand
from tests.test_support.session_clock import (
    REGULAR_SESSION_UTC,
    create_session_paper_composition,
)
from tools.atlas_pr163_readonly_reconciliation import inspect_paper_order_book


def _request(commands):
    return commands.order_command_factory.create_placement_request(
        OrderEntryCommand(
            symbol="PMI", side="BUY", quantity=Decimal("25"),
            order_type="LIMIT", limit_price=Decimal("10"), stop_price=None,
            time_in_force="DAY", strategy_lifecycle_id="WARRIOR_MOMENTUM|PMI|offline",
            metadata={"source": "offline-inspection"},
        )
    )


def test_read_only_gateway_denies_every_mutation_port(tmp_path):
    commands = create_session_paper_composition(
        persistence_path=tmp_path / "inspection.sqlite3",
        order_mutations_enabled=False,
    )
    try:
        assert commands.order_book.history() == ()
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.place_order(_request(commands))
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.amend_protective_stop("missing", 25, Decimal("9.50"))
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.stage_correlated_target_with_stop("missing", _request(commands), Decimal("9.50"))
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.reconcile_temporal_validity(at=REGULAR_SESSION_UTC)
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            commands.gateway.process_market_event(MarketEvent(
                1, REGULAR_SESSION_UTC, "PMI", "test", MarketEventType.QUOTE,
                QuotePayload(Decimal("9.99"), Decimal("10"), Decimal("100"), Decimal("100")),
            ))
        assert commands.order_book.history() == ()
        report = inspect_paper_order_book(commands.order_book, position_quantity_source=lambda _: 0)
        assert report["orders_seen"] == 0
        assert report["operational_start_authorized"] is False
    finally:
        commands.close()


def test_existing_working_buy_cannot_be_cancelled_by_inspection_gateway(tmp_path):
    path = tmp_path / "existing.sqlite3"
    seed = create_session_paper_composition(persistence_path=path)
    try:
        result = seed.trading_service.place_order(_request(seed))
        assert result.success
        before = seed.order_book.history()
        assert len(before) == 1
    finally:
        seed.close()

    inspected = create_session_paper_composition(
        persistence_path=path,
        order_mutations_enabled=False,
    )
    try:
        assert inspected.order_book.history() == before
        order = inspected.order_book.open_orders()[0]
        cancel_request = inspected.order_command_factory.create_cancellation_request(
            order.order_id, order.request.client_order_id, source="offline-reconciliation",
        )
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            inspected.gateway.cancel_order(cancel_request)
        assert inspected.order_book.history() == before
        report = inspect_paper_order_book(inspected.order_book, position_quantity_source=lambda _: 0)
        assert report["working_buy_orders"] == 1
        assert report["operational_start_authorized"] is False
    finally:
        inspected.close()
