"""Offline real-PAPER-gateway regression for non-mutating startup inspection.

All order creation below seeds a disposable fixture *before* inspection.
No operational account, broker credentials or production database is used.
"""
from dataclasses import dataclass
from decimal import Decimal

from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from tests.test_support.session_clock import create_session_paper_composition
from tools.atlas_pr163_readonly_reconciliation import inspect_paper_order_book


@dataclass(frozen=True)
class Signal:
    symbol: str = "PMI"
    entry_trigger: Decimal = Decimal("10")
    stop_price: Decimal = Decimal("9.50")
    lifecycle_id: str = "inspection-synthetic-001"


def _deny(*_args, **_kwargs):
    raise AssertionError("RECONCILIATION_INSPECTION_ATTEMPTED_ORDER_MUTATION")


def test_empty_gateway_inspection_is_nonmutating_and_non_authorizing(tmp_path, monkeypatch):
    commands = create_session_paper_composition(
        persistence_path=tmp_path / "empty.sqlite3",
        position_quantity_source=lambda _symbol: Decimal("0"),
    )
    try:
        monkeypatch.setattr(commands.trading_service, "place_order", _deny)
        monkeypatch.setattr(commands.trading_service, "cancel_order", _deny)
        before = commands.order_book.history()
        result = inspect_paper_order_book(
            commands.order_book, position_quantity_source=lambda _symbol: Decimal("0"),
        )
        assert commands.order_book.history() == before == ()
        assert result["orders_seen"] == 0
        assert result["working_buy_orders"] == 0
        assert result["next_gate"] == "CONTROLLED_NONMUTATING_DESKTOP_STARTUP_STILL_REQUIRED"
        assert result["operational_start_authorized"] is False
        assert result["exact_protection_reconciled"] is False
    finally:
        commands.close()


def test_working_buy_is_flagged_without_startup_cancellation(tmp_path, monkeypatch):
    path = tmp_path / "working-buy.sqlite3"
    first = create_session_paper_composition(persistence_path=path)
    try:
        bridge = AutonomousPaperExecutionBridge(
            first.trading_service, first.order_command_factory,
            order_book=first.order_book,
        )
        assert bridge.submit_entry(Signal(), 25, Decimal("12.50"))
    finally:
        first.close()

    recovered = create_session_paper_composition(persistence_path=path)
    try:
        monkeypatch.setattr(recovered.trading_service, "place_order", _deny)
        monkeypatch.setattr(recovered.trading_service, "cancel_order", _deny)
        monkeypatch.setattr(recovered.gateway, "amend_protective_stop", _deny)
        before = recovered.order_book.history()
        result = inspect_paper_order_book(
            recovered.order_book, position_quantity_source=lambda _symbol: Decimal("0"),
        )
        assert recovered.order_book.history() == before
        assert result["working_buy_orders"] == 1
        assert result["next_gate"] == "WORKING_BUYS_REQUIRE_QUARANTINE_REVIEW"
        assert result["order_mutations_attempted"] is False
        assert result["operational_start_authorized"] is False
    finally:
        recovered.close()


def test_active_synthetic_position_requires_authoritative_stop_evidence(tmp_path, monkeypatch):
    path = tmp_path / "position.sqlite3"
    first = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("0"),
    )
    try:
        bridge = AutonomousPaperExecutionBridge(
            first.trading_service, first.order_command_factory,
            order_book=first.order_book,
            position_quantity_source=lambda _symbol: Decimal("25"),
        )
        assert bridge.submit_entry(Signal(), 25, Decimal("12.50"))
        # Synthetic position source deliberately models nonzero authoritative
        # exposure without pretending that a local working stop proves ownership.
    finally:
        first.close()

    recovered = create_session_paper_composition(persistence_path=path)
    try:
        monkeypatch.setattr(recovered.trading_service, "place_order", _deny)
        monkeypatch.setattr(recovered.trading_service, "cancel_order", _deny)
        before = recovered.order_book.history()
        result = inspect_paper_order_book(
            recovered.order_book,
            position_quantity_source=lambda _symbol: Decimal("25"),
            inventory_symbols=("PMI",),
        )
        assert recovered.order_book.history() == before
        assert result["active_position_symbols"] == 1
        assert result["next_gate"] == "ACTIVE_POSITION_REQUIRES_AUTHORITATIVE_PROTECTION_AUDIT"
        assert result["order_ownership_verified"] is False
        assert result["paper_entries_authorized"] is False
    finally:
        recovered.close()


def test_position_without_local_order_history_cannot_appear_safe(tmp_path):
    commands = create_session_paper_composition(
        persistence_path=tmp_path / "untracked-position.sqlite3",
    )
    try:
        result = inspect_paper_order_book(
            commands.order_book,
            position_quantity_source=lambda symbol: Decimal("25") if symbol == "PMI" else Decimal("0"),
            inventory_symbols=("PMI",),
        )
        assert result["orders_seen"] == 0
        assert result["active_position_symbols"] == 1
        assert result["working_stop_orders"] == 0
        assert result["authoritative_account_inventory_verified"] is False
        assert result["next_gate"] == "ACTIVE_POSITION_REQUIRES_AUTHORITATIVE_PROTECTION_AUDIT"
        assert result["operational_start_authorized"] is False
    finally:
        commands.close()


def test_recovered_synthetic_stop_is_observed_but_not_ownership_verified(tmp_path, monkeypatch):
    from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
    from tests.test_support.session_clock import session_timestamp

    path = tmp_path / "protected-position.sqlite3"
    first = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("25"),
    )
    try:
        bridge = AutonomousPaperExecutionBridge(
            first.trading_service, first.order_command_factory,
            order_book=first.order_book,
        )
        assert bridge.submit_entry(Signal(), 25, Decimal("12.50"))
        first.gateway.process_market_event(MarketEvent(
            1, session_timestamp(1), "PMI", "test", MarketEventType.QUOTE,
            QuotePayload(Decimal("9.99"), Decimal("10"), Decimal("100"), Decimal("100")),
        ))
        assert bridge.submit_exit("PMI", 25, Decimal("9.50"), "STOP")
    finally:
        first.close()

    recovered = create_session_paper_composition(
        persistence_path=path,
        position_quantity_source=lambda _symbol: Decimal("25"),
    )
    try:
        monkeypatch.setattr(recovered.trading_service, "place_order", _deny)
        monkeypatch.setattr(recovered.trading_service, "cancel_order", _deny)
        monkeypatch.setattr(recovered.gateway, "amend_protective_stop", _deny)
        before = recovered.order_book.history()
        inspection = inspect_paper_order_book(
            recovered.order_book,
            position_quantity_source=lambda _symbol: Decimal("25"),
            inventory_symbols=("PMI",),
        )
        assert recovered.order_book.history() == before
        assert inspection["working_stop_orders"] == 1
        assert inspection["active_position_symbols"] == 1
        assert inspection["order_ownership_verified"] is False
        assert inspection["exact_protection_reconciled"] is False
        assert inspection["operational_start_authorized"] is False
    finally:
        recovered.close()
