"""Post-session research orchestration; Grok is optional enrichment only.

This is a pure, no-I/O assembly step. Run only against frozen source evidence
outside Atlas's trading, startup and shutdown process. No broker/client imports.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Callable, Iterable, Mapping

from .grok_trade_research import ReviewResult
from .grok_missed_opportunity_research import MissedOpportunityReview
from .grok_optional_research import GrokResearchOutcome, optional_grok_research
from .grok_session_research_report import build_session_research_report


@dataclass(frozen=True, slots=True)
class SessionResearchEnvelope:
    deterministic_report: Mapping[str, object]
    grok: GrokResearchOutcome
    native_trading_affected: bool = False
    strategies_changed: bool = False
    orders_issued: int = 0


def assemble_post_session_research(
    session_date: date,
    completed: Iterable[ReviewResult],
    missed: Iterable[MissedOpportunityReview],
    *,
    evidence_manifest_sha256: str,
    journal_verified: bool,
    missed_opportunity_inventory_complete: bool,
    grok_enabled: bool = False,
    grok_verified: bool = False,
    grok_analyze: Callable[[Mapping[str, object]], Mapping[str, object]] | None = None,
) -> SessionResearchEnvelope:
    """Return a deterministic Atlas result independent of provider availability.

    A missing/failed Grok service cannot alter the deterministic report hash.
    Model analysis is not even attempted on unverified/incomplete evidence.
    The optional callback is intended only for a separate, externally
    time-bounded research process, never an Atlas trading thread.
    """
    report = build_session_research_report(
        session_date, completed, missed,
        evidence_manifest_sha256=evidence_manifest_sha256,
        journal_verified=journal_verified,
        missed_opportunity_inventory_complete=missed_opportunity_inventory_complete,
    )
    if not report["evidence_complete"]:
        return SessionResearchEnvelope(
            report, GrokResearchOutcome(
                "UNAVAILABLE" if grok_enabled else "DISABLED",
                False, False, 0, 0,
                reason="EVIDENCE_INCOMPLETE",
            ),
        )
    outcome = optional_grok_research(
        report,
        enabled=grok_enabled,
        provider_verified=grok_verified,
        analyze=grok_analyze,
    )
    return SessionResearchEnvelope(report, outcome)
