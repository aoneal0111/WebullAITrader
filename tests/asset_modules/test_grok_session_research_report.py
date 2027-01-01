from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from app.asset_modules.grok_trade_research import (
    CompletedTrade, EvidenceQuote, review_completed_trade,
)
from app.asset_modules.grok_missed_opportunity_research import (
    MissedOpportunity, review_missed_opportunity,
)
from app.asset_modules.grok_session_research_report import build_session_research_report


T = datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)
HASH = "a" * 64


def prepared():
    trade = CompletedTrade("fill-1", "XYZ", T + timedelta(minutes=3),
                           T + timedelta(minutes=9), D("10.5"), D("11"), D("10"))
    quote = EvidenceQuote(T + timedelta(minutes=1), T + timedelta(minutes=1),
                          D("9.9"), D("10"), D("100"), D("100"),
                          qualified_entry=True, signal_codes=("VWAP",))
    review = review_completed_trade(trade, (quote,))
    miss = MissedOpportunity("miss-1", "XYZ", "WARRIOR", T,
                             T + timedelta(minutes=2), "SETUP_NOT_TRIGGERED", D("10"))
    missed = review_missed_opportunity(miss, (quote,),
                                       hindsight_until=T + timedelta(minutes=10))
    return review, missed


def test_eod_report_separates_actual_and_illustrative_and_is_deterministic():
    trade, missed = prepared()
    first = build_session_research_report(date(2026, 12, 17), [trade], [missed],
                                          evidence_manifest_sha256=HASH,
                                          journal_verified=True,
                                          missed_opportunity_inventory_complete=True)
    second = build_session_research_report(date(2026, 12, 17), [trade], [missed],
                                           evidence_manifest_sha256=HASH,
                                           journal_verified=True,
                                           missed_opportunity_inventory_complete=True)
    assert first == second
    assert first["actual"]["realized_pnl"] == "5.0"
    assert first["missed_opportunities"]["reviewed"] == 1
    assert first["trades"][0]["illustrative_entry_improvement"] == "5.0"
    assert first["evidence_complete"] is True
    assert first["research_only"] and not first["promotion_authorized"]
    assert not first["grok_trading_authority"]
    assert first["trading_commands_generated"] == 0
    assert len(first["report_sha256"]) == 64


def test_incomplete_journal_does_not_claim_complete_research():
    trade, missed = prepared()
    result = build_session_research_report(
        date(2026, 12, 17), [trade], [missed],
        evidence_manifest_sha256=HASH, journal_verified=False)
    assert result["journal_verified"] is False
    assert result["evidence_complete"] is False
    result = build_session_research_report(
        date(2026, 12, 17), [trade], [],
        evidence_manifest_sha256=HASH, journal_verified=True)
    assert result["evidence_complete"] is False
    assert result["missed_opportunities"]["reviewed"] == 0


def test_invalid_source_provenance_and_duplicate_reviews_are_rejected():
    trade, missed = prepared()
    with pytest.raises(ValueError, match="manifest"):
        build_session_research_report(date(2026, 12, 17), [trade], [missed],
                                      evidence_manifest_sha256="not-a-hash",
                                      journal_verified=True)
    with pytest.raises(ValueError, match="duplicate"):
        build_session_research_report(date(2026, 12, 17), [trade, trade], [missed],
                                      evidence_manifest_sha256=HASH, journal_verified=True)
