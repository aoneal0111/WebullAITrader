"""Offline, synthetic missed-opportunity checks; never touch account data."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from app.asset_modules.grok_trade_research import EvidenceQuote
from app.asset_modules.grok_missed_opportunity_research import (
    MissedOpportunity, review_missed_opportunity, summarize_missed_opportunities,
)


T = datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)


def opportunity(**kwargs):
    base = dict(opportunity_id="miss-1", symbol="XYZ", native_strategy="WARRIOR",
                first_seen_at=T, decision_at=T + timedelta(minutes=2),
                decision_reason="SETUP_NOT_TRIGGERED", planned_quantity=D("100"))
    base.update(kwargs)
    return MissedOpportunity(**base)


def quote(minute, bid, ask, *, lag=0, qualified=False, size="100",
          codes=(), catalyst=None, published=None, seen=None):
    at = T + timedelta(minutes=minute)
    return EvidenceQuote(
        at, at + timedelta(seconds=lag), D(bid), D(ask),
        D(size), D(size), qualified_entry=qualified, signal_codes=tuple(codes),
        catalyst_id=catalyst, catalyst_published_at=published,
        catalyst_observed_at=seen,
    )


def test_as_of_signal_and_news_separate_from_hindsight_price():
    result = review_missed_opportunity(opportunity(), [
        quote(1, "9.98", "10.00", qualified=True, codes=("VWAP_RECLAIM",),
              catalyst="wire-123", published=T, seen=T + timedelta(seconds=20)),
        quote(2, "10.12", "10.14"),
        quote(5, "11.20", "11.22"),
        quote(7, "10.75", "10.79"),
    ], hindsight_until=T + timedelta(minutes=8))
    assert result.qualification_state == "QUALIFIED_AS_OF_DECISION"
    assert result.first_qualified_at == T + timedelta(minutes=1)
    assert result.pre_decision_ask == D("10.00")
    assert result.available_catalysts == ("wire-123",)
    assert result.pre_decision_signal_codes == ("VWAP_RECLAIM",)
    assert result.hindsight_high_bid == D("11.20")
    assert result.illustrative_max_move_per_share == D("1.20")
    assert result.research_only and not result.promotion_authorized


def test_stale_and_unobserved_quotes_cannot_become_early_opportunities():
    result = review_missed_opportunity(opportunity(), [
        quote(0, "9.90", "9.92", lag=8, qualified=True, codes=("STALE",)),
        quote(1, "9.94", "9.97", lag=90, qualified=True, codes=("LATE",)),
        quote(2, "9.95", "9.97", qualified=True, size="10", codes=("THIN",)),
        quote(3, "11.00", "11.02", qualified=True, codes=("FUTURE",)),
    ], hindsight_until=T + timedelta(minutes=4))
    assert result.qualification_state == "NOT_PROVEN_EXECUTABLE_AS_OF_DECISION"
    assert result.first_qualified_at is None
    assert result.pre_decision_ask is None
    assert result.illustrative_max_move_per_share is None
    assert result.hindsight_high_bid == D("11.00")


def test_future_news_not_attributed_to_missed_entry():
    result = review_missed_opportunity(opportunity(), [
        quote(1, "10", "10.10", qualified=True, codes=("BREAKOUT",),
              catalyst="future-story", published=T + timedelta(minutes=4),
              seen=T + timedelta(minutes=5)),
        quote(5, "11", "11.05"),
    ], hindsight_until=T + timedelta(minutes=6))
    assert result.available_catalysts == ()


def test_earlier_quoted_price_cannot_claim_hindsight_without_future_depth():
    result = review_missed_opportunity(opportunity(), [
        quote(1, "9.9", "10.0", qualified=True, codes=("SIGNAL",)),
        quote(5, "11.1", "11.2", size="1"),
    ], hindsight_until=T + timedelta(minutes=6))
    assert result.hindsight_high_bid is None
    assert result.illustrative_max_move_per_share is None


def test_rejects_entered_trade_bad_bound_and_unsorted_input():
    with pytest.raises(ValueError, match="entered trades"):
        review_missed_opportunity(opportunity(was_entered=True), (),
                                  hindsight_until=T + timedelta(minutes=3))
    with pytest.raises(ValueError, match="bound exceeded"):
        review_missed_opportunity(opportunity(),
                                  [quote(1, "10", "10.2")] * 3,
                                  hindsight_until=T + timedelta(minutes=3), max_quotes=2)
    with pytest.raises(ValueError, match="chronological"):
        review_missed_opportunity(opportunity(), [
            quote(3, "11", "11.2"), quote(1, "10", "10.2")],
            hindsight_until=T + timedelta(minutes=4))


def test_rollup_counts_all_misses_not_just_upside_winners():
    winner = review_missed_opportunity(opportunity(), [
        quote(1, "9.9", "10", qualified=True, codes=("VWAP",)),
        quote(3, "11", "11.1"),
    ], hindsight_until=T + timedelta(minutes=4))
    loser = review_missed_opportunity(opportunity(opportunity_id="miss-2"), [
        quote(1, "9.9", "10", qualified=True, codes=("VWAP",)),
        quote(3, "8", "8.1"),
    ], hindsight_until=T + timedelta(minutes=4))
    report = summarize_missed_opportunities((winner, loser))
    assert report["reviewed"] == 2
    assert report["qualified_as_of_decision"] == 2
    assert report["with_hindsight_peak"] == 2
    assert not report["execution_authorized"]
    with pytest.raises(ValueError, match="duplicate"):
        summarize_missed_opportunities((winner, winner))
