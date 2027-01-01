"""Point-in-time geometry ranking has no execution or management authority."""
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from app.strategies.warrior_momentum.strategy_competition import compare_geometry
from app.opportunity_discovery import DetectionState, MultiStrategyDiscoveryEngine
from app.strategies.warrior_momentum.runtime import WarriorMomentumRuntime
from app.strategies.warrior_momentum.configuration import WarriorMomentumConfig
from app.trade_intelligence.taxonomy_paper_bridge import TaxonomyPaperExecutionBridge, _discovery_context
from tests.warrior_momentum.test_forward_capture import point


def geometry(**changes):
    values = dict(bid=D("10.00"), ask=D("10.01"), trigger=D("10.00"),
        stop=D("9.90"), targets=(D("10.10"),D("10.20"),D("10.30")),
        maximum_displacement_percent=D("1.5"),minimum_first_r=D(".5"),minimum_final_r=D("1.5"))
    values.update(changes)
    return compare_geometry(**values)


def test_frozen_reward_geometry_charges_spread_and_rejects_late_entries():
    fresh=geometry()
    assert fresh.eligible
    assert fresh.first_target_r == D(".08")/D(".12")
    late=geometry(trigger=D("9.80"),stop=D("9.70"),targets=(D("9.90"),D("10.00"),D("10.10")))
    assert not late.eligible
    assert set(late.reasons)=={"ENTRY_PRICE_DISPLACED","INSUFFICIENT_REMAINING_REWARD"}
    assert not geometry(bid=D("9.99")).eligible
    assert not geometry(bid=D("9.90")).eligible


@pytest.mark.parametrize("invalid",[
    {"bid":None},{"ask":D("NaN")},{"ask":D("9.99")},
    {"stop":D("10.01")},{"targets":(D("10.02"),)},
])
def test_invalid_prices_and_geometry_never_rank(invalid):
    result=geometry(**invalid)
    assert not result.eligible and result.first_target_r is None
    with pytest.raises(ValueError):
        result.ranking_key(strict_ready=True,setup_score=D(90))


def test_current_taxonomy_candidates_compete_with_native_without_claiming_identity():
    value=point()
    bid,ask=value.observation.bid,value.observation.ask
    config=replace(WarriorMomentumConfig(),taxonomy_paper_execution_enabled=True,
        taxonomy_paper_competition_enabled=True)
    runtime=WarriorMomentumRuntime(config=config)
    candidate=runtime.discover(value.observation,value.bars,session=value.session)
    bridge=TaxonomyPaperExecutionBridge()
    context,_=_discovery_context(value)
    batch=MultiStrategyDiscoveryEngine().observe(context)
    base=next(x for x in batch.detections if x.state is DetectionState.DETECTED)
    # The first current setup is already displaced. The other has a
    # bid-confirmed trigger and a sufficiently cost-adjusted initial plan.
    early=replace(base,strategy_id="MICRO_PULLBACK",trigger_level=bid-D(".50"),
        structural_stop=bid-D(".60"))
    better=replace(base,strategy_id="FIRST_PULLBACK",trigger_level=bid,
        structural_stop=bid-max(D(".40"),8*(ask-bid)))
    bridge.discovery=NS(observe=lambda _:NS(lifecycle_detections=(early,better)))
    # Deliberately compare a native proposal with the same late geometry,
    # retaining its source attribution.
    native=replace(candidate,setup=replace(candidate.setup,trigger=early.trigger_level,stop_price=early.structural_stop))
    selected,evidence=bridge.select_competing_candidate(value,native,5,runtime=runtime,completed=value.bars)
    assert evidence["authority"]=="OBSERVATION_ONLY"
    assert evidence["winner"]=="FIRST_PULLBACK"
    assert evidence["result"]=="GEOMETRY_RANKED"
    assert selected.setup.taxonomy_strategy_id=="FIRST_PULLBACK"
    assert len(evidence["candidates"])==3
    assert not runtime.technical_entry_signal(selected).execution_authorized
    assert bridge.adapter._seen_identities=={}
    assert not runtime.technical_entry_signal(replace(selected,halted=True))


def test_competition_is_not_an_environment_or_live_permission():
    with pytest.raises(ValueError):
        WarriorMomentumConfig(taxonomy_paper_competition_enabled=True)
    with pytest.raises(ValueError):
        WarriorMomentumConfig(taxonomy_paper_execution_enabled=True,
            taxonomy_paper_competition_enabled=True,live_execution_enabled=True)
    assert not WarriorMomentumConfig.from_env().taxonomy_paper_competition_enabled


def test_alternative_previews_do_not_inflate_adaptive_observation_history():
    from copy import deepcopy
    value=point()
    config=replace(WarriorMomentumConfig(),adaptive_context_enabled=True,
        taxonomy_paper_execution_enabled=True,taxonomy_paper_competition_enabled=True)
    runtime=WarriorMomentumRuntime(config=config)
    candidate=runtime.discover(value.observation,value.bars,session=value.session)
    context=runtime._adaptive_context
    before=deepcopy((context._symbols,dict(context._session_metrics),context._active_date))
    for score in (D(60),D(90),D(75)):
        alternative=replace(candidate,setup=replace(candidate.setup,score=score))
        preview=runtime.fork_entry_preview(alternative)
        preview.technical_entry_signal(alternative)
        preview.entry_signal(alternative)
        preview.execution_displacement_percent(alternative)
    assert (context._symbols,dict(context._session_metrics),context._active_date)==before


def test_prebridge_record_preserves_direct_wait_reasons_without_claiming_authority():
    from app.strategies.warrior_momentum.forward_runtime import _prebridge_execution_gate_record
    from tests.warrior_momentum.test_forward_capture import account
    value=point()
    runtime=WarriorMomentumRuntime()
    candidate=runtime.discover(value.observation,value.bars,session=value.session)
    signal=runtime.technical_entry_signal(candidate)
    assert signal is not None
    record=_prebridge_execution_gate_record(candidate,signal,value,account(),
        config=runtime.config,stale_after=D(5),execution_permitted=True,
        prebridge_stage="WAIT_ADAPTIVE_OPPORTUNITY",
        prebridge_reasons=("INSUFFICIENT_CURRENT_REWARD","EXECUTION_QUALITY_WAIT"))
    payload=record.payload
    assert payload["authority"]=="OBSERVATION_ONLY"
    assert payload["submission_attempted"] is False
    actual={(g["gate"],g["observed"]) for g in payload["gates"] if not g["passed"]}
    assert ("prebridge_stage","WAIT_ADAPTIVE_OPPORTUNITY") in actual
    assert ("prebridge_reason","INSUFFICIENT_CURRENT_REWARD") in actual
    assert ("prebridge_reason","EXECUTION_QUALITY_WAIT") in actual
