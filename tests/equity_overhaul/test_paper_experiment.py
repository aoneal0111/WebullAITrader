from datetime import UTC,datetime,timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock
import json
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from app.equity_overhaul.paper_experiment import create,load,PaperExperiment,configured,ENV
from app.equity_overhaul.admission import QualifiedEquityTradingService
from app.configuration import load_configuration
from tests.equity_overhaul.test_admission import placement
from tests.test_support.session_clock import create_session_paper_composition

NOW=datetime(2026,10,29,13,30,tzinfo=UTC)


def policy(tmp_path):
    create(tmp_path,lambda:NOW);path,spec=load(tmp_path/'experiment.json',lambda:NOW)
    p=PaperExperiment(path,spec,clock=lambda:NOW,timer=lambda:0)
    p.capture_ready=lambda:True
    p.bind(SimpleNamespace(_code={'WARRIOR_MOMENTUM_V1':'a'*64,'QUICK_SCALPER':'c'*64},
        _configuration={'WARRIOR_MOMENTUM_V1':'b'*64,'QUICK_SCALPER':'d'*64}))
    return p


def metadata(p):
    return dict(strategy_trial_id=p.spec['trial_id'],strategy_owner='WARRIOR_MOMENTUM',strategy_family='FIRST_PULLBACK',
        strategy_code_fingerprint='a'*64,strategy_configuration_fingerprint='b'*64,
        source='autonomous-paper',reason='ENTRY',structural_stop='9.95',risk_dollars='0.5')


def test_trial_never_becomes_a_release_promotion_and_requires_exact_family_owner_hashes(tmp_path):
    p=policy(tmp_path);m=metadata(p)
    assert p.permits(m) and p.status()['approved_policies']==[]
    for key,value in [('strategy_trial_id','wrong'),('strategy_owner','QUICK_SCALPER'),('strategy_family','UNKNOWN'),('strategy_code_fingerprint','f'*64)]:
        assert not p.permits({**m,key:value})
    p.capture_ready=lambda:False
    assert not p.permits(m)


def test_expiry_revocation_and_clock_discontinuity_block_entries(tmp_path):
    p=policy(tmp_path);m=metadata(p)
    p.clock=lambda:NOW+timedelta(seconds=3)
    assert not p.permits(m)
    p.clock=lambda:NOW+timedelta(hours=8)
    assert not p.permits(m)
    p.clock=lambda:NOW
    p.path.unlink()
    assert not p.permits(m)


def test_request_caps_persist_across_restart_and_duplicates_cannot_consume_twice(tmp_path):
    p=policy(tmp_path);c=create_session_paper_composition()
    try:
        m=metadata(p);request=placement(c.order_command_factory,metadata=m)
        assert p.claim_order(request)
        assert not p.claim_order(request)
        restarted=PaperExperiment(p.path,p.spec,clock=lambda:NOW,timer=lambda:0)
        restarted.capture_ready=lambda:True;restarted._bindings=p._bindings
        for _ in range(49):assert restarted.claim_order(placement(c.order_command_factory,metadata=m))
        assert not restarted.claim_order(placement(c.order_command_factory,metadata=m))
        with closing(sqlite3.connect(p.db_path)) as db:
            assert db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0]==50
    finally:c.close()


@pytest.mark.parametrize('field,value',[('risk_dollars','2'),('structural_stop','9'),('reason','ADD_ON'),('source','grok')])
def test_geometry_addons_and_grok_dispatch_cannot_bypass_trial_caps(tmp_path,field,value):
    p=policy(tmp_path);c=create_session_paper_composition()
    try:assert not p.claim_order(placement(c.order_command_factory,metadata={**metadata(p),field:value}))
    finally:c.close()


def test_wrapper_bounds_gateway_deadline_and_protective_sells_survive_revocation(tmp_path):
    p=policy(tmp_path);c=create_session_paper_composition()
    try:
        native=Mock();wrapped=QualifiedEquityTradingService(native,p)
        request=placement(c.order_command_factory,metadata=metadata(p))
        wrapped.place_order(request)
        sent=native.place_order.call_args.args[0]
        assert datetime.fromisoformat(sent.order.metadata['chase_deadline'])==NOW+timedelta(seconds=60)
        p.path.unlink();native.reset_mock()
        assert not wrapped.place_order(placement(c.order_command_factory,metadata=metadata(p))).success
        native.place_order.assert_not_called()
        wrapped.place_order(placement(c.order_command_factory,'SELL'));native.place_order.assert_called_once()
        wrapped.cancel_order('cancel');native.cancel_order.assert_called_once()
    finally:c.close()


def test_configuration_requires_recording_and_paper_with_live_and_grok_orders_off(tmp_path,monkeypatch):
    create(tmp_path);monkeypatch.setenv(ENV,str(tmp_path/'experiment.json'))
    c=load_configuration({'WEBULL_TRADING_ENVIRONMENT':'PAPER','ATLAS_DAILY_RESEARCH_ENABLED':'true'})
    assert configured(c,'PAPER') is not None
    for changed in (replace(c,live_trading_enabled=True),replace(c,grok_paper_entries_enabled=True),replace(c,daily_research_enabled=False)):
        with pytest.raises(ValueError):configured(changed,'PAPER')
    with pytest.raises(ValueError):configured(c,'LIVE')


@pytest.mark.parametrize('native_sizing',[False,True])
def test_real_desktop_wiring_caps_both_engines_and_capture(monkeypatch,tmp_path,historical_intelligence_artifact,native_sizing):
    import app.composition.desktop as module
    create(tmp_path/'trial',profile='CENT_DEFENSE_V4' if native_sizing else 'LEGACY_V1',controlled_native_sizing=native_sizing);monkeypatch.setenv(ENV,str(tmp_path/'trial/experiment.json'))
    c=load_configuration({'WEBULL_TRADING_ENVIRONMENT':'PAPER','ATLAS_DAILY_RESEARCH_ENABLED':'true',
        'WARRIOR_FORWARD_PAPER_ENABLED':'true','QUICK_SCALPER_ENABLED':'true',
        'WARRIOR_FORWARD_CAPTURE_PATH':str(tmp_path/'capture.sqlite3'),'ALLOWED_SYMBOLS':'XYZ'})
    monkeypatch.setattr(module,'load_configuration',lambda:c)
    graph=module.create_desktop_composition(paper_persistence_path=tmp_path/'paper.sqlite3')
    try:
        trial=graph.equity_paper_experiment
        assert trial.active()
        assert trial.controlled_native_sizing is native_sizing
        assert graph.quick_scalper_runtime.risk_config.maximum_quantity==(10000 if native_sizing else 10)
        assert graph.warrior_forward_sidecar.strategy_config.risk.maximum_position_dollars==D(25000 if native_sizing else 100)
        assert graph.daily_research.journal.max_bytes==4*1024**3
        assert (tmp_path/'trial/recording-session.json').exists()
        assert graph.autonomous_paper_bridge.entry_qualification is not None
    finally:graph.close(timeout_seconds=1)


def test_trial_order_reaches_actual_paper_gateway_and_is_durably_attributed(tmp_path):
    p=policy(tmp_path);c=create_session_paper_composition()
    try:
        wrapped=QualifiedEquityTradingService(c.trading_service,p)
        result=wrapped.place_order(placement(c.order_command_factory,metadata=metadata(p)))
        assert result.success
        entry=c.order_book.history()[-1]
        assert entry.request.metadata['strategy_trial_id']==p.spec['trial_id']
        assert entry.request.quantity==D(10)
        assert entry.request.entry_valid_until<=NOW+timedelta(seconds=60)
    finally:c.close()


def test_controlled_full_session_extends_only_time_and_preserves_native_caps(tmp_path):
    from app.equity_overhaul.paper_experiment import LIMITS, CONTROLLED_FULL_SESSION_HOURS
    from app.strategies.warrior_momentum.configuration import WarriorMomentumConfig
    from app.strategies.warrior_momentum.quick_scalper import QuickScalperConfig

    create(tmp_path, lambda: NOW, profile='CENT_DEFENSE_V4',
           hours=CONTROLLED_FULL_SESSION_HOURS, controlled_full_session=True)
    path, spec = load(tmp_path/'experiment.json', lambda: NOW)
    assert spec['limits'] == {**LIMITS, 'hours': 13}
    assert 'GROK_DIRECTED' not in spec['families']['WARRIOR_MOMENTUM']
    assert datetime.fromisoformat(spec['expires_at']) == NOW + timedelta(hours=13)
    clock = [NOW]
    ticks = [0.0]
    p = PaperExperiment(path, spec, clock=lambda: clock[0], timer=lambda: ticks[0])
    p.capture_ready = lambda: True
    p.bind(SimpleNamespace(_code={'WARRIOR_MOMENTUM_V1':'a'*64,'QUICK_SCALPER':'c'*64},
        _configuration={'WARRIOR_MOMENTUM_V1':'b'*64,'QUICK_SCALPER':'d'*64}))
    warrior = {**metadata(p), 'strategy_family':'MICRO_PULLBACK'}
    scalper = {**warrior, 'strategy_owner':'QUICK_SCALPER', 'strategy_family':'QUICK_SCALP_STREAM',
               'strategy_code_fingerprint':'c'*64, 'strategy_configuration_fingerprint':'d'*64}
    assert p.warrior_config(WarriorMomentumConfig()).entry.allowed_sessions == frozenset({'PREMARKET','REGULAR'})
    assert p.scalper_config(QuickScalperConfig()).allowed_sessions == frozenset({'PREMARKET','REGULAR'})
    clock[0] += timedelta(hours=9)
    ticks[0] += 9*3600
    assert p.permits(warrior) and p.permits(scalper)
    c = create_session_paper_composition()
    try:
        for _ in range(50):
            assert p.claim_order(placement(c.order_command_factory, metadata=warrior))
        assert not p.claim_order(placement(c.order_command_factory, metadata=warrior))
        clock[0] = NOW + timedelta(hours=13)
        ticks[0] = 13*3600
        assert not p.permits(warrior) and not p.permits(scalper)
        underlying = Mock()
        wrapped = QualifiedEquityTradingService(underlying, p)
        wrapped.place_order(placement(c.order_command_factory,'SELL'))
        underlying.place_order.assert_called_once()
    finally:
        c.close()


@pytest.mark.parametrize('changes',[
    {'controlled_full_session':False}, {'profile':'LEGACY_V1'},
    {'profile':'GROK_WARRIOR_V5'}, {'hours':8}, {'hours':24}, {'continuous':True},
])
def test_controlled_full_session_is_explicit_and_cannot_switch_profiles(tmp_path,changes):
    options=dict(profile='CENT_DEFENSE_V4',hours=13,controlled_full_session=True)
    options.update(changes)
    with pytest.raises(ValueError):
        create(tmp_path,lambda:NOW,**options)


@pytest.mark.parametrize('mutation', ['remove_marker','replace_marker','increase_attempts','change_hours'])
def test_controlled_full_session_manifest_tampering_is_rejected(tmp_path,mutation):
    create(tmp_path,lambda:NOW,profile='CENT_DEFENSE_V4',hours=13,controlled_full_session=True)
    path=tmp_path/'experiment.json'
    spec=json.loads(path.read_text())
    if mutation=='remove_marker':spec.pop('controlled_full_session_policy')
    elif mutation=='replace_marker':spec['controlled_full_session_policy']='UNKNOWN'
    elif mutation=='increase_attempts':spec['limits']['maximum_entry_attempts']=51
    else:spec['limits']['hours']=24
    path.write_text(json.dumps(spec))
    with pytest.raises(ValueError):load(path,lambda:NOW)


def test_explicit_native_sizing_retains_bounded_claims_and_old_profile(tmp_path):
    from app.equity_overhaul.paper_experiment import CONTROLLED_NATIVE_LIMITS
    from app.strategies.warrior_momentum.risk import size_execution_position
    from app.strategies.warrior_momentum.configuration import RiskConfig

    def setup(directory, native):
        create(directory,lambda:NOW,profile='CENT_DEFENSE_V4',hours=13,
               controlled_full_session=True,controlled_native_sizing=native)
        path,spec=load(directory/'experiment.json',lambda:NOW)
        p=PaperExperiment(path,spec,clock=lambda:NOW,timer=lambda:0)
        p.capture_ready=lambda:True
        p.bind(SimpleNamespace(_code={'WARRIOR_MOMENTUM_V1':'a'*64,'QUICK_SCALPER':'c'*64},
            _configuration={'WARRIOR_MOMENTUM_V1':'b'*64,'QUICK_SCALPER':'d'*64}))
        return p

    native=setup(tmp_path/'native',True);bounded=setup(tmp_path/'small',False)
    assert native.spec['limits']=={**CONTROLLED_NATIVE_LIMITS,'hours':13}
    assert not native.account_sizing and native.controlled_native_sizing
    size=size_execution_position(symbol='PMI',reference_price=D(10),risk_per_share=D('.05'),
        account_equity=D(10000),buying_power=D(10000),allowed_symbols=frozenset({'PMI'}),config=RiskConfig())
    assert size.approved and size.shares>10
    graph=create_session_paper_composition()
    try:
        def order(p,qty,risk,scalper=False):
            m={**metadata(p),'strategy_family':'MICRO_PULLBACK','risk_dollars':str(risk)}
            if scalper:
                m.update(strategy_owner='QUICK_SCALPER',strategy_family='QUICK_SCALP_STREAM',
                    strategy_code_fingerprint='c'*64,strategy_configuration_fingerprint='d'*64)
            req=placement(graph.order_command_factory,metadata=m)
            return replace(req,order=replace(req.order,quantity=D(qty)))
        assert not bounded.claim_order(order(bounded,100,5))
        assert native.claim_order(order(native,100,5))
        assert native.claim_order(order(native,100,5,scalper=True))
        assert not native.claim_order(order(native,100,4))
        assert not native.claim_order(order(native,10001,100))
        assert not native.claim_order(order(native,100,101))
        # Cumulative ledger stays bounded: 2 x $1k already reserved.
        for _ in range(24):
            assert native.claim_order(order(native,200,10))
        assert not native.claim_order(order(native,100,5))
    finally:graph.close()


@pytest.mark.parametrize('mutation',['remove_marker','wrong_marker','larger_limit','grok_profile'])
def test_native_sizing_manifest_requires_exact_opt_in_and_limits(tmp_path,mutation):
    create(tmp_path,lambda:NOW,profile='CENT_DEFENSE_V4',controlled_native_sizing=True)
    path=tmp_path/'experiment.json'; spec=json.loads(path.read_text())
    if mutation=='remove_marker':spec.pop('controlled_native_sizing_policy')
    elif mutation=='wrong_marker':spec['controlled_native_sizing_policy']='UNKNOWN'
    elif mutation=='larger_limit':spec['limits']['maximum_quantity']=10001
    else:spec['profile']='GROK_WARRIOR_V5'
    path.write_text(json.dumps(spec))
    with pytest.raises(ValueError):load(path,lambda:NOW)


def test_controlled_native_library_is_explicit_complete_and_native_only(tmp_path):
    from app.equity_overhaul.paper_experiment import (
        CONTROLLED_NATIVE_LIMITS, controlled_warrior_library_families,
    )
    from app.opportunity_discovery.execution_adapter import FULL_EXECUTION_ALLOWLIST
    from app.strategies.warrior_momentum.configuration import WarriorMomentumConfig
    from app.strategies.warrior_momentum.models import SetupType

    root=tmp_path/'library'
    create(root,lambda:NOW,profile='CENT_DEFENSE_V4',
           controlled_native_sizing=True,controlled_warrior_library=True)
    path,spec=load(root/'experiment.json',lambda:NOW)
    trial=PaperExperiment(path,spec,clock=lambda:NOW,timer=lambda:0)
    trial.capture_ready=lambda:True
    trial.bind(SimpleNamespace(_code={'WARRIOR_MOMENTUM_V1':'a'*64,'QUICK_SCALPER':'c'*64},
        _configuration={'WARRIOR_MOMENTUM_V1':'b'*64,'QUICK_SCALPER':'d'*64}))
    families=set(controlled_warrior_library_families())
    assert len(families)==26
    assert families==set(FULL_EXECUTION_ALLOWLIST)|{item.value for item in SetupType if item is not SetupType.GROK_DIRECTED}
    assert set(spec['families']['WARRIOR_MOMENTUM'])==families
    assert spec['limits']==CONTROLLED_NATIVE_LIMITS
    assert trial.warrior_library_enabled and trial.controlled_warrior_library
    config=trial.warrior_config(WarriorMomentumConfig())
    assert config.taxonomy_paper_execution_enabled
    assert config.taxonomy_paper_competition_enabled
    assert config.setups.allowed_setup_types is None
    assert trial.status()['approved_policies']==[]
    for family in families:
        assert trial.permits({**metadata(trial),'strategy_family':family})
    for family in ('GROK_DIRECTED','VWAP_RECLAIM','HALT_RESUMPTION_CONTINUATION','UNKNOWN'):
        assert not trial.permits({**metadata(trial),'strategy_family':family})
    plain=tmp_path/'plain'
    create(plain,lambda:NOW,profile='CENT_DEFENSE_V4',controlled_native_sizing=True)
    _,old=load(plain/'experiment.json',lambda:NOW)
    assert set(old['families']['WARRIOR_MOMENTUM'])=={'MICRO_PULLBACK','MOMENTUM_REACCELERATION','RECLAIM_CONTINUATION'}


@pytest.mark.parametrize('mutation',['missing_marker','bad_marker','grok_directed','missing_native_caps','unavailable_detector'])
def test_controlled_library_manifest_tampering_fails_closed(tmp_path,mutation):
    create(tmp_path,lambda:NOW,profile='CENT_DEFENSE_V4',controlled_native_sizing=True,
           controlled_warrior_library=True)
    path=tmp_path/'experiment.json'
    spec=json.loads(path.read_text())
    if mutation=='missing_marker':spec.pop('controlled_warrior_library_policy')
    elif mutation=='bad_marker':spec['controlled_warrior_library_policy']='UNKNOWN'
    elif mutation=='grok_directed':spec['families']['WARRIOR_MOMENTUM'].append('GROK_DIRECTED')
    elif mutation=='missing_native_caps':spec.pop('controlled_native_sizing_policy')
    else:spec['families']['WARRIOR_MOMENTUM'].append('VWAP_RECLAIM')
    path.write_text(json.dumps(spec))
    with pytest.raises(ValueError):load(path,lambda:NOW)


def test_controlled_library_requires_native_sizing(tmp_path):
    with pytest.raises(ValueError,match='CONTROLLED_WARRIOR_LIBRARY_REQUIRES_NATIVE_SIZING'):
        create(tmp_path,lambda:NOW,profile='CENT_DEFENSE_V4',controlled_warrior_library=True)
