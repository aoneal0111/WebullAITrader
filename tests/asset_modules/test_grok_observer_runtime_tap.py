from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
import json

import pytest

from app.asset_modules.engine_catalog import EngineId
from app.asset_modules.grok_observer_capture import ContextCapture,load_capture
from app.asset_modules.grok_observer_runtime_tap import RuntimeContextTap
from app.strategies.warrior_momentum.execution_quote import ExecutionQuoteSnapshot,WebullExecutionQuoteSource
from app.strategies.warrior_momentum.models import MinuteBar
from tests.asset_modules.test_grok_observer import NOW,BASE


class FixtureSource(WebullExecutionQuoteSource):
    def __init__(self):self.calls=0
    def __call__(self,*args):self.calls+=1;raise AssertionError('Tap must not request data')


def bars(symbol='AAPL'):
    return tuple(MinuteBar(symbol,NOW-timedelta(minutes=6-i),D(100),D(101),D(99),D(100),D(1000)) for i in range(5))


def quote():
    at=NOW-timedelta(seconds=.2)
    return ExecutionQuoteSnapshot('AAPL',D(100),D(100),D('100.1'),at,at,at,NOW)


def test_native_queue_preserves_two_owners_and_only_shares_market_bars(tmp_path):
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE);source=FixtureSource()
    try:
        assert tap.remember_bars('AAPL',bars(),known_at=NOW)
        for engine,result in ((EngineId.WARRIOR,'BLOCKED'),(EngineId.SCALPER,'WAIT')):
            assert tap.record(engine=engine,quote=quote(),source=source,at=NOW,
                baseline_result=result,setup_state='FORMING')
    finally:report=tap.close()
    assert report['tap_stopped'] and report['capture']['writer_stopped']
    assert report['tap_counts']['captured']==2 and source.calls==0
    assert report['tap_counts']['bars_queued']==1 and report['tap_counts']['assessments_queued']==2
    assert report['tap_counts']['assessments_queued_WARRIOR_MOMENTUM_V1']==1
    assert report['tap_counts']['assessments_queued_QUICK_SCALPER']==1
    records=load_capture(tmp_path/'capture'/'private-observer-context.jsonl',BASE)
    assert records[0][1].baseline_result=='BLOCKED' and records[1][1].baseline_result=='WAIT'
    assert records[0][0].engine is EngineId.WARRIOR and records[1][0].engine is EngineId.SCALPER


@pytest.mark.parametrize('mode',['no_bars','foreign_bars','late_bars','custom_source','stale_quote'])
def test_missing_or_unproven_native_evidence_never_fabricates_context(tmp_path,mode):
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    try:
        if mode!='no_bars':tap.remember_bars('AAPL',bars('MSFT' if mode=='foreign_bars' else 'AAPL'),
            known_at=NOW+timedelta(seconds=1) if mode=='late_bars' else NOW)
        q=quote()
        if mode=='stale_quote':q=replace(q,bid_timestamp=NOW-timedelta(seconds=4),ask_timestamp=NOW-timedelta(seconds=4))
        tap.record(engine=EngineId.SCALPER,quote=q,source=object() if mode=='custom_source' else FixtureSource(),
            at=NOW,baseline_result='WAIT',setup_state='FORMING')
    finally:report=tap.close()
    assert report['tap_counts'].get('captured',0)==0
    assert report['capture']['counts'].get('written',0)==0


class SpyTap(RuntimeContextTap):
    def __init__(self,fail=False):self.frames=[];self.assessments=[];self.fail=fail
    def remember_bars(self,*args,**kwargs):
        self.frames.append((args,kwargs))
        if self.fail:raise RuntimeError('Local observer failure')
    def record(self,**kwargs):
        self.assessments.append(kwargs)
        if self.fail:raise RuntimeError('Local observer failure')


@pytest.mark.parametrize('fail',[False,True])
def test_warrior_native_hook_does_not_change_signal_or_provider_request_count(tmp_path,fail):
    from tests.warrior_momentum.test_execution_quote_confirmation import snapshot,evaluate,NOW as AT
    from tests.warrior_momentum.test_forward_capture import point,account
    from app.strategies.warrior_momentum.forward_runtime import WarriorForwardCaptureService
    from app.strategies.warrior_momentum.forward_store import ForwardCaptureStore
    from app.strategies.warrior_momentum.forward_queue import ForwardCaptureWriter
    baseline=evaluate(tmp_path/'baseline',lambda _:snapshot())
    calls=[];tap=SpyTap(fail)
    store=ForwardCaptureStore(tmp_path/'native.sqlite3');writer=ForwardCaptureWriter(store,flush_interval_seconds=.01)
    service=WarriorForwardCaptureService(store,writer,execution_quote_source=lambda s:calls.append(s) or snapshot(),observer_context_tap=tap)
    try:result=service.observe(point(evaluation_timestamp=AT,quote_freshness_seconds=D(30),last_price_freshness_seconds=D(30)),account=account())
    finally:writer.close()
    assert result[0].status==baseline[0].status and result[1]==baseline[1]
    assert calls==['XYZ'] and len(tap.frames)==len(tap.assessments)==1
    assert tap.assessments[0]['engine'] is EngineId.WARRIOR


@pytest.mark.parametrize('fail',[False,True])
def test_scalper_native_hook_does_not_change_submission_or_provider_calls(fail):
    from tests.warrior_momentum.test_quick_scalper_runtime import Bridge,Quotes,quote as q,snapshot,account,NOW as AT
    from app.strategies.warrior_momentum.quick_scalper_runtime import QuickScalperPaperRuntimeAdapter
    from app.strategies.warrior_momentum.quick_scalper import QuickScalperConfig
    from app.paper_trading.order_book import PaperOrderBook
    results=[]
    for tap in (None,SpyTap(fail)):
        bridge=Bridge();source=Quotes(q())
        runtime=QuickScalperPaperRuntimeAdapter(config=QuickScalperConfig(enabled=True),bridge=bridge,
            order_book=PaperOrderBook(),account_context_source=account,position_quantity_source=lambda _:D(0),
            execution_quote_source=source,clock=lambda:AT,observer_context_tap=tap)
        value=snapshot();runtime._snapshots[('FAST','g1')]=value
        result=runtime.scalper.observe(value)
        results.append((result.decision,len(bridge.entries),source.calls))
        if tap is not None:
            assert len(tap.assessments)==1 and tap.assessments[0]['engine'] is EngineId.SCALPER
            assert tap.assessments[0]['preview'] is value
    assert results[0]==results[1] and results[0][2]==1


@pytest.mark.usefixtures('historical_intelligence_artifact')
def test_composition_passes_only_explicit_tap_to_both_engines(tmp_path,monkeypatch):
    from app.composition import desktop
    from app.configuration import load_configuration
    config=load_configuration({'WEBULL_TRADING_ENVIRONMENT':'PAPER',
        'WARRIOR_FORWARD_CAPTURE_PATH':str(tmp_path/'forward.sqlite3')})
    monkeypatch.setattr(desktop,'load_configuration',lambda:config)
    tap=SpyTap()
    composition=desktop.create_desktop_composition(paper_persistence_path=tmp_path/'execution.sqlite3',observer_context_tap=tap)
    try:
        assert composition.quick_scalper_runtime._observer_context_tap is tap
        assert composition.warrior_forward_sidecar._observer_context_tap is tap
        assert composition.runtime_service.status.value=='STOPPED'
    finally:composition.close(timeout_seconds=1)


@pytest.mark.parametrize('flag',['live_trading_enabled','grok_paper_entries_enabled'])
def test_composition_rejects_unsafe_capture_before_provider_construction(monkeypatch,flag):
    from types import SimpleNamespace
    from app.composition import desktop
    config=SimpleNamespace(environment=SimpleNamespace(value='PAPER'),
        live_trading_enabled=flag=='live_trading_enabled',grok_paper_entries_enabled=flag=='grok_paper_entries_enabled')
    monkeypatch.setattr(desktop,'load_configuration',lambda:config)
    expected = ('GROK_EXECUTION_REMOVED' if flag=='grok_paper_entries_enabled'
                else 'safe PAPER flags')
    with pytest.raises(ValueError,match=expected):
        desktop.create_desktop_composition(observer_context_tap=SpyTap())



def test_bar_only_capture_is_explicitly_not_an_engine_assessment(tmp_path):
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    try:
        for _ in range(3):assert tap.remember_bars('AAPL',bars(),known_at=NOW)
    finally:report=tap.close()
    assert report['tap_counts']['queued']==report['tap_counts']['bars_queued']==3
    assert report['tap_counts']['assessments_queued']==0
    assert report['capture']['records_by_engine']=={}



def test_post_request_quote_uses_confirmation_time_and_keeps_native_event_order(tmp_path):
    now=NOW+timedelta(seconds=.1)
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:now)
    tap=RuntimeContextTap(capture,BASE)
    q=replace(quote(),confirmed_at=NOW-timedelta(seconds=.1))
    try:
        tap.remember_bars('AAPL',bars(),known_at=NOW-timedelta(seconds=.4))
        tap.record(engine=EngineId.WARRIOR,quote=q,source=FixtureSource(),at=NOW-timedelta(seconds=.3),
            baseline_result='BLOCKED',setup_state='FORMING')
    finally:report=tap.close()
    assert report['tap_counts']['captured']==1
    assert report['tap_counts']['quote_after_native_event']==1
    assert report['tap_counts'].get('future_quote_at_assessment',0)==0
    assert report['timing']['quote_age_at_native_event_seconds']['min']==-.1
    assert report['timing']['quote_age_at_confirmation_seconds']['min']==.1
    assert report['timing']['observer_queue_delay_seconds']['min']==0
    records=load_capture(tmp_path/'capture'/'private-observer-context.jsonl',BASE)
    assert records[0][0].captured_at==q.confirmed_at
    assert records[0][0].bid_at==NOW-timedelta(seconds=.2)  # Original provider time is preserved.


def test_truly_future_or_stale_provider_quote_remains_refused(tmp_path):
    for label,provider_time in [('old',NOW-timedelta(seconds=45)),('future',NOW+timedelta(seconds=1))]:
        capture=ContextCapture(tmp_path/label,BASE,clock=lambda:NOW)
        tap=RuntimeContextTap(capture,BASE)
        q=replace(quote(),bid_timestamp=provider_time,ask_timestamp=provider_time,confirmed_at=NOW)
        try:
            tap.remember_bars('AAPL',bars(),known_at=NOW)
            tap.record(engine=EngineId.WARRIOR,quote=q,source=FixtureSource(),at=NOW,
                baseline_result='BLOCKED',setup_state='FORMING')
        finally:report=tap.close()
        assert report['tap_counts']['capture_refused']==1
        assert report['capture']['records_by_engine']=={}
        assert report['timing']['quote_age_at_confirmation_seconds']['min']==(45 if label=='old' else -1)


@pytest.mark.parametrize('last_age,bid_age,ask_age,first',[
    (-.0001,0,0,'LAST_FUTURE'),(0,-.5,-.5,'BID_FUTURE'),
    (0,0,-.5,'ASK_FUTURE'),(0,6,6,'BID_STALE'),
    (0,0,6,'ASK_STALE'),(60,6,6,'BID_STALE'),
],ids=['submillisecond-last-future','quotes-future','ask-future','quotes-old','ask-old','last-old-informational'])
def test_initial_preview_diagnostics_measure_exact_blocker_without_mutating_policy(tmp_path,last_age,bid_age,ask_age,first):
    from tests.warrior_momentum.test_quick_scalper_runtime import snapshot
    from app.strategies.warrior_momentum.quick_scalper import QuickScalperPolicy
    value=replace(snapshot(),setup_type='QUICK_SCALP_STREAM')
    value=replace(value,**{name+'_timestamp':value.decision_at-timedelta(seconds=age)
        for name,age in [('last',last_age),('bid',bid_age),('ask',ask_age)]})
    policy=QuickScalperPolicy();before=policy.assess(value)
    assert before.reason=='PROVIDER_DATA_STALE'
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    tap.record_scalper_preview(value,before)
    after=policy.assess(value);r=tap.close()
    assert after==before
    d=r['scalper_preview_freshness']
    assert d['counts']['samples']==1 and d['counts']['first_blocker_'+first]==1
    assert d['age_microseconds']['last']['min']==round(last_age*1000000)
    assert not d['provider_timestamps_modified'] and not d['policy_results_modified']
    assert 'FAST' not in json.dumps(d) and 'AAPL' not in json.dumps(d)
    assert r['capture']['counts'].get('written',0)==0


def test_initial_stream_hook_records_future_rejection_without_confirmation_or_order(tmp_path):
    from tests.warrior_momentum.test_quick_scalper_runtime import adapter,stream_observation,NOW as AT
    runtime,bridge,source=adapter()
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE);runtime._observer_context_tap=tap
    try:
        first=stream_observation('4.95',-1)
        second=replace(stream_observation('5.00',0),quote_timestamp=AT+timedelta(seconds=.5))
        runtime.observe_stream_event(first,decision_at=AT-timedelta(seconds=1),session='REGULAR')
        result=runtime.observe_stream_event(second,decision_at=AT,session='REGULAR')
        assert result.reason=='PROVIDER_DATA_STALE' and source.calls==0 and bridge.entries==[]
    finally:r=tap.close()
    assert r['scalper_preview_freshness']['counts']['first_blocker_BID_FUTURE']==1
    assert r['capture']['counts'].get('written',0)==0


@pytest.mark.parametrize('stream_age,rest_age,expected,advance',[
    (20,20,'STREAM_STALE_REST_STALE','SAME'),
    (20,.2,'STREAM_STALE_REST_FRESH','NEWER'),
    (30,10,'STREAM_STALE_REST_STALE','NEWER'),
    (.2,10,'STREAM_FRESH_REST_STALE','OLDER'),
    (5,5,'STREAM_FRESH_REST_FRESH','SAME'),
    (20,-.001,'STREAM_STALE_REST_FUTURE','NEWER'),
],ids=['same-old','refreshed','newer-still-old','rest-older','exact-boundary','future-rest'])
def test_paired_confirmation_distinguishes_stream_and_rest_without_extra_requests(tmp_path,stream_age,rest_age,expected,advance):
    from tests.warrior_momentum.test_quick_scalper_runtime import snapshot
    value=replace(snapshot(),symbol='AAPL',decision_at=NOW,last_timestamp=NOW,
        bid_timestamp=NOW-timedelta(seconds=stream_age),ask_timestamp=NOW-timedelta(seconds=stream_age))
    q=replace(quote(),bid=value.bid,ask=value.ask,last_timestamp=NOW,
        bid_timestamp=NOW-timedelta(seconds=rest_age),ask_timestamp=NOW-timedelta(seconds=rest_age))
    original=(value,q);source=FixtureSource()
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    tap.record(engine=EngineId.SCALPER,quote=q,source=source,at=NOW,
        baseline_result='BLOCKED',setup_state='UNKNOWN',preview=value)
    result=tap.close();d=result['scalper_confirmation_comparison']
    assert d['counts']['samples']==1 and d['counts'][expected]==1
    assert d['counts']['bid_timestamp_'+advance]==1
    assert d['counts']['same_bid_and_ask_prices']==1
    assert d['microseconds']['rest_bid_age']['min']==round(rest_age*1000000)
    assert d['extra_provider_requests']==source.calls==0
    assert original==(value,q) and 'AAPL' not in json.dumps(d)
    # Comparison survives missing bars/stale context, without fabricating advice.
    assert result['capture']['counts'].get('written',0)==0


def test_paired_confirmation_refuses_foreign_symbol_and_reports_changed_price_same_time(tmp_path):
    from tests.warrior_momentum.test_quick_scalper_runtime import snapshot
    value=replace(snapshot(),symbol='AAPL',decision_at=NOW,last_timestamp=NOW,
        bid_timestamp=NOW-timedelta(seconds=.2),ask_timestamp=NOW-timedelta(seconds=.2))
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    for preview in (replace(value,symbol='FOREIGN'),value):
        tap.record(engine=EngineId.SCALPER,quote=quote(),source=FixtureSource(),at=NOW,
            baseline_result='BLOCKED',setup_state='UNKNOWN',preview=preview)
    r=tap.close()
    assert r['tap_counts']['confirmation_preview_missing_or_mismatched']==1
    assert r['scalper_confirmation_comparison']['counts']['samples']==1
    assert r['scalper_confirmation_comparison']['counts']['changed_prices_with_same_quote_timestamps']==1


def test_stream_wrapper_provenance_survives_queue_and_is_not_mislabeled_rest(tmp_path):
    from app.strategies.warrior_momentum.paper_stream_quote import PaperStreamQuoteSource
    from app.market_data.models import MarketEvent,MarketEventType,QuotePayload,TradePayload
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE);rest=FixtureSource()
    source=PaperStreamQuoteSource(rest,clock=lambda:NOW)
    at=NOW-timedelta(milliseconds=200)
    source.observe_market_event(MarketEvent(1,at,'AAPL','webull',MarketEventType.TRADE,
        TradePayload(D(100),D(1),'t'),received_timestamp=NOW))
    source.observe_market_event(MarketEvent(2,at,'AAPL','webull',MarketEventType.QUOTE,
        QuotePayload(D(100),D('100.1'),D(10),D(10)),received_timestamp=NOW))
    q=source('AAPL')
    try:
        tap.remember_bars('AAPL',bars(),known_at=NOW)
        tap.record(engine=EngineId.SCALPER,quote=q,source=source,at=NOW,
            baseline_result='WAIT',setup_state='FORMING')
        # An unrelated equivalent-looking quote has no wrapper provenance.
        tap.record(engine=EngineId.SCALPER,quote=replace(q),source=source,at=NOW,
            baseline_result='WAIT',setup_state='FORMING')
    finally:result=tap.close()
    assert result['tap_counts']['captured']==1
    assert result['tap_counts']['unsupported_quote_provenance']==1
    assert rest.calls==0
    rows=load_capture(tmp_path/'capture/private-observer-context.jsonl',BASE)
    assert rows[0][0].source=='WEBULL_STREAM'
    assert rows[0][0].bid_at==at
    raw=json.loads((tmp_path/'capture/private-observer-context.jsonl').read_text())
    assert raw['quote_timestamp_basis']=='WEBULL_SUBSCRIBED_QUOTE_TIME_SHARED'


def test_stream_wrapper_rest_fallback_retains_native_rest_provenance(tmp_path):
    from app.strategies.warrior_momentum.paper_stream_quote import PaperStreamQuoteSource
    class Rest(FixtureSource):
        def __call__(self,symbol):
            self.calls+=1
            return quote()
    rest=Rest();source=PaperStreamQuoteSource(rest,clock=lambda:NOW)
    q=source('AAPL')
    capture=ContextCapture(tmp_path/'capture',BASE,clock=lambda:NOW)
    tap=RuntimeContextTap(capture,BASE)
    try:
        tap.remember_bars('AAPL',bars(),known_at=NOW)
        tap.record(engine=EngineId.SCALPER,quote=q,source=source,at=NOW,
            baseline_result='WAIT',setup_state='FORMING')
    finally:result=tap.close()
    assert result['tap_counts']['captured']==1 and rest.calls==1
    row=json.loads((tmp_path/'capture/private-observer-context.jsonl').read_text())
    assert row['snapshot']['source']=='WEBULL_OPENAPI'
    assert row['quote_timestamp_basis']=='WEBULL_PROVIDER_QUOTE_TIME_SHARED'
