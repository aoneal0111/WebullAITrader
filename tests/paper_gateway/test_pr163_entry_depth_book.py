"""Deterministic controlled depth-cache regressions; no broker or GUI."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

from app.paper_trading.entry_depth import EntryDepthBook, reserved_entry_quantity

NOW = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)


def observe(book, at=NOW, received=NOW, bid_size="1156", ask_size="189", source="webull", now=NOW, symbol="NVA"):
    book.observe(symbol, source, at, received, D("3.43"), D("3.44"),
                 D(bid_size), D(ask_size), now=now)


def test_two_sided_depth_cap_reproduces_nva_entry_evidence():
    book = EntryDepthBook(D(".25"))
    observe(book)
    budget = book.budget("NVA", NOW)
    assert budget.reason is None
    assert budget.shares == 47
    assert budget.metadata()["controlled_depth_ask_size"] == "189"
    assert book.budget("EHGO", NOW).reason == "PAPER_ENTRY_DEPTH_UNAVAILABLE"


def test_weak_bid_caps_even_with_large_ask():
    book = EntryDepthBook(D(".25"))
    observe(book, bid_size="12", ask_size="2000")
    assert book.budget("NVA", NOW).shares == 3


def test_conflicting_same_source_time_is_not_repaired_by_duplicates():
    book = EntryDepthBook(D(".25"))
    observe(book)
    observe(book, ask_size="100")
    observe(book)
    assert book.budget("NVA", NOW).reason == "PAPER_ENTRY_DEPTH_AMBIGUOUS"
    later = NOW + timedelta(milliseconds=50)
    observe(book, at=later, received=later, now=later, ask_size="200")
    assert book.budget("NVA", later).shares == 50
    observe(book, at=NOW, received=later, now=later, ask_size="800")
    assert book.budget("NVA", later).shares == 50


def test_no_stale_future_invalid_or_untrusted_size_accepted():
    book = EntryDepthBook(D(".25"))
    observe(book, source="other")
    assert book.budget("NVA", NOW).shares == 0
    observe(book, received=None)
    assert book.budget("NVA", NOW).shares == 0
    later = NOW + timedelta(milliseconds=100)
    observe(book, at=later, received=later, now=later)
    assert book.budget("NVA", later+timedelta(seconds=2)).shares == 47
    assert book.budget("NVA", later+timedelta(seconds=2, microseconds=1)).reason == "PAPER_ENTRY_DEPTH_STALE"
    future = later + timedelta(days=1)
    observe(book, at=future, received=future, now=later)
    assert book.budget("NVA", later).shares == 0
    later += timedelta(milliseconds=100)
    observe(book, at=later, received=later, now=later, ask_size="NaN")
    assert book.budget("NVA", later).shares == 0
    later += timedelta(milliseconds=100)
    observe(book, at=later, received=later, now=later, ask_size="0")
    assert book.budget("NVA", later).reason == "PAPER_ENTRY_DEPTH_INSUFFICIENT"


def test_depth_reservation_uses_confirmed_sells_not_working_exits():
    def order(side, filled, remaining, terminal=False, symbol="NVA"):
        return SimpleNamespace(symbol=symbol, side=SimpleNamespace(value=side),
            filled_quantity=D(filled), remaining_quantity=D(remaining), is_terminal=terminal)
    orders = [
        order("BUY","9","20"),
        order("SELL","3","6"),
        order("BUY","0","7",terminal=True),
        order("BUY","100","100",symbol="OTHER"),
    ]
    assert reserved_entry_quantity(orders, "NVA") == D(26)
    assert reserved_entry_quantity([order("SELL","1","0")], "NVA") is None
