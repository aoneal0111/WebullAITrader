"""Offline read-only diagnostics; no real PAPER gateway or broker."""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_gateway.protective_stop_evidence import (
    classify_protective_stop_intents,
)
from app.paper_trading.order_models import OrderSide, OrderType


def _claim():
    return {
        "campaign_id": "synthetic-campaign", "lifecycle_id": "synthetic-life",
        "symbol": "SYNTH", "role": "STOP",
        "claimed_at": "2026-12-20T00:00:00+00:00",
    }


def _order(order_id, *, terminal=False, side=OrderSide.SELL,
           kind=OrderType.STOP, lifecycle="synthetic-life", symbol="SYNTH"):
    return SimpleNamespace(
        order_id=order_id, symbol=symbol, is_terminal=terminal,
        remaining_quantity=Decimal("25"),
        request=SimpleNamespace(
            strategy_lifecycle_id=lifecycle, side=side, order_type=kind,
        ),
    )


@pytest.mark.parametrize("orders,expected,working", (
    ((), "NO_MATCHING_LOCAL_STOP_UNRESOLVED", 0),
    ((_order("a", terminal=True),),
     "LOCAL_TERMINAL_STOP_ONLY_UNRESOLVED", 0),
    ((_order("a"),), "LOCAL_WORKING_STOP_OBSERVED_UNSETTLED", 1),
    ((_order("a"), _order("b")),
     "MULTIPLE_WORKING_STOPS_UNRESOLVED", 2),
    ((_order("a", side=OrderSide.BUY),
      _order("b", kind=OrderType.LIMIT),
      _order("c", symbol="OTHER"),
      _order("d", lifecycle="another")),
     "NO_MATCHING_LOCAL_STOP_UNRESOLVED", 0),
))
def test_local_evidence_never_settles_or_retries(orders, expected, working):
    claim = _claim()
    original_orders = tuple(orders)
    found = classify_protective_stop_intents((claim,), orders)
    assert len(found) == 1
    row = found[0]
    assert row["evidence_state"] == expected
    assert row["working_local_stop_count"] == working
    assert row["dispatch_settled"] is False
    assert row["safe_to_release_claim"] is False
    assert row["safe_to_retry"] is False
    assert claim == _claim()
    assert tuple(orders) == original_orders


def test_evidence_inventory_does_not_change_durable_claim(tmp_path):
    path = tmp_path / "local-evidence.sqlite3"
    store = DurablePaperExecutionStore(
        path, account_id="synthetic-account",
    )
    try:
        assert store.claim_protective_stop_intent(
            lifecycle_id="synthetic-life", symbol="SYNTH",
        )
        baseline = store.protective_stop_intents()
        first = store.protective_stop_intent_evidence()
        second = store.protective_stop_intent_evidence()
        assert first == second
        assert first[0]["evidence_state"] == "NO_MATCHING_LOCAL_STOP_UNRESOLVED"
        assert first[0]["safe_to_retry"] is False
        assert store.protective_stop_intents() == baseline
        assert not store.claim_protective_stop_intent(
            lifecycle_id="synthetic-life", symbol="SYNTH",
        )
    finally:
        store.close()

    reopened = DurablePaperExecutionStore(
        path, account_id="synthetic-account",
    )
    try:
        assert reopened.protective_stop_intent_evidence() == first
    finally:
        reopened.close()
