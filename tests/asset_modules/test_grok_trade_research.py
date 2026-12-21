from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from app.asset_modules.grok_trade_research import (
    CompletedTrade, EvidenceQuote, review_completed_trade, summarize_session,
)


T = datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)


def trade():
    return CompletedTrade("paper-1", "XYZ", T + timedelta(minutes=3),
                          T + timedelta(minutes=12), D("10.50"),
                          D("11.00"), D("100"))


def quote(minute, bid, ask, *, lag=0, depth="100", eligible=False,
          signals=(), catalyst=None, published=None, seen=None):
    event = T + timedelta(minutes=minute)
    return EvidenceQuote(
        event, event + timedelta(seconds=lag), D(bid), D(ask),
        D(depth), D(depth), qualified_entry=eligible,
        signal_codes=tuple(signals), catalyst_id=catalyst,
        catalyst_published_at=published, catalyst_observed_at=seen,
    )


def test_trade_review_reports_earlier_entry_and_limited_exit_opportunity():
    q = [
        quote(1, "9.98", "10.00", eligible=True,
              signals=("VWAP_RECLAIM", "VOLUME_EXPANSION"),
              catalyst="wire-123", published=T, seen=T + timedelta(seconds=25)),
        quote(2, "10.18", "10.20", eligible=True, signals=("BREAKOUT",)),
        quote(7, "11.40", "11.42"),
        quote(9, "11.20", "11.22"),
    ]
    result = review_completed_trade(trade(), q)
    assert result.realized_pnl == D("50.00")
    assert result.entry_delay_seconds == D("120")
    assert result.entry_timing == "LATER_THAN_OBSERVED_SIGNAL"
    assert result.earlier_executable_ask == D("10.00")
    assert result.illustrative_entry_improvement == D("50.00")
    assert result.illustrative_exit_improvement == D("40.00")
    assert result.available_catalysts == ("wire-123",)
    assert result.captured_observed_upside_percent == D("50") / D("90") * D("100")
    assert not result.promotion_authorized and result.research_only


def test_stale_and_insufficient_depth_cannot_form_early_entry():
    quotes = [
        quote(0, "9.9", "10", lag=30, eligible=True, signals=("OLD",)),
        quote(1, "9.9", "10", depth="10", eligible=True, signals=("THIN",)),
        quote(2, "10", "10.2", eligible=True),
    ]
    result = review_completed_trade(trade(), quotes)
    assert result.entry_timing == "UNVERIFIED"
    assert result.earlier_executable_ask is None
    assert result.illustrative_entry_improvement is None


def test_future_news_not_attributed_to_earlier_trade():
    q = quote(1, "9.9", "10", eligible=True, signals=("BREAKOUT",),
              catalyst="late-news", published=T + timedelta(minutes=5),
              seen=T + timedelta(minutes=6))
    assert review_completed_trade(trade(), [q]).available_catalysts == ()


def test_pre_entry_news_is_attributed_even_when_entry_could_not_be_qualified():
    q = quote(1, "9.9", "10.0", eligible=False,
              catalyst="SEC-123", published=T, seen=T + timedelta(seconds=30))
    result = review_completed_trade(trade(), [q])
    assert result.available_catalysts == ("SEC-123",)
    assert result.entry_timing == "UNVERIFIED"


def test_cannot_observe_quote_or_news_before_publication():
    with pytest.raises(ValueError, match="before its event"):
        EvidenceQuote(T, T - timedelta(seconds=1), D("9"), D("10"), D("100"), D("100"))
    with pytest.raises(ValueError, match="before publication"):
        quote(1, "9", "10", catalyst="bad",
              published=T + timedelta(minutes=2), seen=T)


def test_unqualified_bars_and_missing_exit_quote_do_not_invent_opportunity():
    result = review_completed_trade(trade(), [
        quote(1, "9", "9.1"), quote(7, "12", "12.1", depth="5"),
    ])
    assert result.earlier_executable_ask is None
    assert result.best_prior_exit_bid is None
    assert result.captured_observed_upside_percent is None


def test_unsorted_evidence_and_invalid_fills_rejected():
    with pytest.raises(ValueError, match="chronological"):
        review_completed_trade(trade(), [quote(4, "10", "10.1"),
                                         quote(2, "9", "9.1")])
    with pytest.raises(ValueError, match="valid filled"):
        CompletedTrade("bad", "XYZ", T, T + timedelta(minutes=1),
                       D("NaN"), D("10"), D("100"))


def test_end_of_session_rollup_uses_actual_pnl_and_requires_missed_coverage():
    winner = review_completed_trade(trade(), [
        quote(1, "9.9", "10", eligible=True, signals=("VOLUME",)),
    ])
    loser_trade = CompletedTrade("paper-2", "XYZ", T + timedelta(minutes=3),
                                T + timedelta(minutes=12), D("10.50"),
                                D("10.25"), D("100"))
    loser = review_completed_trade(loser_trade, ())
    summary = summarize_session((winner, loser))
    assert summary.completed_trades == 2
    assert (summary.winners, summary.losers, summary.flat) == (1, 1, 0)
    assert summary.realized_pnl == D("25")
    assert summary.late_entry_candidates == 1
    assert summary.unverifiable_entry_timing == 1
    assert summary.missed_opportunity_coverage == "MISSING_MISSED_OPPORTUNITY_EVIDENCE"
    assert not summary.promotion_authorized
    with pytest.raises(ValueError, match="duplicate"):
        summarize_session((winner, winner))
