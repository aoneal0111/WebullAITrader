"""Grok post-trade analysis is an optional, non-authoritative report enrichment.

Only call this from an isolated completed-session research batch, never from
Atlas startup, native market handling, entries, exits, or shutdown. No
provider, broker, network, file I/O, thread or timer dependency in this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping


@dataclass(frozen=True, slots=True)
class GrokResearchOutcome:
    status: str
    model_verified: bool
    trading_affected: bool
    orders_authorized: int
    strategy_changes_authorized: int
    research: Mapping[str, object] | None = None
    reason: str | None = None


def optional_grok_research(
    report: Mapping[str, object],
    *,
    enabled: bool,
    provider_verified: bool,
    analyze: Callable[[Mapping[str, object]], Mapping[str, object]] | None = None,
) -> GrokResearchOutcome:
    """Fail open for research availability, never for trading or STOP safety.

    The caller owns provider verification and timeout isolation in a separate
    post-session process. This function only turns a pre-verified, explicit
    analyst capability into optional output. Provider failure is categorized
    without propagating into native Atlas. It cannot authorize an order or a
    strategy mutation.
    """
    if not isinstance(report, Mapping) or report.get("research_only") is not True:
        raise ValueError("verified research-only session report required")
    if report.get("promotion_authorized") is not False:
        raise ValueError("research may not carry promotion authority")
    if type(enabled) is not bool or type(provider_verified) is not bool:
        raise ValueError("explicit research configuration required")
    if not enabled:
        return GrokResearchOutcome("DISABLED", False, False, 0, 0)
    if not provider_verified or analyze is None:
        return GrokResearchOutcome("UNAVAILABLE", False, False, 0, 0,
                                   reason="MODEL_NOT_VERIFIED")
    try:
        result = analyze(report)
        if not isinstance(result, Mapping):
            raise ValueError("RESEARCH_OUTPUT_INVALID")
        # A model response may only contain bounded narrative and hypotheses.
        # Ignore arbitrary provider fields (including any attempted orders,
        # thresholds, or runtime configuration). No response is executable.
        narrative = result.get("narrative")
        hypotheses = result.get("hypotheses", ())
        if not isinstance(narrative, str) or len(narrative) > 4000:
            raise ValueError("RESEARCH_OUTPUT_INVALID")
        if (not isinstance(hypotheses, (tuple, list)) or len(hypotheses) > 12
                or any(not isinstance(x, str) or len(x) > 350
                       for x in hypotheses)):
            raise ValueError("RESEARCH_OUTPUT_INVALID")
        return GrokResearchOutcome(
            "ANALYZED", True, False, 0, 0,
            research={"narrative": narrative, "hypotheses": tuple(hypotheses)},
        )
    except Exception:
        # No arbitrary provider exceptions or payloads cross into the
        # desktop/trading system or into the generated research record.
        return GrokResearchOutcome(
            "UNAVAILABLE", True, False, 0, 0,
            reason="RESEARCH_ANALYSIS_FAILED",
        )
