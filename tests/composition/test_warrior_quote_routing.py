"""Offline proof native Warrior and PAPER controller share their quote source."""
from datetime import UTC, datetime
from decimal import Decimal as D
import pytest
import app.composition.desktop as desktop_module
from app.composition import create_desktop_composition
from app.configuration import load_configuration
from app.market_data.models import MarketEvent, MarketEventType, QuotePayload

pytestmark = pytest.mark.usefixtures("historical_intelligence_artifact")


def test_native_paper_warrior_and_controller_share_subscribed_quote_confirmation(
    monkeypatch, tmp_path,
):
    from app.equity_overhaul.paper_experiment import create, load, PaperExperiment
    from app.strategies.warrior_momentum.execution_quote import WebullExecutionQuoteSource
    now = datetime(2026, 11, 16, 18, tzinfo=UTC)
    root = tmp_path/'operation'
    create(root, clock=lambda:now, profile='CENT_EXECUTABLE_V3')
    path, spec = load(root/'experiment.json', clock=lambda:now)
    operation = PaperExperiment(path, spec, clock=lambda:now)
    configuration = load_configuration({
        'WEBULL_TRADING_ENVIRONMENT':'PAPER',
        'WARRIOR_FORWARD_PAPER_ENABLED':'true',
        'WARRIOR_FORWARD_CAPTURE_PATH':str(tmp_path/'capture.sqlite3'),
        'ATLAS_PAPER_CONTROLLER_ENABLED':'true',
        'ATLAS_DAILY_RESEARCH_ENABLED':'true',
        'ALLOWED_SYMBOLS':'XYZ',
    })
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path/'local'))
    monkeypatch.setattr(desktop_module, 'load_configuration', lambda:configuration)
    import app.equity_overhaul.paper_experiment as experiments
    monkeypatch.setattr(experiments, 'configured', lambda *a:operation)
    captured = {}
    original_factory = desktop_module.create_desktop_runtime_service
    def runtime_factory(*args, **kwargs):
        captured['observer'] = kwargs['market_event_observer']
        return original_factory(*args, **kwargs)
    monkeypatch.setattr(desktop_module, 'create_desktop_runtime_service', runtime_factory)
    composition = create_desktop_composition(
        paper_persistence_path=tmp_path/'paper.sqlite3', paper_clock=lambda:now)
    try:
        sidecar = composition.warrior_forward_sidecar
        source = sidecar._execution_quote_source
        # Native PAPER does not inherit the Grok account profile's special
        # stream-only clock policy. Its standard execution quote source is
        # intentionally shared with the controller and native scalper.
        assert isinstance(source, WebullExecutionQuoteSource)
        assert composition.paper_controller_service.quote_source is source
        assert composition.paper_controller_service.scalper_quote_source is source
        assert sidecar._grok_warrior_control is None
        assert sidecar._grok_native_producer is None
        assert composition.grok_suite is None
        # Construction is offline; no broker quote request is made here.
        assert not composition.paper_order_book.history()
    finally:
        composition.close(timeout_seconds=1.0)
