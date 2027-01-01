"""Causal quote joins and explicit uncertainty in closed-session depth review."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json

from tests.composition.test_pr163_scalper_fill_audit import fixture
from tools.atlas_pr163_entry_depth_review import (
    init_entry_depth, observe_entry_depth, finish_entry_depth,
)
from tools.atlas_pr163_strategy_review import review

T0 = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)


def stamp(ms):
    return T0 + timedelta(milliseconds=ms)


def order():
    result = dict(created_at=T0.isoformat(), quantity="10", filled_quantity="10")
    result["entry_depth_review"] = init_entry_depth(result)
    return result


def observe(item, source, received, bid="4", ask="8"):
    quote = dict(bid="9.95", ask="10", bid_size=bid, ask_size=ask)
    observe_entry_depth(item, stamp(source), quote,
                        None if received is None else stamp(received).isoformat())


def test_strict_causal_cutoff_and_latest_source_time():
    item = order()
    # Deliberately presented out of chronological order.
    observe(item, -100, -90)
    observe(item, -200, -20, "40", "50")
    observe(item, -2500, -2400, "50", "60")  # stale
    observe(item, -10, 0, "99", "99")       # equal receipt cutoff
    observe(item, -5, 5, "99", "99")        # received later
    observe(item, 0, 1, "99", "99")         # equal source cutoff
    observe(item, -1, None, "99", "99")     # missing receipt
    observe(item, -8, -9, "99", "99")       # impossible receipt
    finish_entry_depth(item)
    result = item["entry_depth_review"]
    assert result["status"] == "OBSERVED_DISPLAYED_DEPTH"
    assert result["latest_quote"]["age_at_creation_ms"] == 100
    assert result["receipt_not_before_creation_events"] == 2
    assert result["missing_or_invalid_receipt_events"] == 2
    assert result["recorded_quantity_exceeds_displayed_bid"]
    assert result["recorded_quantity_exceeds_displayed_ask"]
    assert D(result["shadow_quantity_at_full_displayed_book"]) == 4
    assert D(result["shadow_quantity_at_half_displayed_book"]) == 2


def test_missing_size_latest_quote_never_falls_back_to_older_depth():
    item = order()
    observe(item, -100, -80)
    observe(item, -10, -5, None, "8")
    finish_entry_depth(item)
    result = item["entry_depth_review"]
    assert result["status"] == "LATEST_QUOTE_SIZE_UNAVAILABLE"
    assert "shadow_quantity_at_full_displayed_book" not in result


def test_same_source_conflict_and_newer_resolution():
    item = order()
    observe(item, -10, -8)
    observe(item, -10, -2, "20", "30")
    observe(item, -10, -7)
    finish_entry_depth(item)
    assert item["entry_depth_review"]["status"] == "AMBIGUOUS_LATEST_SOURCE_TIMESTAMP"
    assert "shadow_quantity_at_half_displayed_book" not in item["entry_depth_review"]
    observe(item, -5, -3, "0", "8")
    finish_entry_depth(item)
    result = item["entry_depth_review"]
    assert result["status"] == "OBSERVED_DISPLAYED_DEPTH"
    assert D(result["shadow_quantity_at_full_displayed_book"]) == 0


def test_duplicates_do_not_create_missing_conflict():
    item = order()
    observe(item, -10, -5, "4.0", "8.00")
    observe(item, -10, -8)
    finish_entry_depth(item)
    evidence = item["entry_depth_review"]
    assert evidence["status"] == "OBSERVED_DISPLAYED_DEPTH"
    assert evidence["latest_quote"]["received_timestamp"] == stamp(-8).isoformat()


def test_no_fresh_causal_quote_is_unknown_not_zero():
    item = order()
    observe(item, -2500, -2400)
    observe(item, -10, 20)
    finish_entry_depth(item)
    assert item["entry_depth_review"]["status"] == "NO_CAUSALLY_RECEIVED_FRESH_QUOTE"
    assert item["entry_depth_review"]["latest_quote"] is None
    assert "shadow_quantity_at_full_displayed_book" not in item["entry_depth_review"]


def test_review_joins_precreation_depth_without_mutating_ledger(tmp_path):
    root, ledger, _ = fixture(tmp_path)
    journal = root / "localappdata" / "AtlasResearch" / "daily-research-fixture" / "journal"
    journal.mkdir(parents=True)
    file = journal / "events-00001.jsonl"
    file.write_text("\n".join(json.dumps(dict(kind="MARKET_EVENT", payload=dict(
        event_type="QUOTE", symbol="TEST", timestamp=stamp(source).isoformat(),
        received_timestamp=stamp(receipt).isoformat(),
        payload=dict(bid="9.95", ask="10", bid_size=size, ask_size="20"))))
        for source, receipt, size in [(-500, -490, "5"), (-30, 5, "100"), (5, 8, "100")]),
        encoding="utf-8")
    originals = {p: p.read_bytes() for p in (ledger, file)}
    result = review(root)
    trade = result["trades"][0]
    evidence = trade["entry_risk_evidence"][0]["entry_depth_review"]
    assert evidence["status"] == "OBSERVED_DISPLAYED_DEPTH"
    assert D(evidence["shadow_quantity_at_full_displayed_book"]) == 5
    assert D(evidence["shadow_quantity_at_half_displayed_book"]) == 2
    assert result["entry_depth_review"]["statuses"] == {"OBSERVED_DISPLAYED_DEPTH": 1}
    assert result["entry_depth_review"]["orders_exceeding_observed_bid_size"] == 1
    assert result["entry_depth_review"]["orders_exceeding_observed_ask_size"] == 0
    assert result["entry_depth_review"]["operating_quantity_changed"] is False
    assert result["execution_authorized"] is False
    assert all(p.read_bytes() == content for p, content in originals.items())
