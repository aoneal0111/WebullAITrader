"""Read-only, point-in-time strategy evidence for a confirmed PAPER position.

This module has no order, risk, or gateway capability. Geometry is a research
observation, not a predicted return, permission, or replacement stop.
"""
from __future__ import annotations

from decimal import Decimal


def _positive(price):
    return isinstance(price, Decimal) and price.is_finite() and price > 0


def build_position_strategy_snapshot(*, symbol, lifecycle_id, signal, entry_price,
        remaining, current_stop, cutoff, exit_evidence, native_setup, batch):
    """Record current detector coverage and lifecycle-filtered structures.

    Absence of a detection never means the original thesis was invalidated.
    An invalidation must identify the original taxonomy family AND anchor.
    Raw detector rows are diagnostic; only current lifecycle-filtered rows
    can provide continuation or tighter-structure evidence.
    """
    if remaining <= 0 or not lifecycle_id or cutoff < signal.timestamp:
        raise ValueError("confirmed position identity and cutoff required")
    entry_family = signal.taxonomy_strategy_id or signal.setup_type.value
    entry_anchor = signal.taxonomy_opportunity_anchor
    def current(item):
        return item.symbol.strip().upper() == symbol and item.decision_cutoff == cutoff

    raw = [item for item in batch.detections if current(item)]
    filtered = [item for item in batch.lifecycle_detections if current(item)]
    if len(raw) > 64 or len(filtered) > 64:
        raise ValueError("position strategy evidence bound")
    bid = exit_evidence.best_bid if exit_evidence is not None else None
    ask = exit_evidence.best_ask if exit_evidence is not None else None
    fresh = bool(exit_evidence is not None and exit_evidence.evaluated_at == cutoff
                 and exit_evidence.quote_fresh and _positive(bid) and _positive(ask)
                 and bid <= ask)
    structures = []
    invalidated = False
    tighter = []
    supportive = []
    for item in filtered:
        state = item.state.value
        original = bool(entry_anchor and item.strategy_id == entry_family
                        and item.opportunity_anchor == entry_anchor)
        invalidated = invalidated or (original and state == "INVALIDATED")
        valid_geometry = (_positive(item.structural_stop) and _positive(item.trigger_level)
                          and item.structural_stop < item.trigger_level)
        supported = bool(fresh and state in {"DETECTED", "STRENGTHENING"}
                         and valid_geometry and bid >= item.trigger_level)
        tighter_structure = bool(supported and _positive(current_stop)
                                 and current_stop < item.structural_stop < bid)
        if supported:
            supportive.append(item.strategy_id)
        if tighter_structure:
            tighter.append(item.strategy_id)
        structures.append(dict(strategy=item.strategy_id, version=item.strategy_version,
            state=state, anchor=item.opportunity_anchor, episode=item.detector_episode_id,
            trigger=item.trigger_level, structural_stop=item.structural_stop,
            original_entry_structure=original, bid_confirmed=supported,
            tighter_structure_observed=tighter_structure, reasons=item.reason_codes))
    if not fresh:
        finding = "FRESH_EXECUTABLE_QUOTE_UNAVAILABLE"
    elif _positive(current_stop) and bid <= current_stop:
        finding = "BID_AT_OR_BELOW_EXISTING_STOP"
    elif invalidated:
        finding = "ORIGINAL_STRUCTURE_INVALIDATED"
    elif tighter:
        finding = "TIGHTER_STRUCTURE_OBSERVED"
    elif supportive:
        finding = "CURRENT_CONTINUATION_EVIDENCE"
    else:
        finding = "NO_CURRENT_CONTINUATION_EVIDENCE"
    snapshot = dict(policy="POSITION_STRATEGY_OBSERVATION_V1", authority="OBSERVATION_ONLY",
        lifecycle_id=lifecycle_id, symbol=symbol, cutoff=cutoff,
        entry_family=entry_family, entry_anchor=entry_anchor,
        entry_signal_timestamp=signal.timestamp, confirmed_quantity=remaining,
        average_entry=entry_price, existing_stop=current_stop,
        bid=bid, ask=ask, quote_fresh=fresh, finding=finding,
        detector_coverage=tuple(dict(strategy=item.strategy_id, state=item.state.value,
                                    missing_features=item.missing_features) for item in raw),
        native_setup=None if native_setup is None else dict(
            strategy=native_setup.setup_type.value, state=native_setup.state.value,
            trigger=native_setup.trigger, structural_stop=native_setup.stop_price),
        current_structures=tuple(structures), original_invalidation_observed=invalidated,
        supportive_families=tuple(sorted(set(supportive))),
        tighter_structure_families=tuple(sorted(set(tighter))))
    snapshot["research_trail_proposal"] = select_research_trail_reference(snapshot)
    return snapshot


def _price(value):
    """Accept exact serialized decimal prices and reject missing/non-finite data."""
    if isinstance(value, (str, Decimal, int)) and not isinstance(value, bool):
        try:
            price = Decimal(value)
        except ArithmeticError:
            return None
        if _positive(price):
            return price
    return None


def research_trail_references(snapshot, *, first_only=False):
    """Return sorted contemporaneous eligible gross-profit protection references.

    Compare contemporaneous structures, not historical winners. A reference
    must improve the existing stop, be at or above recorded entry, and leave
    at least one observed spread (or one cent) below the executable bid.
    No quote, order, gateway, or stop mutation is performed here.
    """
    if (snapshot.get("policy") != "POSITION_STRATEGY_OBSERVATION_V1"
            or snapshot.get("authority") != "OBSERVATION_ONLY"
            or snapshot.get("quote_fresh") is not True
            or snapshot.get("finding") != "TIGHTER_STRUCTURE_OBSERVED"
            or snapshot.get("original_invalidation_observed") is not False):
        return ()
    entry, existing, bid, ask = (_price(snapshot.get(key)) for key in
                                 ("average_entry", "existing_stop", "bid", "ask"))
    if any(value is None for value in (entry, existing, bid, ask)) or bid > ask:
        return ()
    buffer = max(Decimal("0.01"), ask-bid)
    rows = snapshot.get("current_structures", ())
    if not isinstance(rows, (list, tuple)) or len(rows) > 64:
        return ()
    eligible = []
    for item in rows:
        if not isinstance(item, dict):
            return ()
        if (item.get("state") not in {"DETECTED", "STRENGTHENING"}
                or item.get("bid_confirmed") is not True
                or item.get("tighter_structure_observed") is not True):
            continue
        stop, trigger = _price(item.get("structural_stop")), _price(item.get("trigger"))
        family, episode = item.get("strategy"), item.get("episode")
        if (stop is None or trigger is None or not isinstance(family, str) or not family
                or not isinstance(episode, str) or not episode
                or not (existing < stop < trigger <= bid)
                or stop < entry or bid-stop < buffer):
            continue
        eligible.append((stop, family, episode))
    if not eligible:
        return ()
    ranked = sorted(eligible, key=lambda item: (-item[0], item[1], item[2]))
    return tuple(dict(policy="FIRST_ELIGIBLE_GROSS_PROTECTION_REFERENCE_V1",
                authority="OBSERVATION_ONLY", strategy=family, episode=episode,
                reference=str(stop), observed_bid=str(bid), observed_ask=str(ask),
                existing_stop=str(existing), average_entry=str(entry),
                minimum_bid_buffer=str(buffer), alternatives=len(eligible))
                for stop, family, episode in (ranked[:1] if first_only else ranked))


def select_research_trail_reference(snapshot):
    """Preserve the original tightest eligible reference selection."""
    candidates = research_trail_references(snapshot, first_only=True)
    return candidates[0] if candidates else None
