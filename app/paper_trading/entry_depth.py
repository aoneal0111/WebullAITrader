"""Bounded, in-memory displayed-depth evidence for controlled local PAPER BUYs.

Not an execution-capacity estimate. No artificial fills or stop restrictions.
The owning gateway serializes observations and placement under its own lock.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR

ZERO = Decimal(0)
# Reuse the existing native Quick Scalper top-of-book participation fraction
# as a provisional controlled-simulator policy, not an empirically proven level.
CONTROLLED_DEPTH_PARTICIPATION = Decimal("0.25")
MAX_DEPTH_AGE = timedelta(seconds=2)


@dataclass(frozen=True, slots=True)
class DepthBudget:
    shares: int
    reason: str | None
    source_at: datetime | None = None
    receipt_at: datetime | None = None
    bid: Decimal | None = None
    ask: Decimal | None = None
    bid_size: Decimal | None = None
    ask_size: Decimal | None = None

    def metadata(self) -> dict[str, str]:
        if self.reason is not None:
            return {}
        return {
            "controlled_depth_cap": str(self.shares),
            "controlled_depth_source_at": self.source_at.isoformat(),
            "controlled_depth_receipt_at": self.receipt_at.isoformat(),
            "controlled_depth_bid": str(self.bid),
            "controlled_depth_ask": str(self.ask),
            "controlled_depth_bid_size": str(self.bid_size),
            "controlled_depth_ask_size": str(self.ask_size),
        }


@dataclass(slots=True)
class _Book:
    source_at: datetime
    receipt_at: datetime | None
    values: tuple[Decimal, Decimal, Decimal, Decimal] | None
    ambiguous: bool = False


def _aware(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


class EntryDepthBook:
    def __init__(self, fraction: Decimal) -> None:
        if not isinstance(fraction, Decimal) or not fraction.is_finite() or not ZERO < fraction <= 1:
            raise ValueError("invalid entry depth participation")
        self.fraction = fraction
        self._books: OrderedDict[str, _Book] = OrderedDict()

    def observe(self, symbol, source, at, received, bid, ask, bid_size, ask_size, *, now):
        if not isinstance(source, str) or source.lower() != "webull" or not isinstance(symbol, str) or not symbol:
            return
        if not _aware(now):
            return
        valid_time = _aware(at) and _aware(received) and at <= received <= now
        # Future or malformed source time must not establish a usable book or
        # poison the symbol indefinitely. A fresh later source time can recover.
        if not _aware(at) or at > now:
            at = now
        old = self._books.get(symbol)
        if old is not None and at < old.source_at:
            return
        values = (bid, ask, bid_size, ask_size)
        valid_values = (all(isinstance(v, Decimal) and v.is_finite() for v in values)
                        and ZERO < bid <= ask and bid_size >= ZERO and ask_size >= ZERO)
        book = _Book(at, received if valid_time else None,
                     values if valid_time and valid_values else None)
        if old is not None and at == old.source_at:
            if old.values != book.values:
                old.ambiguous = True
            # Replays cannot refresh receipt timing or clear a conflict.
        else:
            self._books[symbol] = book
        self._books.move_to_end(symbol)
        while len(self._books) > 512:
            self._books.popitem(last=False)

    def invalidate(self, symbol: str) -> None:
        self._books.pop(symbol, None)

    def budget(self, symbol: str, now: datetime) -> DepthBudget:
        book = self._books.get(symbol)
        if book is None or not _aware(now):
            return DepthBudget(0, "PAPER_ENTRY_DEPTH_UNAVAILABLE")
        if book.ambiguous:
            return DepthBudget(0, "PAPER_ENTRY_DEPTH_AMBIGUOUS")
        if book.values is None or book.receipt_at is None:
            return DepthBudget(0, "PAPER_ENTRY_DEPTH_UNAVAILABLE")
        if not (timedelta(0) <= now-book.source_at <= MAX_DEPTH_AGE
                and timedelta(0) <= now-book.receipt_at <= MAX_DEPTH_AGE):
            return DepthBudget(0, "PAPER_ENTRY_DEPTH_STALE")
        bid, ask, bid_size, ask_size = book.values
        try:
            shares = int((min(bid_size, ask_size) * self.fraction).to_integral_value(rounding=ROUND_FLOOR))
        except (ValueError, ArithmeticError):
            return DepthBudget(0, "PAPER_ENTRY_DEPTH_UNAVAILABLE")
        return DepthBudget(shares, None if shares > 0 else "PAPER_ENTRY_DEPTH_INSUFFICIENT",
                           book.source_at, book.receipt_at, bid, ask, bid_size, ask_size)


def reserved_entry_quantity(history, symbol):
    """Total current long inventory plus unfilled BUY reservations.

    A working SELL is not an exit. Return None on contradictory evidence.
    """
    try:
        net = pending = ZERO
        for order in history:
            if order.symbol != symbol:
                continue
            filled = order.filled_quantity
            remaining = order.remaining_quantity
            if (not filled.is_finite() or not remaining.is_finite()
                    or min(filled, remaining) < ZERO):
                return None
            if order.side.value == "BUY":
                net += filled
                if not order.is_terminal:
                    pending += remaining
            elif order.side.value == "SELL":
                net -= filled
            else:
                return None
        return net + pending if net >= ZERO else None
    except (AttributeError, ValueError, TypeError, ArithmeticError):
        return None
