"""Research position evidence never changes the entry identity or native stop."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

from app.strategies.warrior_momentum.position_strategy_review import build_position_strategy_snapshot

T0 = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)


def detection(strategy="OTHER", state="DETECTED", anchor="new", cutoff=T0, **changes):
    values = dict(strategy_id=strategy, strategy_version="v1", state=NS(value=state),
        opportunity_anchor=anchor, detector_episode_id="episode-"+anchor,
        symbol="TEST", decision_cutoff=cutoff, trigger_level=D("10.10"),
        structural_stop=D("10.00"), reason_codes=(), missing_features=())
    values.update(changes)
    return NS(**values)


def snapshot(raw=(), current=(), **changes):
    args = dict(symbol="TEST", lifecycle_id="original", cutoff=T0,
        signal=NS(timestamp=T0-timedelta(seconds=10), taxonomy_strategy_id="ENTRY",
                  taxonomy_opportunity_anchor="entry", setup_type=NS(value="NATIVE")),
        entry_price=D("10.00"), remaining=10, current_stop=D("9.90"), native_setup=None,
        exit_evidence=NS(best_bid=D("10.20"), best_ask=D("10.21"), evaluated_at=T0, quote_fresh=True),
        batch=NS(detections=raw, lifecycle_detections=current))
    args.update(changes)
    return build_position_strategy_snapshot(**args)


def test_alternatives_preserve_owner_and_existing_stop():
    good=detection()
    unavailable=detection("MISSING",state="UNAVAILABLE",missing_features=("depth",))
    result=snapshot(raw=(good,unavailable),current=(good,))
    assert result["authority"]=="OBSERVATION_ONLY"
    assert result["entry_family"]=="ENTRY" and result["entry_anchor"]=="entry"
    assert result["lifecycle_id"]=="original" and result["existing_stop"]==D("9.90")
    assert result["confirmed_quantity"]==10
    assert result["finding"]=="TIGHTER_STRUCTURE_OBSERVED"
    assert result["tighter_structure_families"]==("OTHER",)
    assert len(result["detector_coverage"])==2
    assert result["research_trail_proposal"]["reference"]=="10.00"
    assert result["research_trail_proposal"]["authority"]=="OBSERVATION_ONLY"


def test_absence_and_different_episode_cannot_invalidate_original():
    wrong=detection("ENTRY","INVALIDATED","different")
    original=detection("ENTRY","INVALIDATED","entry")
    assert not snapshot(current=(wrong,))["original_invalidation_observed"]
    assert not snapshot(raw=(original,))["original_invalidation_observed"]
    result=snapshot(current=(original,))
    assert result["original_invalidation_observed"]
    assert result["finding"]=="ORIGINAL_STRUCTURE_INVALIDATED"


def test_future_other_symbol_or_raw_only_detection_cannot_support_position():
    raw=detection()
    future=detection(cutoff=T0+timedelta(seconds=1))
    other=detection(symbol="OTHER")
    result=snapshot(raw=(raw,),current=(future,other))
    assert result["supportive_families"]==()
    assert result["current_structures"]==()
    assert result["finding"]=="NO_CURRENT_CONTINUATION_EVIDENCE"


def test_quote_staleness_and_existing_stop_take_precedence():
    good=detection()
    stale=NS(best_bid=D("10.20"),best_ask=D("10.21"),evaluated_at=T0-timedelta(seconds=1),quote_fresh=True)
    result=snapshot(current=(good,),exit_evidence=stale)
    assert not result["quote_fresh"] and result["supportive_families"]==()
    assert result["finding"]=="FRESH_EXECUTABLE_QUOTE_UNAVAILABLE"
    low=NS(best_bid=D("9.90"),best_ask=D("9.91"),evaluated_at=T0,quote_fresh=True)
    assert snapshot(current=(good,),exit_evidence=low)["finding"]=="BID_AT_OR_BELOW_EXISTING_STOP"


def test_structures_not_above_existing_stop_never_suggest_a_tighter_reference():
    weak=detection(structural_stop=D("9.80"))
    result=snapshot(current=(weak,))
    assert result["supportive_families"]==("OTHER",)
    assert result["tighter_structure_families"]==()
    assert result["existing_stop"]==D("9.90")


def test_runtime_requires_current_confirmed_quantity_and_samples_once_per_interval():
    from app.strategies.warrior_momentum.forward_runtime import WarriorForwardCaptureService
    from tests.warrior_momentum.test_forward_capture import point
    from app.strategies.warrior_momentum.runtime import WarriorMomentumRuntime
    from app.trade_intelligence.taxonomy_paper_bridge import _discovery_context
    from app.opportunity_discovery import MultiStrategyDiscoveryEngine
    v=point()
    runtime=WarriorMomentumRuntime()
    candidate=runtime.discover(v.observation,v.bars,session=v.session)
    context,_=_discovery_context(v)
    cutoff=context.decision_cutoff
    signal=NS(timestamp=cutoff-timedelta(seconds=10), lifecycle_id="confirmed",
        taxonomy_strategy_id=None, taxonomy_opportunity_anchor=None,
        setup_type=NS(value="NATIVE"))
    symbol=v.observation.symbol
    state=NS(authoritative_position_seen=False,remaining=10,signal=signal,entry_price=D("10"),
        stop=D("9"),latest_exit_evidence=None,position_strategy_observed_at=None)
    service=NS(_paper={symbol:state},_paper_position_quantity_source=lambda _:10)
    batch=MultiStrategyDiscoveryEngine().observe(context)
    observe=WarriorForwardCaptureService._position_strategy_snapshot
    assert observe(service,symbol,candidate,batch,cutoff) is None
    state.authoritative_position_seen=True
    service._paper_position_quantity_source=lambda _:0
    assert observe(service,symbol,candidate,batch,cutoff) is None
    state.position_strategy_observed_at=None
    service._paper_position_quantity_source=lambda _:10
    result=observe(service,symbol,candidate,batch,cutoff)
    assert result["confirmed_quantity"]==10
    assert result["authority"]=="OBSERVATION_ONLY"
    assert state.stop==D("9")
    assert observe(service,symbol,candidate,batch,cutoff) is None


def test_position_observer_shares_discovery_and_cannot_block_entry_projection():
    from tests.warrior_momentum.test_forward_capture import point
    from app.strategies.warrior_momentum.runtime import WarriorMomentumRuntime
    from app.trade_intelligence.taxonomy_paper_bridge import TaxonomyPaperExecutionBridge, _discovery_context
    from app.opportunity_discovery import MultiStrategyDiscoveryEngine
    v=point()
    candidate=WarriorMomentumRuntime().discover(v.observation,v.bars,session=v.session)
    context,_=_discovery_context(v)
    batch=MultiStrategyDiscoveryEngine().observe(context)
    bridge=TaxonomyPaperExecutionBridge()
    calls=[]
    observed=[]
    def discover(value):
        calls.append(value)
        return batch
    bridge.discovery=NS(observe=discover)
    expected=bridge.select_paper_candidate(v,candidate,5)
    calls.clear()
    def observe(value,ctx):
        observed.append((value,ctx))
        raise RuntimeError("research failure")
    actual=bridge.select_paper_candidate(v,candidate,5,position_observer=observe)
    assert actual==expected
    assert len(calls)==1 and observed[0][0] is batch
    assert bridge.adapter._seen_identities=={}
