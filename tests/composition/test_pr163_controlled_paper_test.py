"""Fresh native PAPER launcher boundaries; no network or operational authority."""
from __future__ import annotations

import json
from pathlib import Path
from inspect import signature
from types import SimpleNamespace

import pytest

from tools import atlas_pr163_controlled_paper_test as launcher


def settings(**changes):
    return {
        "WEBULL_TRADING_ENVIRONMENT": "PAPER",
        "LIVE_TRADING_ENABLED": "false",
        "WEBULL_ACCOUNT_ID": "example-paper-account",
        "WEBULL_API_KEY": "example-key",
        "WEBULL_API_SECRET": "example-secret",
        "WEBULL_API_BASE_URL": "https://api.sandbox.webull.com",
        "WEBULL_STREAM_URL": "wss://data-api.sandbox.webull.com:8883/mqtt",
        **changes,
    }


def test_fresh_environment_redirects_all_mutable_paths_and_drops_old_flags(tmp_path):
    old = tmp_path / "production.sqlite3"
    old.write_bytes(b"historical data")
    root = tmp_path / (launcher.PREFIX + "test")
    root.mkdir()
    env = launcher.build_environment(settings(
        EXECUTION_DATABASE_PATH=str(old),
        ATLAS_EQUITY_PAPER_EXPERIMENT=str(old),
        LOCALAPPDATA=str(tmp_path),
        ATLAS_GROK_EXECUTION_TRIAL=str(old),
        GROK_API_KEY="do-not-inherit",
        ATLAS_CRYPTO_SHARED_ALLOCATION_ENABLED="true",
        WARRIOR_FORWARD_PAPER_ENABLED="false",
        QUICK_SCALPER_ENABLED="false",
        PYTHONPATH=str(tmp_path),
    ), root)
    assert all(Path(env[name]).is_relative_to(root) for name in launcher.PATHS)
    assert Path(env["LOCALAPPDATA"]).is_relative_to(root)
    assert env["PYTHONPATH"] == str(launcher.SOURCE_ROOT)
    assert "ATLAS_GROK_EXECUTION_TRIAL" not in env
    assert "GROK_API_KEY" not in env
    assert env["ATLAS_CRYPTO_SHARED_ALLOCATION_ENABLED"] == "false"
    config = launcher.validate_configuration(env)
    assert config.warrior_forward_paper_enabled and config.quick_scalper_enabled
    assert config.daily_research_enabled and config.paper_controller_enabled
    assert not config.grok_paper_entries_enabled
    assert old.read_bytes() == b"historical data"


@pytest.mark.parametrize("changes", [
    {"WEBULL_TRADING_ENVIRONMENT": "LIVE"},
    {"LIVE_TRADING_ENABLED": "true"},
    {"TRADING_ENVIRONMENT": "LIVE"},
])
def test_explicit_paper_scope_never_overrides_unsafe_trading_declaration(tmp_path, changes):
    with pytest.raises(launcher.ControlledPaperError):
        launcher.build_environment(settings(**changes), tmp_path)


@pytest.mark.parametrize("changes", [
    {"WEBULL_API_BASE_URL": "https://api.webull.com"},
    {"WEBULL_STREAM_URL": "ws://data-api.sandbox.webull.com:8883/mqtt"},
    {"WEBULL_STREAM_URL": "wss://example.org:8883/mqtt"},
    {"WEBULL_MARKET_DATA_ENVIRONMENT": "PRODUCTION"},
    {"WEBULL_API_SECRET": ""},
])
def test_invalid_account_endpoint_or_scope_blocks_before_desktop(tmp_path, changes):
    with pytest.raises(ValueError):
        launcher.validate_configuration(launcher.build_environment(settings(**changes), tmp_path))


def test_production_market_data_needs_separate_scope_and_smoke_loses_secrets(tmp_path):
    source = settings(
        WEBULL_MARKET_DATA_ENVIRONMENT="PRODUCTION",
        WEBULL_MARKET_DATA_APP_KEY="other-key",
        WEBULL_MARKET_DATA_APP_SECRET="other-secret",
        WEBULL_MARKET_DATA_API_BASE_URL="https://api.webull.com",
        WEBULL_MARKET_DATA_STREAM_URL="wss://data-api.webull.com:8883/mqtt",
    )
    checked = launcher.validate_configuration(launcher.build_environment(source, tmp_path))
    assert checked.environment.value == "PAPER"
    assert checked.market_data.environment.value == "PRODUCTION"
    smoke = launcher.build_environment(source, tmp_path, smoke=True)
    assert smoke["QT_QPA_PLATFORM"] == "offscreen"
    assert not {"example-paper-account", "example-key", "example-secret",
                "other-key", "other-secret"}.intersection(smoke.values())
    launcher.validate_configuration(smoke)
    source["WEBULL_MARKET_DATA_APP_KEY"] = source["WEBULL_API_KEY"]
    source["WEBULL_MARKET_DATA_APP_SECRET"] = source["WEBULL_API_SECRET"]
    with pytest.raises(Exception, match="distinct identities"):
        launcher.validate_configuration(launcher.build_environment(source, tmp_path))


def test_root_claim_is_one_use_and_non_authoritative(tmp_path, monkeypatch):
    root = tmp_path / (launcher.PREFIX + "fresh")
    root.mkdir()
    root = root.resolve()
    monkeypatch.chdir(root)
    receipt = launcher._claim_fresh_root(root)
    content = json.loads(receipt.read_text())
    assert content["state"] == "PREPARING"
    assert content["scope"] == "FRESH_LOCAL_SIMULATOR_ONLY"
    assert content["broker_order_mutations_authorized"] is False
    assert content["historical_recovery_authorized"] is False
    assert content["operational_start_authorized"] is False
    launcher._write_receipt(receipt, state="CLOSED")
    with pytest.raises(launcher.ControlledPaperError, match="FRESH_SINGLE_USE"):
        launcher._claim_fresh_root(root)
    assert json.loads(receipt.read_text())["state"] == "CLOSED"


def test_nonempty_folder_rejected_without_touching_historical_ledger(tmp_path, monkeypatch):
    root = tmp_path / (launcher.PREFIX + "old")
    root.mkdir()
    root = root.resolve()
    ledger = root / "paper-execution.sqlite3"
    ledger.write_bytes(b"old ledger")
    monkeypatch.chdir(root)
    with pytest.raises(launcher.ControlledPaperError):
        launcher._claim_fresh_root(root)
    assert ledger.read_bytes() == b"old ledger"
    assert not (root / "test-session.json").exists()


def test_actual_desktop_default_factory_is_readonly_for_paper(monkeypatch):
    from app.composition import desktop_broker_runtime as runtime
    from app.configuration import TradingEnvironment

    calls = []

    def broker(config, **kwargs):
        calls.append((config, kwargs))
        return "broker"

    monkeypatch.setattr(runtime, "build_webull_broker", broker)
    factory = signature(runtime.create_configured_desktop_broker_driver).parameters[
        "webull_broker_factory"
    ].default
    paper = SimpleNamespace(environment=TradingEnvironment.PAPER)
    assert factory(paper) == "broker"
    assert calls == [(paper, {"pr163_read_only_recovery": True})]
    # This does not modify the explicitly separate (still gated) LIVE factory.
    other = SimpleNamespace(environment=TradingEnvironment.TEST)
    assert factory(other) == "broker"
    assert calls[-1] == (other, {})


def test_controlled_equity_navigation_uses_a_real_equity_adapter():
    from app.assets import AssetType

    class Runtime:
        is_active = False

        def start(self):
            self.is_active = True
            return True

        def close(self):
            self.is_active = False
            return True

    runtime = Runtime()
    composition = SimpleNamespace(
        runtime_service=runtime,
        state_store=SimpleNamespace(snapshot=lambda: SimpleNamespace(positions=(), orders=())),
        paper_order_book=None,
    )
    modules = launcher._equity_only_modules(composition)
    assert set(modules.adapters) == {AssetType.EQUITY}
    assert modules.maximum_active == 1
    assert modules.status(AssetType.EQUITY) == "OFF"
    assert modules.status(AssetType.CRYPTO) == "NOT AVAILABLE"
    modules.activate(AssetType.EQUITY)
    assert modules.status(AssetType.EQUITY) == "ACTIVE"
    modules.deactivate(AssetType.EQUITY)
    assert modules.status(AssetType.EQUITY) == "OFF"


def test_asset_navigation_does_not_read_lifecycle_status_during_start():
    from PySide6.QtWidgets import QApplication
    from app.assets import AssetType
    from app.gui.widgets.asset_navigation import AssetNavigation

    app = QApplication.instance() or QApplication([])
    reads = []

    def status(asset):
        reads.append(asset)
        return "OFF"

    modules = SimpleNamespace(maximum_active=1, status=status)
    navigation = AssetNavigation(modules)
    try:
        assert navigation.status.text() == "Equity: OFF"
        navigation.task = object()
        navigation._task_asset = AssetType.EQUITY
        navigation._task_start = True
        reads.clear()
        navigation.refresh()
        assert reads == []
        assert navigation.status.text() == "Equity: START REQUESTED"
        assert not navigation.budget.isEnabled()
    finally:
        navigation.task = None
        navigation.timer.stop()
        navigation.close()


def test_idle_qt_heartbeat_measures_each_timer_tick(monkeypatch):
    from PySide6.QtWidgets import QApplication
    from app.gui import state_bridge
    from app.operations_core import OperationsBus, ApplicationStateStore

    app = QApplication.instance() or QApplication([])
    clock = [100.0]
    monkeypatch.setattr(state_bridge, "perf_counter", lambda: clock[0])
    recorded = []
    diagnostics = SimpleNamespace(
        record_component_duration=lambda name, duration, **kwargs: recorded.append((name, duration)),
        set_pending_gui_updates=lambda value: None,
        record_gui_refresh=lambda *args: None,
    )
    store = ApplicationStateStore(OperationsBus())
    bridge = state_bridge.QtStateBridge(store, diagnostics=diagnostics)
    try:
        # No changes to the read model; the GUI timer still runs.
        for _ in range(4):
            clock[0] += 0.25
            bridge._flush()
        heartbeat = [duration for name, duration in recorded if name == "gui.event_loop_heartbeat"]
        assert heartbeat == [250.0] * 4
    finally:
        bridge.close()
        store.close()


def test_observation_only_broker_status_is_not_order_authority():
    from app.configuration import TradingEnvironment
    from app.webull.startup_validation import RuntimeStartupValidator, TradingProbeState

    configuration = SimpleNamespace(
        environment=TradingEnvironment.PAPER, api_key="fake-key", api_secret="fake-secret",
    )
    broker = SimpleNamespace(
        get_account=lambda: SimpleNamespace(status="ACTIVE"),
        get_cash=lambda: SimpleNamespace(buying_power=100),
        get_positions=lambda: (),
    )
    validator = RuntimeStartupValidator(
        broker, configuration, None, paper_observation_only=True,
    )
    result = validator._validate_trading()
    assert result.ready
    assert result.paper_trading is TradingProbeState.READ_ONLY
    assert result.paper_trading is not TradingProbeState.ENABLED


def test_external_crypto_monitor_requires_explicit_run_and_existing_directory(tmp_path):
    assert launcher._crypto_monitor_root(None, smoke=True) is None
    monitor = tmp_path / "AtlasResearch"
    monitor.mkdir()
    sentinel = monitor / "wallet.sqlite3"
    sentinel.write_bytes(b"existing wallet")
    assert launcher._crypto_monitor_root(monitor, smoke=False) == monitor.resolve()
    with pytest.raises(launcher.ControlledPaperError, match="RUN_ONLY"):
        launcher._crypto_monitor_root(monitor, smoke=True)
    with pytest.raises(launcher.ControlledPaperError, match="DIRECTORY_REQUIRED"):
        launcher._crypto_monitor_root(tmp_path / "missing", smoke=False)
    with pytest.raises(launcher.ControlledPaperError, match="DIRECTORY_REQUIRED"):
        launcher._crypto_monitor_root(sentinel, smoke=False)
    assert sentinel.read_bytes() == b"existing wallet"
    assert list(monitor.iterdir()) == [sentinel]


def test_controlled_crypto_workspace_displays_wallets_without_worker_commands(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from app.assets import AssetType
    from app.gui.pages.asset_workspace import AssetWorkspace
    from app.gui.widgets.asset_navigation import AssetNavigation
    from app.strategy_lab.crypto_monitor import CryptoMonitorReader
    from app.strategy_lab import crypto_workspace_control
    from tests.gui.test_asset_workspace_uniform import report

    app = QApplication.instance() or QApplication([])
    def forbidden(*args, **kwargs):
        pytest.fail("Read-only monitor cannot construct a worker controller")
    monkeypatch.setattr(crypto_workspace_control, "CryptoWorkspaceControl", forbidden)
    reader = CryptoMonitorReader(tmp_path, container_reader=lambda names: {})
    page = AssetWorkspace(AssetType.CRYPTO, reader=reader, crypto_worker_controls=False)
    navigation = AssetNavigation(crypto_worker_controls=False)
    try:
        page.results.put((report(), None))
        page.poll()
        assert page.reader is reader
        assert page.controller is None
        assert page.wallet.count() == 2
        controls = page.dashboard.market_workspace.runtime_controls
        for button in (controls.start_button, controls.stop_button, controls.emergency_stop_button):
            assert not button.isEnabled()
        page.command("start")
        page.command("stop")
        page.command("emergency")
        assert not page.command_busy
        assert "READ ONLY" in page.source_label.text()
        navigation.tabs.setCurrentIndex(navigation.assets.index(AssetType.CRYPTO))
        assert "READ ONLY" in navigation.status.text()
        assert "WORKER CONTROLS" not in navigation.status.text()
    finally:
        navigation.timer.stop()
        navigation.close()
        page.close()
        page.footer.deleteLater()
        page.status_bar.deleteLater()
        page.deleteLater()
        app.processEvents()


def _end_order(identity, side, quantity, *, terminal=True, symbol="TEST"):
    from decimal import Decimal
    return SimpleNamespace(order_id=identity, side=SimpleNamespace(value=side),
        symbol=symbol, filled_quantity=Decimal(quantity), is_terminal=terminal,
        fills=(SimpleNamespace(quantity=Decimal(quantity)),) if Decimal(quantity) else ())


def _end_book(orders, working):
    return SimpleNamespace(history=lambda: tuple(orders), open_orders=lambda: tuple(working))


def test_controlled_end_evidence_distinguishes_flat_and_residual_exposure():
    buy = _end_order("buy", "BUY", "3")
    sell = _end_order("sell", "SELL", "3")
    report = launcher._simulator_end_state(_end_book([buy,sell], []))
    assert report == {"status":"FLAT","orders":2,"fills":2,"positions":0,"working_orders":0}
    stop = _end_order("stop", "SELL", "0", terminal=False)
    assert launcher._simulator_end_state(_end_book([buy,stop],[stop]))["status"] == "RESIDUAL_EXPOSURE"
    assert launcher._simulator_end_state(_end_book([buy,sell,stop],[stop]))["status"] == "RESIDUAL_EXPOSURE"
    assert launcher._simulator_end_state(_end_book([buy,sell,stop],[]))["status"] == "UNVERIFIED"
    assert launcher._simulator_end_state(_end_book([buy,buy],[]))["status"] == "UNVERIFIED"
    corrupt = _end_order("corrupt","BUY","1")
    corrupt.fills = ()
    assert launcher._simulator_end_state(_end_book([corrupt],[]))["status"] == "UNVERIFIED"


def test_controlled_end_evidence_requires_stopped_recorders_and_reports_actual_event_counts(tmp_path):
    counts={"queued":4,"written":3,"unchanged_bar_windows":1,"MARKET_EVENT":1,"PAPER_EVENT":1,"ASSESSMENT":1}
    state=dict(scope="DAILY_RESEARCH_JOURNAL_V1",closed=True,writer_alive=False,evidence_complete=True,counts=counts)
    recorder=SimpleNamespace(directory=tmp_path,journal=SimpleNamespace(status=lambda:state))
    summary=dict(scope="NORMAL_DESKTOP_DAILY_RESEARCH_SUMMARY_V1",policy_unchanged=True,
        execution_authorized=False,grok_requests=0,journal={"writer_stopped":True,"evidence_complete":True,"counts":counts},
        context_capture={"tap_stopped":True})
    file=tmp_path/"research-summary.json"
    file.write_text(json.dumps(summary))
    assert launcher._research_end_state(recorder,tmp_path)==dict(status="COMPLETE_BY_WRITER_STATUS",
        records_written=3,market_events=1,paper_events=1,assessments=1,stream_assessments=0)
    state["writer_alive"]=True
    assert launcher._research_end_state(recorder,tmp_path)["status"]=="INCOMPLETE"
    state["writer_alive"]=False
    state["counts"]={**counts,"queued":5}
    assert launcher._research_end_state(recorder,tmp_path)["status"]=="INCOMPLETE"
    state["counts"]=counts
    file.unlink()
    assert launcher._research_end_state(recorder,tmp_path)["status"]=="UNVERIFIED"


def test_unclean_close_does_not_claim_flat_or_complete_and_never_grants_authority(tmp_path):
    def forbidden():
        pytest.fail("Unclean shutdown must not inspect a live book")
    composition=SimpleNamespace(paper_order_book=SimpleNamespace(history=forbidden),daily_research=None)
    report=launcher._write_end_evidence(tmp_path,composition,clean=False,smoke=False)
    assert report["simulator"]["status"]=="UNVERIFIED"
    assert report["research"]["status"]=="UNVERIFIED"
    assert report["process_close"]=="UNVERIFIED"
    assert all(report[key] is False for key in report if key.endswith("_authorized"))
    assert json.loads((tmp_path/"controlled-session-summary.json").read_text())==report


def test_native_sizing_launcher_is_explicit_bounded_and_rejects_untrusted_overrides(tmp_path):
    from decimal import Decimal
    source=settings(MAX_QUANTITY_PER_SYMBOL="999999",MAX_ORDER_NOTIONAL="999999999",
                    MAX_DAILY_NOTIONAL="999999999",MAX_OPEN_POSITIONS="100")
    old=launcher.build_environment(source,tmp_path)
    assert old["MAX_QUANTITY_PER_SYMBOL"]=="10"
    native=launcher.build_environment(source,tmp_path,native_sizing=True)
    config=launcher.validate_configuration(native,native_sizing=True)
    assert config.max_quantity_per_symbol==Decimal(10000)
    assert config.max_order_notional==Decimal(25000)
    assert config.max_daily_notional==Decimal(50000)
    assert config.max_open_positions==1
    assert not config.live_trading_enabled and not config.grok_paper_entries_enabled
    with pytest.raises(launcher.ControlledPaperError,match="SIZING_LIMITS"):
        launcher.validate_configuration(native)
    with pytest.raises(launcher.ControlledPaperError,match="SIZING_LIMITS"):
        launcher.validate_configuration({**native,"MAX_OPEN_POSITIONS":"2"},native_sizing=True)
    with pytest.raises(launcher.ControlledPaperError):
        launcher.build_environment(settings(LIVE_TRADING_ENABLED="true"),tmp_path,native_sizing=True)


def test_controlled_native_library_check_requires_explicit_native_sizing(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(launcher, "_source", lambda _: settings())
    args=["--check","--warrior-library","--credentials-file",str(tmp_path/"unused.env")]
    assert launcher.main(args)==1
    assert "WARRIOR_LIBRARY_REQUIRES_NATIVE_SIZING" in capsys.readouterr().err
    assert launcher.main(args+["--native-sizing","--full-session"])==0
    out=capsys.readouterr().out
    assert "CONTROLLED_WARRIOR_FAMILIES=26" in out
    assert "CONTROLLED_PAPER_CONFIGURATION_VALIDATED" in out
    assert "OPERATIONAL_START=NOT_AUTHORIZED" in out


def test_library_receipt_is_explicit_and_never_authorizes_broker(tmp_path,monkeypatch):
    root=tmp_path/(launcher.PREFIX+"library")
    root.mkdir()
    monkeypatch.chdir(root)
    receipt=launcher._claim_fresh_root(root.resolve(),native_sizing=True,warrior_library=True)
    saved=json.loads(receipt.read_text())
    assert saved["warrior_policy"]=="FULL_IMPLEMENTED_NATIVE_LIBRARY"
    assert saved["broker_order_mutations_authorized"] is False
    assert saved["operational_start_authorized"] is False
