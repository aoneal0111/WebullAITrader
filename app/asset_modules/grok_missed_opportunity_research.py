"""Research-only attribution of native Atlas opportunities that were not entered.

Inputs are explicit immutable observation snapshots. No provider, orders,
databases, automation or strategy changes. Future quotes are labeled hindsight.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Iterable

from .grok_trade_research import EvidenceQuote, _aware, _positive


@dataclass(frozen=True, slots=True)
class MissedOpportunity:
    opportunity_id: str
    symbol: str
    native_strategy: str
    first_seen_at: datetime
    decision_at: datetime
    decision_reason: str
    planned_quantity: Decimal
    was_entered: bool = False

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.opportunity_id, self.symbol, self.native_strategy,
                                 self.decision_reason)):
            raise ValueError("opportunity identity, strategy and reason required")
        if not _aware(self.first_seen_at) or not _aware(self.decision_at):
            raise ValueError("timezone-aware opportunity timestamps required")
        if self.decision_at < self.first_seen_at:
            raise ValueError("decision cannot precede first observation")
        if not _positive(self.planned_quantity):
            raise ValueError("positive planned quantity required")
        if type(self.was_entered) is not bool:
            raise ValueError("explicit entry disposition required")


@dataclass(frozen=True, slots=True)
class MissedOpportunityReview:
    opportunity_id: str
    symbol: str
    native_strategy: str
    decision_reason: str
    qualification_state: str
    first_qualified_at: datetime | None
    pre_decision_ask: Decimal | None
    pre_decision_signal_codes: tuple[str, ...]
    available_catalysts: tuple[str, ...]
    hindsight_high_bid: Decimal | None
    hindsight_peak_at: datetime | None
    illustrative_max_move_per_share: Decimal | None
    limitations: tuple[str, ...]
    research_only: bool = True
    promotion_authorized: bool = False


def review_missed_opportunity(
    opportunity: MissedOpportunity,
    quotes: Iterable[EvidenceQuote],
    *,
    hindsight_until: datetime,
    max_quote_age: timedelta = timedelta(seconds=3),
    max_quotes: int = 10000,
) -> MissedOpportunityReview:
    """Separate *known-at-decision* qualification from subsequent price movement.

    A quote only qualifies if it was observed by the decision time, has
    contemporaneous signal codes, is marked qualified, and shows sufficient
    ask size. No future news, unobserved quote, or insufficient-size price
    can explain why an entry was available. Subsequent high bid is hindsight
    and is never treated as actual or guaranteed realized profit.
    """
    if opportunity.was_entered:
        raise ValueError("entered trades must use completed-trade review")
    if not _aware(hindsight_until) or hindsight_until < opportunity.decision_at:
        raise ValueError("valid hindsight horizon required")
    if max_quote_age <= timedelta(0) or type(max_quotes) is not int or not 1 <= max_quotes <= 10000:
        raise ValueError("bounded research evidence required")
    evidence = tuple(quotes)
    if len(evidence) > max_quotes:
        raise ValueError("quote evidence bound exceeded")
    if any(not isinstance(q, EvidenceQuote) for q in evidence):
        raise ValueError("quote evidence type required")
    if any(evidence[i].at > evidence[i + 1].at for i in range(len(evidence) - 1)):
        raise ValueError("quotes must be chronological")

    def timely(q: EvidenceQuote) -> bool:
        return q.observed_at - q.at <= max_quote_age

    pre = tuple(q for q in evidence
                if opportunity.first_seen_at <= q.at <= q.observed_at <= opportunity.decision_at
                and timely(q))
    qualified = tuple(q for q in pre
                      if q.qualified_entry and q.signal_codes
                      and q.ask_size >= opportunity.planned_quantity)
    first = qualified[0] if qualified else None
    best = min(qualified, key=lambda q: (q.ask, q.observed_at)) if qualified else None
    catalysts = tuple(sorted({q.catalyst_id for q in pre
                              if q.catalyst_id is not None
                              and q.catalyst_published_at <= q.catalyst_observed_at
                              <= opportunity.decision_at}))
    future = tuple(q for q in evidence
                   if opportunity.decision_at < q.at <= q.observed_at <= hindsight_until
                   and timely(q) and q.bid_size >= opportunity.planned_quantity)
    peak = max(future, key=lambda q: (q.bid, -q.observed_at.timestamp())) if future else None
    return MissedOpportunityReview(
        opportunity_id=opportunity.opportunity_id,
        symbol=opportunity.symbol,
        native_strategy=opportunity.native_strategy,
        decision_reason=opportunity.decision_reason,
        qualification_state="QUALIFIED_AS_OF_DECISION" if first else "NOT_PROVEN_EXECUTABLE_AS_OF_DECISION",
        first_qualified_at=first.observed_at if first else None,
        pre_decision_ask=best.ask if best else None,
        pre_decision_signal_codes=tuple(sorted({code for q in qualified for code in q.signal_codes})),
        available_catalysts=catalysts,
        hindsight_high_bid=peak.bid if peak else None,
        hindsight_peak_at=peak.observed_at if peak else None,
        illustrative_max_move_per_share=(peak.bid - best.ask if peak and best else None),
        limitations=(
            "No execution or fill is inferred from bid/ask, displayed size or model output.",
            "Hindsight peak is not information available at the original decision.",
            "Missing or late source evidence cannot justify an earlier entry.",
            "Observed candidates include losing setups; replay and walk-forward required.",
            "No strategy mutation, live approval, order placement or broker connection.",
        ),
    )


def summarize_missed_opportunities(
    reviews: Iterable[MissedOpportunityReview],
) -> dict[str, object]:
    """Bounded rollup; never equate positive hindsight excursions with profits."""
    items = tuple(reviews)
    if len(items) > 10000 or any(not isinstance(item, MissedOpportunityReview)
                                  or not item.research_only or item.promotion_authorized
                                  for item in items):
        raise ValueError("research-only bounded missed-opportunity reviews required")
    ids = [item.opportunity_id for item in items]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate opportunity identity")
    return dict(
        reviewed=len(items),
        qualified_as_of_decision=sum(item.qualification_state == "QUALIFIED_AS_OF_DECISION"
                                     for item in items),
        unproven_at_decision=sum(item.qualification_state != "QUALIFIED_AS_OF_DECISION"
                                 for item in items),
        with_hindsight_peak=sum(item.hindsight_high_bid is not None for item in items),
        execution_authorized=False,
        promotion_authorized=False,
    )
