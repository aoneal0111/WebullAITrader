"""Offline, evidence-bounded reviews for completed native Atlas PAPER trades.

No model call, runtime import, order placement, strategy mutation, or broker API.
All prices are retrospective *quotes*, never assumed fills. A review may
propose research hypotheses but cannot authorize a trading-policy change.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable


def _aware(value: datetime) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _positive(value: Decimal) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


@dataclass(frozen=True, slots=True)
class EvidenceQuote:
    """A historically available executable-side quote, not a simulated fill."""

    at: datetime
    observed_at: datetime
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    qualified_entry: bool = False
    signal_codes: tuple[str, ...] = ()
    catalyst_id: str | None = None
    catalyst_published_at: datetime | None = None
    catalyst_observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if not _aware(self.at) or not _aware(self.observed_at):
            raise ValueError("timezone-aware quote timestamps required")
        if self.observed_at < self.at:
            raise ValueError("quote cannot be observed before its event")
        if not _positive(self.bid) or not _positive(self.ask) or self.ask < self.bid:
            raise ValueError("valid finite bid and ask required")
        if any(not isinstance(x, Decimal) or not x.is_finite() or x < 0
               for x in (self.bid_size, self.ask_size)):
            raise ValueError("valid finite quote depth required")
        if (self.catalyst_id is None) != (self.catalyst_published_at is None):
            raise ValueError("catalyst id and publication must be paired")
        if (self.catalyst_id is None) != (self.catalyst_observed_at is None):
            raise ValueError("catalyst observation timestamp required")
        if self.catalyst_id is not None:
            if not self.catalyst_id.strip() or not _aware(self.catalyst_published_at) or not _aware(self.catalyst_observed_at):
                raise ValueError("catalyst provenance required")
            if self.catalyst_observed_at < self.catalyst_published_at:
                raise ValueError("catalyst cannot be observed before publication")


@dataclass(frozen=True, slots=True)
class CompletedTrade:
    trade_id: str
    symbol: str
    entry_at: datetime
    exit_at: datetime
    entry_price: Decimal
    exit_price: Decimal
    quantity: Decimal

    def __post_init__(self) -> None:
        if not self.trade_id or not self.symbol or not _aware(self.entry_at) or not _aware(self.exit_at):
            raise ValueError("complete trade identity and timestamps required")
        if self.exit_at <= self.entry_at:
            raise ValueError("completed exit must follow entry")
        if not all(_positive(x) for x in (self.entry_price, self.exit_price, self.quantity)):
            raise ValueError("valid filled price and quantity required")


@dataclass(frozen=True, slots=True)
class ReviewResult:
    trade_id: str
    symbol: str
    realized_pnl: Decimal
    first_qualified_signal_at: datetime | None
    entry_delay_seconds: Decimal | None
    entry_timing: str
    earlier_executable_ask: Decimal | None
    earlier_entry_candidate_at: datetime | None
    illustrative_entry_improvement: Decimal | None
    best_prior_exit_bid: Decimal | None
    illustrative_exit_improvement: Decimal | None
    captured_observed_upside_percent: Decimal | None
    available_catalysts: tuple[str, ...]
    signal_codes: tuple[str, ...]
    limitations: tuple[str, ...]
    research_only: bool = True
    promotion_authorized: bool = False


def review_completed_trade(
    trade: CompletedTrade,
    quotes: Iterable[EvidenceQuote],
    *,
    max_quote_age: timedelta = timedelta(seconds=3),
    entry_delay_tolerance: timedelta = timedelta(seconds=15),
) -> ReviewResult:
    """Compare native fills with contemporaneously observable, liquid quotes.

    Earlier candidates must have been qualified at the time, not discovered
    using later bars. Quote depth and bid/ask are *necessary but insufficient*
    proof of execution; improvement figures are illustrations, not P&L claims.
    """
    if max_quote_age <= timedelta(0) or entry_delay_tolerance < timedelta(0):
        raise ValueError("nonnegative tolerance and positive quote age required")
    evidence = tuple(quotes)
    if any(evidence[i].at > evidence[i + 1].at for i in range(len(evidence) - 1)):
        raise ValueError("quotes must be chronological")

    def timely(q: EvidenceQuote) -> bool:
        return q.observed_at - q.at <= max_quote_age

    earlier = tuple(q for q in evidence
        if q.qualified_entry
        and q.at <= q.observed_at < trade.entry_at
        and timely(q)
        and q.ask_size >= trade.quantity
        and q.signal_codes)
    first = earlier[0] if earlier else None
    best = min(earlier, key=lambda q: (q.ask, q.observed_at)) if earlier else None
    delay = (Decimal(str((trade.entry_at - first.observed_at).total_seconds()))
             if first is not None else None)
    timing = ("UNVERIFIED" if delay is None else
              "WITHIN_TOLERANCE" if delay <= Decimal(str(entry_delay_tolerance.total_seconds()))
              else "LATER_THAN_OBSERVED_SIGNAL")

    exit_candidates = tuple(q for q in evidence
        if trade.entry_at <= q.at <= q.observed_at <= trade.exit_at
        and timely(q) and q.bid_size >= trade.quantity)
    strongest = max(exit_candidates, key=lambda q: q.bid) if exit_candidates else None
    observed_profit = ((strongest.bid - trade.entry_price) * trade.quantity
                       if strongest is not None else None)
    realized = (trade.exit_price - trade.entry_price) * trade.quantity
    capture = (max(Decimal(0), realized) / observed_profit * Decimal(100)
               if observed_profit is not None and observed_profit > 0 else None)
    # News may precede the trade even when no earlier executable entry was
    # qualified. Never attribute a catalyst first seen after the actual BUY.
    catalysts = tuple(sorted({q.catalyst_id for q in evidence
        if q.catalyst_id is not None
        and q.at <= q.observed_at <= trade.entry_at
        and q.catalyst_published_at <= q.catalyst_observed_at <= trade.entry_at}))
    signals = tuple(sorted({code for q in earlier for code in q.signal_codes}))
    return ReviewResult(
        trade_id=trade.trade_id,
        symbol=trade.symbol,
        realized_pnl=realized,
        first_qualified_signal_at=first.observed_at if first else None,
        entry_delay_seconds=delay,
        entry_timing=timing,
        earlier_executable_ask=best.ask if best else None,
        earlier_entry_candidate_at=best.observed_at if best else None,
        illustrative_entry_improvement=(trade.entry_price - best.ask) * trade.quantity if best else None,
        best_prior_exit_bid=strongest.bid if strongest else None,
        illustrative_exit_improvement=(strongest.bid - trade.exit_price) * trade.quantity if strongest else None,
        captured_observed_upside_percent=capture,
        available_catalysts=catalysts,
        signal_codes=signals,
        limitations=(
            "Quotes and visible size do not establish actual executable fills.",
            "Signals and catalysts are eligible only after their recorded observation times.",
            "Retrospective best prices have look-ahead bias; walk-forward validation required.",
            "No direct strategy changes, trade decisions, broker calls or live authorization.",
        ),
    )


@dataclass(frozen=True, slots=True)
class SessionResearchSummary:
    """Deterministic end-of-session rollup; no model or order execution."""

    completed_trades: int
    winners: int
    losers: int
    flat: int
    realized_pnl: Decimal
    late_entry_candidates: int
    unverifiable_entry_timing: int
    catalysts_observed: tuple[str, ...]
    missed_opportunity_coverage: str
    promotion_authorized: bool = False


def summarize_session(
    reviews: Iterable[ReviewResult],
    *,
    missed_opportunities_reviewed: bool = False,
) -> SessionResearchSummary:
    """Aggregate actual fills, not hindsight counterfactual profits.

    'Missed opportunities reviewed' is a provenance declaration, not a
    substitute for the missing-opportunity scanner evidence itself.
    """
    items = tuple(reviews)
    if any(not item.research_only or item.promotion_authorized for item in items):
        raise ValueError("session reviews must remain research-only")
    keys = [(item.trade_id, item.symbol) for item in items]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate trade identity in session review")
    return SessionResearchSummary(
        completed_trades=len(items),
        winners=sum(item.realized_pnl > 0 for item in items),
        losers=sum(item.realized_pnl < 0 for item in items),
        flat=sum(item.realized_pnl == 0 for item in items),
        realized_pnl=sum((item.realized_pnl for item in items), Decimal(0)),
        late_entry_candidates=sum(
            item.entry_timing == "LATER_THAN_OBSERVED_SIGNAL" for item in items
        ),
        unverifiable_entry_timing=sum(
            item.entry_timing == "UNVERIFIED" for item in items
        ),
        catalysts_observed=tuple(sorted({
            catalyst for item in items for catalyst in item.available_catalysts
        })),
        missed_opportunity_coverage=(
            "REVIEWED_SEPARATELY" if missed_opportunities_reviewed else
            "MISSING_MISSED_OPPORTUNITY_EVIDENCE"
        ),
    )
