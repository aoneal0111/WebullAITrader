"""End-to-end PR163 offline acceptance: historical STOP + SDK history + dispatch denial.

The fixtures intentionally use separate domains. Local durable PAPER history
is not Webull's sandbox. A matching SDK order observation never recreates
protection or authorizes an operational restart.
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_gateway.gateway import PaperOrderGateway
from app.paper_gateway.pr163_operational_dispatch_barrier import (
    UnissuedOperationalMutationBarrier,
)
from app.paper_trading.order_book import PaperOrderBook
from app.paper_trading.command_composition import (
    create_paper_trading_command_composition,
)
from app.webull.pr163_history_ack_readonly import (
    inspect_sandbox_history_ack_get_only,
)
from app.strategies.warrior_momentum.autonomous_paper import AutonomousPaperExecutionBridge
from app.market_data.models import MarketEvent, MarketEventType, QuotePayload
from tests.test_support.session_clock import (
    create_session_paper_composition, session_timestamp,
)


class Entry:
    symbol = "HISTORY"
    entry_trigger = Decimal("10")
    lifecycle_id = "old-lifecycle"


class FakeHistory:
    def __init__(self):
        self.calls = 0

    def get_order_history(self, *args, **kwargs):
        self.calls += 1
        return [{
            "account_id": "paper-account", "client_order_id": "stop-claim-1",
            "order_id": "synthetic-order-1", "status": "ACCEPTED",
            "symbol": "HISTORY", "side": "SELL", "quantity": "10",
        }]


def test_disposable_full_restart_preserves_old_stop_and_blocks_mutation(tmp_path):
    path = tmp_path / "isolated-stop-test.sqlite3"
    original = create_session_paper_composition(
        persistence_path=str(path),
        position_average_cost_source=lambda _: Decimal("10"),
        position_quantity_source=lambda _: Decimal("10"),
    )
    bridge = AutonomousPaperExecutionBridge(
        original.trading_service, original.order_command_factory,
        order_book=original.order_book,
    )
    assert bridge.submit_entry(Entry(), 10, Decimal("50"))
    original.gateway.process_market_event(MarketEvent(
        1, session_timestamp(1), "HISTORY", "test",
        MarketEventType.QUOTE,
        QuotePayload(Decimal("9.99"), Decimal("10"),
                     Decimal("100"), Decimal("100")),
    ))
    assert bridge.submit_exit("HISTORY", 10, Decimal("9.50"), "STOP")
    historical_count = len(original.order_book.history())
    assert historical_count > 0
    original.close()

    writable = DurablePaperExecutionStore(path, account_id="paper-account")
    writable.start_new_paper_campaign(
        operation_key="PR163_TEST_ISOLATE_ONLY",
        campaign_id="new-empty-campaign",
        started_at=datetime.now(timezone.utc),
    )
    assert writable.orders() == ()
    assert len(writable.historical_orders()) == historical_count
    writable.close()
    original_bytes = path.read_bytes()

    client = FakeHistory()
    report = inspect_sandbox_history_ack_get_only(
        endpoint="https://api.sandbox.webull.com",
        environment="PAPER", account_id="paper-account",
        target_client_order_id="stop-claim-1",
        start_date=date(2026, 12, 20),
        end_date=date(2026, 12, 21),
        trade_client=SimpleNamespace(order_v3=client),
        expected_order={
            "client_order_id": "stop-claim-1",
            "symbol": "HISTORY", "side": "SELL", "quantity": "10",
        },
    )
    assert client.calls == 2
    assert report["target_record_consistent"] is True
    assert report["broker_source_authenticated"] is False
    assert report["order_acknowledged"] is False

    inspected = create_paper_trading_command_composition(
        persistence_path=str(path), order_mutations_enabled=False,
        store_read_only=True,
    )
    try:
        assert inspected.paper_campaign_id == "new-empty-campaign"
        assert inspected.order_book.open_orders() == ()
        assert inspected.order_book.history() == ()
        assert len(inspected.durable_store.historical_orders()) == historical_count
        with pytest.raises(RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED"):
            inspected.gateway.reconcile_temporal_validity()
    finally:
        inspected.close()

    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            persistence_path=str(path), operational_recovery=True,
        )
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED"):
        PaperOrderGateway(
            PaperOrderBook(),
            operational_dispatch_barrier=UnissuedOperationalMutationBarrier(),
        ).reconcile_temporal_validity()
    assert path.read_bytes() == original_bytes
