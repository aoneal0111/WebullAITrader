"""PAPER-only bridge from research opportunities to Warrior's existing seam."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from app.live_scanner.session import scanner_session
from app.market.calendar import EASTERN
from app.opportunity_discovery import (
    CompletedBar, DiscoveryContext, FeatureCapabilities,
    MultiStrategyDiscoveryEngine, MultiStrategyExecutionAdapter,
    TaxonomyEpisodeRecovery,
)
from app.performance_diagnostics import performance_diagnostics
from app.trade_intelligence.competition_capture import freeze_adapted_plan


class TaxonomyPaperExecutionBridge:
    """Adapt bounded research output without owning authorization or orders."""

    def __init__(self, adapter: MultiStrategyExecutionAdapter | None = None,
                 *, recovery: tuple[TaxonomyEpisodeRecovery, ...] = ()) -> None:
        self.adapter = adapter or MultiStrategyExecutionAdapter()
        self.discovery = MultiStrategyDiscoveryEngine()
        self.discovery._taxonomy_episodes.restore(recovery)

    def select_paper_candidate(self, value, candidate, stale_after, *, position_observer=None):
        """Select implemented geometry, without claiming an order or cached quote.

        Rule completion uses the native 90/65 triggered/forming score scale.
        This is a setup score, never an estimated win probability. Selection
        does not consume the episode: account, Grok or quote waits can retry
        the same structural opportunity through the canonical order lifecycle.
        """
        from app.opportunity_discovery import DetectionState, normalize_detections
        context, premarket = _discovery_context(value)
        _record_premarket_context(value, premarket)
        batch = self.discovery.observe(context)
        # Share the same point-in-time discovery pass. Observation failures
        # must never change the existing candidate selection.
        if position_observer is not None:
            try:
                position_observer(batch, context)
            except Exception:
                pass
        # Re-evaluate only current detections; a previous DETECTED membership
        # retained for research overlap history must never authorize a new buy.
        current = normalize_detections(tuple(item for item in batch.lifecycle_detections
            if item.state in {DetectionState.DETECTED, DetectionState.TRIGGER_ARMED,
                              DetectionState.STRENGTHENING}))
        for opportunity in current:
            scores = {item.strategy_id: Decimal('90') if item.state is DetectionState.DETECTED
                      else Decimal('65') for item in opportunity.memberships}
            result = self.adapter.adapt(opportunity, strategy_scores=scores,
                observed_at=value.evaluation_timestamp or value.observation.timestamp,
                freshness_max_age=timedelta(seconds=float(stale_after)),
                freshness_authority=value.quote_provenance,
                spread_percent=candidate.spread_percent, dollar_volume=candidate.dollar_volume,
                claim_identity=False)
            if result.candidate is not None and result.candidate.formation_state is DetectionState.DETECTED:
                setup = result.candidate.as_warrior_setup()
                performance_diagnostics.record_strategy_selection(symbol=candidate.symbol,
                    strategies_evaluated=tuple(item.strategy_id for item in opportunity.memberships),
                    selected_execution_strategy=setup.taxonomy_strategy_id,
                    composition_outcome='CANONICAL_PAPER_CANDIDATE',
                    execution_identity=result.candidate.execution_identity)
                return replace(candidate, setup=setup)
        return candidate

    def select_competing_candidate(self, value, candidate, stale_after, *, runtime, completed):
        """Compare all *current* triggered taxonomy members and the native setup.

        No episode is claimed and no order authority is acquired here. A
        rejected candidate cannot displace a usable candidate merely because
        it was encountered first. Canonical execution checks still run once
        for the chosen candidate, including renewed quote generation checks.
        """
        from app.opportunity_discovery import DetectionState, normalize_detections
        from app.strategies.warrior_momentum.adaptive_exit import adapt_initial_stop
        from app.momentum_scanner.models import ExecutionQuality
        from app.strategies.warrior_momentum.strategy_competition import compare_geometry

        context, premarket = _discovery_context(value)
        _record_premarket_context(value, premarket)
        batch = self.discovery.observe(context)
        current = normalize_detections(tuple(item for item in batch.lifecycle_detections
            if item.state is DetectionState.DETECTED))
        proposals = [candidate]
        for opportunity in current:
            for item in opportunity.memberships:
                # A single-member view preserves the same structural episode
                # identity, but prevents the adapter's tie priority from hiding
                # the geometry of another currently triggered member.
                single = replace(opportunity, memberships=(item,), primary_strategy_id=item.strategy_id)
                result = self.adapter.adapt(single, strategy_scores={item.strategy_id: Decimal("90")},
                    observed_at=value.evaluation_timestamp or value.observation.timestamp,
                    freshness_max_age=timedelta(seconds=float(stale_after)),
                    freshness_authority=value.quote_provenance,
                    spread_percent=candidate.spread_percent, dollar_volume=candidate.dollar_volume,
                    claim_identity=False)
                if result.candidate is None or result.candidate.formation_state is not DetectionState.DETECTED:
                    continue
                setup = replace(result.candidate.as_warrior_setup(),
                    taxonomy_strategy_memberships=tuple(m.strategy_id for m in opportunity.memberships))
                proposals.append(replace(candidate, setup=setup))
                if len(proposals) > 64:
                    raise ValueError("STRATEGY_COMPETITION_PROPOSAL_BOUND")

        # Every alternative starts from an isolated snapshot of the rolling
        # adaptive history. No comparison counts as another market observation.
        ranked = []
        evaluations = []
        technically_ready = []
        obs = value.observation
        for index, proposal in enumerate(proposals):
            setup = proposal.setup
            if setup is None:
                continue
            family = setup.taxonomy_strategy_id or setup.setup_type.value
            preview = runtime.fork_entry_preview(proposal)
            strict_ready = preview.entry_signal(proposal) is not None
            signal = preview.technical_entry_signal(proposal)
            evaluation = dict(strategy=family, source="NATIVE" if index == 0 else "TAXONOMY",
                              structural_trigger=setup.trigger, structural_stop=setup.stop_price,
                              technical_signal=signal is not None, selected=False)
            evaluations.append(evaluation)
            if signal is None:
                evaluation["reasons"] = ("TECHNICAL_SIGNAL_UNAVAILABLE",)
                continue
            technically_ready.append((index, proposal, evaluation))
            plan = adapt_initial_stop(signal, completed, spread_percent=proposal.spread_percent,
                config=runtime.config.trade_management,
                maximum_risk_per_share=runtime.config.entry.maximum_risk_per_share)
            comparison = compare_geometry(bid=obs.bid, ask=obs.ask,
                trigger=plan.structural_entry_trigger or plan.entry_trigger, stop=plan.stop_price,
                targets=plan.target_levels,
                maximum_displacement_percent=preview.execution_displacement_percent(proposal),
                minimum_first_r=runtime.config.entry.minimum_remaining_first_target_r,
                minimum_final_r=runtime.config.entry.minimum_remaining_final_target_r)
            reasons = list(comparison.reasons)
            if proposal.execution_quality in {ExecutionQuality.POOR, ExecutionQuality.TEMPORARILY_BLOCKED}:
                reasons.append("EXECUTION_QUALITY_WAIT")
            evaluation.update(strict_ready=strict_ready, first_target_r=comparison.first_target_r,
                final_target_r=comparison.final_target_r, displacement_percent=comparison.displacement_percent,
                reasons=tuple(reasons),
                adapted_plan=freeze_adapted_plan(plan))
            if comparison.eligible and not reasons:
                # Prefer an immediately strict-ready proposal, then risk-adjusted
                # remaining reward. A native tie retains its identity.
                ranked.append((comparison.ranking_key(strict_ready=strict_ready,setup_score=plan.setup_score),
                               -index, proposal, evaluation))

        selected = candidate
        winner = None
        if ranked:
            _, _, selected, winner = max(ranked, key=lambda item: (item[0],item[1]))
        elif technically_ready:
            # Preserve a valid technical generation for quote/reward repair;
            # this fallback is NOT an execution-ready claim.
            _, selected, winner = technically_ready[0]
        if winner is not None:
            winner["selected"] = True
        evidence = dict(policy="CONTROLLED_PAPER_GEOMETRY_COMPETITION_V1",
            winner=None if winner is None else winner["strategy"],
            result="GEOMETRY_RANKED" if ranked else "TECHNICAL_FALLBACK" if winner else "NO_TECHNICAL_CANDIDATE",
            bid=obs.bid, ask=obs.ask, candidates=tuple(evaluations),
            authority="OBSERVATION_ONLY")
        performance_diagnostics.record_strategy_selection(symbol=candidate.symbol,
            strategies_evaluated=tuple(item["strategy"] for item in evaluations),
            selected_execution_strategy=evidence["winner"],
            composition_outcome=evidence["result"],
            selection_scoring="REMAINING_REWARD_GEOMETRY_NOT_WIN_PROBABILITY",
            strategy_evaluations=tuple(evaluations))
        return selected, evidence

    def evaluate(self, value, legacy_candidate, legacy_signal, stale, runtime, stale_after):
        if stale:
            return None, None
        try:
            context, premarket = _discovery_context(value)
            _record_premarket_context(value, premarket)
            batch = self.discovery.observe(context)
            for opportunity in batch.opportunities:
                result = self.adapter.adapt(
                    opportunity,
                    strategy_scores={
                        item.strategy_id: Decimal("0")
                        for item in opportunity.memberships
                    },
                    observed_at=(
                        value.evaluation_timestamp or value.observation.timestamp
                    ),
                    freshness_max_age=timedelta(seconds=float(stale_after)),
                    freshness_authority=value.quote_provenance,
                    spread_percent=legacy_candidate.spread_percent,
                    dollar_volume=legacy_candidate.dollar_volume,
                    setup_quality=(
                        None if legacy_candidate.setup is None
                        else legacy_candidate.setup.score
                    ),
                )
                if result.candidate is None:
                    continue
                try:
                    setup = result.candidate.as_warrior_setup()
                except (TypeError, ValueError):
                    _record_failure(legacy_candidate.symbol, "MISSING_WARRIOR_PROJECTION")
                    continue
                assessed, signal = runtime.assess_entry(
                    replace(legacy_candidate, setup=setup)
                )
                if signal is None:
                    continue
                performance_diagnostics.record_strategy_selection(
                    symbol=legacy_candidate.symbol,
                    strategies_evaluated=tuple(
                        item.strategy_id for item in opportunity.memberships
                    ),
                    strategy_memberships=result.candidate.strategy_memberships,
                    selected_execution_strategy=result.candidate.selected_execution_strategy,
                    opportunity_anchor=result.candidate.opportunity_anchor,
                    execution_identity=result.candidate.execution_identity,
                    composition_outcome=(
                        "SAME_OPPORTUNITY_DEDUPED"
                        if legacy_signal is not None else "TAXONOMY_SELECTED"
                    ),
                    arbitration_winner=(
                        "LEGACY_WARRIOR"
                        if legacy_signal is not None
                        else result.candidate.selected_execution_strategy
                    ),
                    suppressed_candidate=(
                        None if legacy_signal is None else legacy_signal.setup_type.value
                    ),
                    selection_scoring="NEUTRAL_NO_MEMBERSHIP_QUALITY",
                )
                if legacy_signal is not None:
                    return None, None
                return assessed, signal
        except Exception:
            _record_failure(legacy_candidate.symbol, "ADAPTER_EXCEPTION_FAIL_CLOSED")
        return None, None


def _discovery_context(value):
    observation = value.observation
    cutoff = value.evaluation_timestamp or observation.timestamp
    session_date = cutoff.astimezone(EASTERN).date()
    classified = []
    for bar in value.bars:
        if bar.symbol.strip().upper() != observation.symbol.strip().upper():
            continue
        completed_at = bar.timestamp + timedelta(minutes=1)
        if completed_at > cutoff or bar.timestamp.astimezone(EASTERN).date() != session_date:
            continue
        session = scanner_session(bar.timestamp).value
        if session not in {"PREMARKET", "REGULAR"}:
            continue
        classified.append(CompletedBar(
            bar.symbol.strip().upper(), completed_at, bar.open, bar.high,
            bar.low, bar.close, bar.volume, session,
        ))
    classified.sort(key=lambda item: item.completed_at)
    premarket = tuple(item for item in classified if item.session == "PREMARKET")
    regular = tuple(item for item in classified if item.session == "REGULAR")
    # The discovery contract is bounded. Preserve the complete premarket set
    # when it fits; otherwise fail premarket capability closed rather than
    # deriving a reference from a silently truncated session.
    premarket_complete = len(premarket) <= 64
    if premarket_complete:
        remaining = 64 - len(premarket)
        bars = premarket + (regular[-remaining:] if remaining else ())
        bars = tuple(sorted(bars, key=lambda item: item.completed_at))
    else:
        bars = regular[-64:]
    regular_bars = tuple(bar for bar in bars if bar.session.upper() == "REGULAR")
    previous_close = observation.previous_close
    context = DiscoveryContext(
        symbol=observation.symbol,
        session_date=session_date,
        session=value.session,
        decision_cutoff=cutoff,
        completed_bars=bars,
        capabilities=FeatureCapabilities(
            completed_bars=bool(bars), impulse_history=bool(bars),
            pullback_history=bool(bars), session_hod=bool(bars),
            opening_range=len(regular_bars) >= 5,
            premarket_history=premarket_complete and bool(premarket),
            prior_close=previous_close is not None,
        ),
        prior_close=previous_close,
        percentage_change=(
            None if previous_close <= Decimal("0") else
            observation.price / previous_close * Decimal("100") - Decimal("100")
        ),
        relative_volume=(
            None if observation.average_30_day_volume <= Decimal("0") else
            observation.current_volume / observation.average_30_day_volume
        ),
        dollar_volume=observation.price * observation.current_volume,
        spread_percent=(
            None if observation.bid is None or observation.ask is None or observation.price <= Decimal("0") else
            (observation.ask - observation.bid) / observation.price * Decimal("100")
        ),
        float_shares=observation.float_shares,
    )
    state = (
        "PREMARKET_CONTEXT_UNAVAILABLE" if not premarket
        else "PREMARKET_CONTEXT_AVAILABLE" if premarket_complete
        else "PREMARKET_HISTORY_INSUFFICIENT"
    )
    return context, {
        "state": state,
        "bar_count": len(premarket),
        "earliest": None if not premarket else premarket[0].completed_at,
        "latest": None if not premarket else premarket[-1].completed_at,
        "decision_cutoff": cutoff,
    }


def _record_premarket_context(value, premarket: dict[str, object]) -> None:
    performance_diagnostics.record_strategy_selection(
        symbol=value.observation.symbol,
        premarket_context_state=premarket["state"],
        premarket_bar_count=premarket["bar_count"],
        premarket_earliest=premarket["earliest"],
        premarket_latest=premarket["latest"],
        premarket_decision_cutoff=premarket["decision_cutoff"],
        premarket_high_available=(
            premarket["state"] == "PREMARKET_CONTEXT_AVAILABLE"
            and int(premarket["bar_count"]) >= 1
        ),
        premarket_consolidation_available=(
            premarket["state"] == "PREMARKET_CONTEXT_AVAILABLE"
            and int(premarket["bar_count"]) >= 5
        ),
    )


def _record_failure(symbol: str, reason: str) -> None:
    performance_diagnostics.record_strategy_selection(
        symbol=symbol,
        composition_outcome="NO_EXECUTION_VALID_TAXONOMY_CANDIDATE",
        adapter_rejection_reason=reason,
    )


__all__ = ["TaxonomyPaperExecutionBridge"]
