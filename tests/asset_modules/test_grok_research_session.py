"""Session research must survive every optional Grok availability state."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from app.asset_modules.grok_trade_research import (
    CompletedTrade, EvidenceQuote, review_completed_trade,
)
from app.asset_modules.grok_missed_opportunity_research import (
    MissedOpportunity, review_missed_opportunity,
)
from app.asset_modules.grok_research_session import assemble_post_session_research


T = datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)
HASH = "a" * 64


def reviews():
    q = EvidenceQuote(
        T + timedelta(minutes=1), T + timedelta(minutes=1),
        D("9.9"), D("10.0"), D("100"), D("100"),
        qualified_entry=True, signal_codes=("VWAP",),
    )
    completed = review_completed_trade(
        CompletedTrade(
            "paper-1", "XYZ", T + timedelta(minutes=3),
            T + timedelta(minutes=8), D("10.5"), D("11"), D("10"),
        ), [q],
    )
    missed = review_missed_opportunity(
        MissedOpportunity(
            "miss-1", "XYZ", "WARRIOR", T,
            T + timedelta(minutes=2), "SETUP_NOT_TRIGGERED", D("10"),
        ), [q], hindsight_until=T + timedelta(minutes=9),
    )
    return completed, missed


def run(*, grok_enabled=False, grok_verified=False, grok_analyze=None,
        journal_verified=True, inventory_complete=True):
    trade, missed = reviews()
    return assemble_post_session_research(
        date(2026, 12, 17), [trade], [missed],
        evidence_manifest_sha256=HASH,
        journal_verified=journal_verified,
        missed_opportunity_inventory_complete=inventory_complete,
        grok_enabled=grok_enabled, grok_verified=grok_verified,
        grok_analyze=grok_analyze,
    )


def test_unverified_grok_cannot_change_atlas_deterministic_result():
    baseline = run()
    calls = []
    unverified = run(
        grok_enabled=True, grok_verified=False,
        grok_analyze=lambda report: calls.append(report) or {},
    )
    assert calls == []
    assert unverified.grok.status == "UNAVAILABLE"
    assert unverified.grok.reason == "MODEL_NOT_VERIFIED"
    assert unverified.deterministic_report == baseline.deterministic_report
    assert not unverified.native_trading_affected
    assert not unverified.strategies_changed
    assert unverified.orders_issued == 0


def test_provider_timeout_or_rejection_never_blocks_report():
    baseline = run()
    def timed_out(_):
        raise TimeoutError("unverified provider response")
    failed = run(
        grok_enabled=True, grok_verified=True, grok_analyze=timed_out,
    )
    assert failed.grok.status == "UNAVAILABLE"
    assert failed.grok.reason == "RESEARCH_ANALYSIS_FAILED"
    assert failed.deterministic_report == baseline.deterministic_report
    assert failed.deterministic_report["actual"]["realized_pnl"] == "5.0"
    assert failed.orders_issued == 0


def test_verified_model_only_adds_non_executable_research():
    baseline = run()
    good = run(
        grok_enabled=True, grok_verified=True,
        grok_analyze=lambda _: {
            "narrative": "Earlier quote may have supported a smaller entry",
            "hypotheses": ["Test a VWAP entry in walk-forward replay"],
            "order": {"side": "BUY", "quantity": 1000},
            "auto_promote": True,
        },
    )
    assert good.grok.status == "ANALYZED"
    assert set(good.grok.research) == {"narrative", "hypotheses"}
    assert good.deterministic_report == baseline.deterministic_report
    assert good.orders_issued == 0
    assert not good.strategies_changed


def test_incomplete_evidence_skips_even_verified_grok():
    called = []
    for kwargs in (
        {"journal_verified": False},
        {"inventory_complete": False},
    ):
        incomplete = run(
            grok_enabled=True, grok_verified=True,
            grok_analyze=lambda _: called.append(True) or {},
            **kwargs,
        )
        assert incomplete.deterministic_report["evidence_complete"] is False
        assert incomplete.grok.reason == "EVIDENCE_INCOMPLETE"
        assert incomplete.grok.status == "UNAVAILABLE"
        assert incomplete.orders_issued == 0
    assert called == []
