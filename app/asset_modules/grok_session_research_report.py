"""Canonical, deterministic post-session research report for Atlas PAPER.

Pure data assembly only: no runtime, provider, broker, file I/O, or strategy
mutation. A separate operator-approved batch job may later persist this output.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from typing import Iterable

from .grok_trade_research import ReviewResult, summarize_session
from .grok_missed_opportunity_research import (
    MissedOpportunityReview, summarize_missed_opportunities,
)


def _decimal(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("finite financial value required")
    return str(value)


def build_session_research_report(
    session_date: date,
    completed: Iterable[ReviewResult],
    missed: Iterable[MissedOpportunityReview],
    *,
    evidence_manifest_sha256: str,
    journal_verified: bool,
    missed_opportunity_inventory_complete: bool = False,
) -> dict[str, object]:
    """Produce one bounded evidence-linked, non-executable report.

    Failing evidence completeness is explicit in the report, not silently
    treated as a fully researched day. Never grant model-driven promotion.
    """
    if type(session_date) is not date:
        raise ValueError("explicit session date required")
    if (not isinstance(evidence_manifest_sha256, str)
            or len(evidence_manifest_sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in evidence_manifest_sha256)):
        raise ValueError("evidence manifest SHA-256 required")
    if type(journal_verified) is not bool or type(missed_opportunity_inventory_complete) is not bool:
        raise ValueError("explicit evidence verification required")
    trades = tuple(completed)
    misses = tuple(missed)
    if len(trades) > 10000 or len(misses) > 10000:
        raise ValueError("bounded session volume required")
    if any(not isinstance(item, ReviewResult) for item in trades):
        raise ValueError("completed trade review type required")
    if any(not isinstance(item, MissedOpportunityReview) for item in misses):
        raise ValueError("missed opportunity review type required")
    summary = summarize_session(trades, missed_opportunities_reviewed=bool(misses))
    missed_summary = summarize_missed_opportunities(misses)
    # Do not include raw provider data, strategy prompts, account identifiers,
    # credentials, or arbitrary free-text metadata in this report.
    trade_rows = tuple(sorted((
        dict(trade_id=item.trade_id, symbol=item.symbol,
             realized_pnl=_decimal(item.realized_pnl),
             entry_timing=item.entry_timing,
             entry_delay_seconds=(
                 _decimal(item.entry_delay_seconds)
                 if item.entry_delay_seconds is not None else None
             ),
             illustrative_entry_improvement=(
                 _decimal(item.illustrative_entry_improvement)
                 if item.illustrative_entry_improvement is not None else None
             ),
             illustrative_exit_improvement=(
                 _decimal(item.illustrative_exit_improvement)
                 if item.illustrative_exit_improvement is not None else None
             ),
             available_catalyst_ids=list(item.available_catalysts))
        for item in trades), key=lambda row: (row["symbol"], row["trade_id"])))
    miss_rows = tuple(sorted((
        dict(opportunity_id=item.opportunity_id, symbol=item.symbol,
             strategy=item.native_strategy, decision_reason=item.decision_reason,
             qualification_state=item.qualification_state,
             illustrative_max_move_per_share=(
                 _decimal(item.illustrative_max_move_per_share)
                 if item.illustrative_max_move_per_share is not None else None
             ),
             available_catalyst_ids=list(item.available_catalysts))
        for item in misses), key=lambda row: (row["symbol"], row["opportunity_id"])))
    report = dict(
        schema="ATLAS_POST_TRADE_RESEARCH_V1",
        session_date=session_date.isoformat(),
        evidence_manifest_sha256=evidence_manifest_sha256,
        journal_verified=journal_verified,
        missed_opportunity_inventory_complete=missed_opportunity_inventory_complete,
        evidence_complete=journal_verified and missed_opportunity_inventory_complete,
        actual=dict(completed_trades=summary.completed_trades,
                    winners=summary.winners, losers=summary.losers, flat=summary.flat,
                    realized_pnl=_decimal(summary.realized_pnl)),
        entry_diagnostics=dict(
            late_entry_candidates=summary.late_entry_candidates,
            timing_unverified=summary.unverifiable_entry_timing),
        missed_opportunities=missed_summary,
        trades=list(trade_rows),
        missed_setups=list(miss_rows),
        limitations=[
            "Illustrative price improvements are hindsight quotes, not executed trades.",
            "Missed setup coverage is incomplete without all scanner decision evidence.",
            "The source manifest must be independently verified for auditability.",
            "Research output cannot authorize strategy changes or trading actions.",
        ],
        research_only=True,
        grok_trading_authority=False,
        trading_commands_generated=0,
        promotion_authorized=False,
    )
    raw = json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False)
    report["report_sha256"] = sha256(raw.encode("utf-8")).hexdigest()
    return report
