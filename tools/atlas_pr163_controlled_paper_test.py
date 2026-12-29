"""Explicit fresh Atlas equity PAPER test; never authorizes broker mutations.

Run from a reviewed checkout. The parent passes only scoped broker credentials
and selected read-only data settings to a child whose cwd and writable paths
are new. The old account/campaign, normal launcher and release gate are not
used or altered. Webull account and market-data access are observation-only;
orders/fills in this test belong to the Atlas local simulator. If explicitly
selected, an existing crypto research directory is monitored read-only; none
of its independent workers is controlled by this launcher.
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import fields
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from decimal import Decimal
from urllib.parse import urlparse

MODULE = "tools.atlas_pr163_controlled_paper_test"
PREFIX = "atlas-pr163-controlled-paper-"
PROFILE = "CENT_DEFENSE_V4"
SMOKE_TIMEOUT_SECONDS = 120
SOURCE_ROOT = Path(__file__).resolve().parents[1]
TRADING_KEYS = (
    "WEBULL_TRADING_ACCOUNT_ID", "WEBULL_TRADING_APP_KEY",
    "WEBULL_TRADING_APP_SECRET", "WEBULL_TRADING_API_BASE_URL",
    "WEBULL_TRADING_STREAM_URL",
)
MARKET_KEYS = (
    "WEBULL_MARKET_DATA_APP_KEY", "WEBULL_MARKET_DATA_APP_SECRET",
    "WEBULL_MARKET_DATA_API_BASE_URL", "WEBULL_MARKET_DATA_STREAM_URL",
)
CREDENTIAL_KEYS = frozenset(TRADING_KEYS + MARKET_KEYS + (
    "WEBULL_ACCOUNT_ID", "WEBULL_API_KEY", "WEBULL_API_SECRET",
    "WEBULL_API_BASE_URL", "WEBULL_STREAM_URL", "WEBULL_TRADING_ENVIRONMENT",
    "TRADING_ENVIRONMENT", "WEBULL_MARKET_DATA_ENVIRONMENT",
    "MARKET_DATA_ENVIRONMENT", "MARKET_DATA_SYMBOLS",
    "SEC_EDGAR_USER_AGENT", "ATLAS_SEC_EDGAR_USER_AGENT",
    "NASDAQ_TRADE_HALTS_ENABLED",
))
OS_KEYS = frozenset((
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL",
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
))
PATHS = {
    "AUTHORIZATION_DATABASE_PATH": "db/authorization.sqlite3",
    "EXECUTION_DATABASE_PATH": "db/execution.sqlite3",
    "MARKET_EVENT_DATABASE_PATH": "db/market-events.sqlite3",
    "EMERGENCY_STOP_DATABASE_PATH": "db/emergency-stop.sqlite3",
    "WARRIOR_FORWARD_CAPTURE_PATH": "db/forward-capture.sqlite3",
    "TRADE_INTELLIGENCE_PATH": "db/experiences.sqlite3",
    "ENTRY_OPPORTUNITY_VALUE_PATH": "research/entry-opportunity.jsonl",
    "ADAPTIVE_ENTRY_RESEARCH_PATH": "research/adaptive-entry.jsonl",
    "SCANNER_UNIVERSE_OBSERVABILITY_PATH": "research/scanner-universe.jsonl",
    "DYNAMIC_MOMENTUM_DISCOVERY_PATH": "research/dynamic-momentum.jsonl",
    "ATLAS_MEMORY_OBSERVABILITY_PATH": "research/memory.jsonl",
    "CRYPTO_DISCOVERY_PATH": "research/crypto.jsonl",
    "ATLAS_HISTORICAL_ENTRY_EXPERIMENT_PATH": "db/historical-experiment.sqlite3",
    "ATLAS_LEARNING_OUTCOME_JOURNAL_PATH": "db/learning.sqlite3",
    "ATLAS_EQUITY_PAPER_EXPERIMENT": "experiment/experiment.json",
}
FIXED = {
    "BROKER_PROVIDER": "webull",
    "TRADING_ENVIRONMENT": "PAPER",
    "WEBULL_TRADING_ENVIRONMENT": "PAPER",
    "LIVE_TRADING_ENABLED": "false",
    "GROK_MODE": "OFF",
    "ATLAS_GROK_PAPER_ENTRIES_ENABLED": "false",
    "WARRIOR_FORWARD_PAPER_ENABLED": "true",
    "QUICK_SCALPER_ENABLED": "true",
    "ATLAS_DAILY_RESEARCH_ENABLED": "true",
    "ATLAS_PAPER_CONTROLLER_ENABLED": "true",
    "PAPER_SYMBOL_AUTHORIZATION_MODE": "DYNAMIC_WARRIOR_AND_QUICK_SCALPER",
    "MARKET_DATA_STREAMING_ENABLED": "true",
    "ATLAS_CRYPTO_SHARED_ALLOCATION_ENABLED": "false",
    "ATLAS_CRYPTO_NATIVE_OBSERVER_ENABLED": "false",
    "ATLAS_HISTORICAL_ENTRY_EXPERIMENT_ENABLED": "false",
    "MAX_ORDER_NOTIONAL": "100",
    "MAX_DAILY_NOTIONAL": "5000",
    "MAX_QUANTITY_PER_SYMBOL": "10",
    "MAX_OPEN_POSITIONS": "1",
    "MAX_OPEN_ORDERS": "8",
    "MAX_ORDER_RATE": "5",
    "PYTHONNOUSERSITE": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


NATIVE_SIZING_ENV = {
    'MAX_ORDER_NOTIONAL': '25000',
    'MAX_DAILY_NOTIONAL': '50000',
    'MAX_QUANTITY_PER_SYMBOL': '10000',
}


class ControlledPaperError(ValueError):
    """Fixed, non-secret diagnostic code."""


def build_environment(source, root: Path, *, smoke: bool = False, native_sizing: bool = False) -> dict[str, str]:
    """Do not inherit production paths, Grok credentials, or arbitrary flags."""
    source = {str(k).upper(): str(v) for k, v in source.items() if v is not None}
    trading = (source.get("WEBULL_TRADING_ENVIRONMENT", "").strip()
               or source.get("TRADING_ENVIRONMENT", "").strip()).upper()
    if trading != "PAPER" or source.get("LIVE_TRADING_ENABLED", "false").strip().lower() != "false":
        raise ControlledPaperError("EXPLICIT_PAPER_AND_LIVE_OFF_REQUIRED")
    if any(source.get(k, "").strip().upper() not in ("", "PAPER")
           for k in ("TRADING_ENVIRONMENT", "WEBULL_TRADING_ENVIRONMENT")):
        raise ControlledPaperError("CONFLICTING_TRADING_ENVIRONMENT")
    root = root.resolve()
    env = {k: v for k, v in source.items() if k in CREDENTIAL_KEYS | OS_KEYS}
    env.update(FIXED)
    if native_sizing:
        env.update(NATIVE_SIZING_ENV)
    env.update({k: str(root / v) for k, v in PATHS.items()})
    env.update({k: str(root / v) for k, v in {
        "HOME": "home", "USERPROFILE": "home", "APPDATA": "appdata",
        "LOCALAPPDATA": "localappdata", "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache", "TMP": "tmp", "TEMP": "tmp", "TMPDIR": "tmp",
    }.items()})
    env["PYTHONPATH"] = str(SOURCE_ROOT)
    if smoke:
        # The Python network-denial guard is for credential-free workers.
        # Preserve scope shape but never supply real account IDs or secrets.
        for key in ("WEBULL_ACCOUNT_ID", "WEBULL_API_KEY", "WEBULL_API_SECRET",
                    "WEBULL_TRADING_ACCOUNT_ID", "WEBULL_TRADING_APP_KEY",
                    "WEBULL_TRADING_APP_SECRET", "WEBULL_MARKET_DATA_APP_KEY",
                    "WEBULL_MARKET_DATA_APP_SECRET"):
            if env.get(key, "").strip():
                env[key] = "offline-smoke-" + key.lower()
        env.pop("SEC_EDGAR_USER_AGENT", None)
        env.pop("ATLAS_SEC_EDGAR_USER_AGENT", None)
        env["QT_QPA_PLATFORM"] = "offscreen"
    return env


def validate_configuration(env, *, native_sizing: bool = False):
    from app.configuration import load_configuration
    from app.webull.client_factories import trading_configuration, market_data_configuration
    from app.webull.request_audit import RequestIsolationGuard

    config = load_configuration(env=env)
    trading = trading_configuration(config)
    data = market_data_configuration(config)
    expected = {**FIXED, **(NATIVE_SIZING_ENV if native_sizing else {})}
    if any(getattr(config, key.lower()) != Decimal(expected[key]) for key in
           ('MAX_ORDER_NOTIONAL', 'MAX_DAILY_NOTIONAL', 'MAX_QUANTITY_PER_SYMBOL',
            'MAX_OPEN_POSITIONS', 'MAX_OPEN_ORDERS', 'MAX_ORDER_RATE')):
        raise ControlledPaperError('CONTROLLED_SIZING_LIMITS_MISMATCH')
    if (config.environment.value != "PAPER" or trading.environment.value != "PAPER"
            or config.live_trading_enabled or config.broker_provider != "webull"
            or config.grok_paper_entries_enabled or not config.daily_research_enabled
            or not config.warrior_forward_paper_enabled or not config.quick_scalper_enabled
            or not config.paper_controller_enabled or not config.market_data_streaming_enabled
            or config.crypto_native_observer_enabled or config.crypto_shared_allocation_enabled):
        raise ControlledPaperError("UNSAFE_CONTROLLED_CONFIGURATION")
    if not all(str(v).strip() for v in (trading.account_id, trading.api_key, trading.api_secret,
                                        data.api_key, data.api_secret)):
        raise ControlledPaperError("WEBULL_READ_ONLY_CREDENTIALS_REQUIRED")
    if trading.api_base_url.rstrip("/") != "https://api.sandbox.webull.com":
        raise ControlledPaperError("TRADING_SANDBOX_ENDPOINT_REQUIRED")
    if (urlparse(trading.stream_url).hostname != "data-api.sandbox.webull.com"
            or urlparse(trading.stream_url).scheme not in {"wss", "mqtts"}):
        raise ControlledPaperError("TRADING_SANDBOX_STREAM_REQUIRED")
    sandbox = data.environment.value in {"TEST", "PAPER", "SANDBOX"}
    production = data.environment.value in {"LIVE", "PRODUCTION"}
    expected_api = "https://api.sandbox.webull.com" if sandbox else "https://api.webull.com"
    expected_stream = "data-api.sandbox.webull.com" if sandbox else "data-api.webull.com"
    if (not (sandbox or production) or data.api_base_url.rstrip("/") != expected_api
            or urlparse(data.stream_url).hostname != expected_stream
            or urlparse(data.stream_url).scheme not in {"wss", "mqtts"}):
        raise ControlledPaperError("MARKET_DATA_SCOPE_ENDPOINT_MISMATCH")
    if production and not all(env.get(k, "").strip() for k in MARKET_KEYS):
        raise ControlledPaperError("SEPARATE_PRODUCTION_DATA_SCOPE_REQUIRED")
    RequestIsolationGuard(trading, data)
    root = Path(env["EXECUTION_DATABASE_PATH"]).parent.parent.resolve()
    for field in fields(config):
        value = getattr(config, field.name)
        if isinstance(value, Path) and not value.resolve().is_relative_to(root):
            raise ControlledPaperError("CONFIGURATION_PATH_ESCAPES_TEST_ROOT")
    diagnostics_root = config.symbol_intelligence_sec_edgar.d3_diagnostics_root
    if diagnostics_root is not None and not diagnostics_root.resolve().is_relative_to(root):
        raise ControlledPaperError("SEC_DIAGNOSTICS_PATH_ESCAPES_TEST_ROOT")
    return config


def _validate_library_selection(*, native_sizing: bool, warrior_library: bool) -> None:
    if type(warrior_library) is not bool or (warrior_library and native_sizing is not True):
        raise ControlledPaperError("WARRIOR_LIBRARY_REQUIRES_NATIVE_SIZING")


def _write_receipt(path: Path, *, state: str, exclusive: bool = False, native_sizing: bool = False,
                   warrior_library: bool = False) -> None:
    payload = {
        "scope": "FRESH_LOCAL_SIMULATOR_ONLY",
        "state": state, "profile": PROFILE,
        "sizing_policy": "NATIVE_ACCOUNT_BOUNDED" if native_sizing else "TEN_SHARE_SAFETY_TRIAL",
        "warrior_policy": "FULL_IMPLEMENTED_NATIVE_LIBRARY" if warrior_library else "EARLY_NATIVE_THREE_FAMILIES",
        "broker_order_mutations_authorized": False,
        "historical_recovery_authorized": False,
        "operational_start_authorized": False,
        "pid": os.getpid(), "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if exclusive:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        temporary = path.with_suffix(".tmp")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)


def _claim_fresh_root(root: Path, *, native_sizing: bool = False, warrior_library: bool = False) -> Path:
    _validate_library_selection(native_sizing=native_sizing, warrior_library=warrior_library)
    if (root.is_symlink() or root.resolve() != root.absolute()
            or not root.is_dir() or not root.name.startswith(PREFIX)
            or Path.cwd().resolve() != root.resolve() or any(root.iterdir())):
        raise ControlledPaperError("FRESH_SINGLE_USE_TEST_ROOT_REQUIRED")
    receipt = root / "test-session.json"
    _write_receipt(receipt, state="PREPARING", exclusive=True, native_sizing=native_sizing, warrior_library=warrior_library)
    return receipt


def _equity_only_modules(composition):
    """Use the normal background market START controls, without crypto authority."""
    from decimal import Decimal
    from app.asset_modules.lifecycle import AssetModules, ModuleAdapter
    from app.assets import AssetType

    def has_exposure():
        state = composition.state_store.snapshot()
        return any(Decimal(row.quantity) != 0 for row in state.positions) or any(
            row.status.upper() not in {"FILLED", "CANCELLED", "CANCELED", "EXPIRED", "REJECTED"}
            for row in state.orders
        ) or bool(composition.paper_order_book and composition.paper_order_book.open_orders())

    service = composition.runtime_service
    return AssetModules({
        AssetType.EQUITY: ModuleAdapter(
            service.start, service.close, lambda: service.is_active, has_exposure,
        )
    }, maximum_active=1)


def _crypto_monitor_root(path: Path | None, *, smoke: bool) -> Path | None:
    if path is None:
        return None
    if smoke:
        raise ControlledPaperError("EXTERNAL_CRYPTO_MONITOR_FOR_RUN_ONLY")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ControlledPaperError("EXISTING_CRYPTO_MONITOR_DIRECTORY_REQUIRED") from None
    if not resolved.is_dir():
        raise ControlledPaperError("EXISTING_CRYPTO_MONITOR_DIRECTORY_REQUIRED")
    return resolved


def _simulator_end_state(book) -> dict:
    """Read the quiescent local order book, not the external account or GUI."""
    unavailable = {"status": "UNVERIFIED", "orders": None, "fills": None,
                   "positions": None, "working_orders": None}
    try:
        history = book.history()
        ids = {order.order_id for order in history}
        working = book.open_orders()
        working_ids = {order.order_id for order in working}
        if (len(ids) != len(history) or len(working_ids) != len(working)
                or working_ids != {order.order_id for order in history if not order.is_terminal}):
            return unavailable
        net = {}
        fills = 0
        for order in history:
            qty = Decimal(order.filled_quantity)
            if (order.side.value not in {"BUY", "SELL"} or not order.symbol
                    or not qty.is_finite() or qty < 0):
                return unavailable
            fill_quantities = tuple(Decimal(fill.quantity) for fill in order.fills)
            if (any(not value.is_finite() or value <= 0 for value in fill_quantities)
                    or sum(fill_quantities, Decimal(0)) != qty):
                return unavailable
            net[order.symbol] = net.get(order.symbol, Decimal(0)) + (
                qty if order.side.value == "BUY" else -qty)
            fills += len(fill_quantities)
        positions = sum(quantity != 0 for quantity in net.values())
        return {"status": "RESIDUAL_EXPOSURE" if positions or working else "FLAT",
                "orders": len(history), "fills": fills, "positions": positions,
                "working_orders": len(working)}
    except Exception:
        return unavailable


def _research_end_state(recorder, root: Path) -> dict:
    """Report the recorder's final evidence status without calling any provider."""
    unavailable = {"status": "UNVERIFIED", "records_written": None,
                   "market_events": None, "paper_events": None,
                   "assessments": None, "stream_assessments": None}
    try:
        directory = Path(recorder.directory).resolve(strict=True)
        if not directory.is_relative_to(root.resolve()):
            return unavailable
        summary = directory / "research-summary.json"
        if not summary.is_file() or summary.stat().st_size > 8 * 1024**2:
            return unavailable
        saved = json.loads(summary.read_text(encoding="utf-8"))
        status = recorder.journal.status()
        counts = status["counts"]
        fields = {"records_written": counts.get("written", 0),
                  "market_events": counts.get("MARKET_EVENT", 0),
                  "paper_events": counts.get("PAPER_EVENT", 0),
                  "assessments": counts.get("ASSESSMENT", 0),
                  "stream_assessments": counts.get("STREAM_ASSESSMENT", 0)}
        if any(type(value) is not int or value < 0 for value in fields.values()):
            return unavailable
        complete = (saved.get("scope") == "NORMAL_DESKTOP_DAILY_RESEARCH_SUMMARY_V1"
                    and status.get("scope") == "DAILY_RESEARCH_JOURNAL_V1"
                    and saved.get("policy_unchanged") is True
                    and saved.get("execution_authorized") is False
                    and saved.get("grok_requests") == 0
                    and saved.get("journal", {}).get("writer_stopped") is True
                    and saved.get("journal", {}).get("evidence_complete") is True
                    and saved.get("journal", {}).get("counts") == counts
                    and saved.get("context_capture", {}).get("tap_stopped") is True
                    and status.get("closed") is True and status.get("writer_alive") is False
                    and status.get("evidence_complete") is True
                    and counts.get("queued", 0) == counts.get("written", 0) + counts.get("unchanged_bar_windows", 0))
        return {"status": "COMPLETE_BY_WRITER_STATUS" if complete else "INCOMPLETE", **fields}
    except Exception:
        return unavailable


def _write_end_evidence(root: Path, composition, *, clean: bool, smoke: bool) -> dict:
    # Never label a still-live or failed-close simulator flat.
    report = {
        "scope": "CONTROLLED_LOCAL_PAPER_END_EVIDENCE_V1",
        "mode": "OFFLINE_SMOKE" if smoke else "MANUAL_RUNTIME",
        "process_close": "CLEAN" if clean else "UNVERIFIED",
        "simulator": _simulator_end_state(composition.paper_order_book if clean else None),
        "research": _research_end_state(composition.daily_research if clean else None, root),
        "broker_order_mutations_authorized": False,
        "crypto_worker_mutations_authorized": False,
        "operational_start_authorized": False,
        "historical_recovery_authorized": False,
    }
    with (root / "controlled-session-summary.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    print("CONTROLLED_PAPER_END_STATE=" + report["simulator"]["status"], flush=True)
    print("CONTROLLED_PAPER_RESEARCH_CAPTURE=" + report["research"]["status"], flush=True)
    print("CONTROLLED_PAPER_SESSION_SUMMARY=" + str(root / "controlled-session-summary.json"), flush=True)
    return report


def _desktop(root: Path, *, smoke: bool, crypto_monitor_root: Path | None = None,
             full_session: bool = False, native_sizing: bool = False,
             warrior_library: bool = False) -> bool:
    # Import the real desktop only after fresh-root/environment validation.
    from app.equity_overhaul.paper_experiment import create, CONTROLLED_FULL_SESSION_HOURS
    from app.composition.desktop import create_desktop_composition
    from app.gui.runtime_ownership import acquire_runtime_ownership
    from app.gui.app import _record_application_quit, _record_gui_ready
    from app.gui.main_window import MainWindow
    from app.logging_config import configure_logging
    from PySide6.QtCore import QSettings, QTimer
    from PySide6.QtWidgets import QApplication

    ownership = acquire_runtime_ownership(root / "test-runtime.lock")
    if ownership is None:
        raise ControlledPaperError("TEST_RUNTIME_ALREADY_OWNED")
    with ownership:
        spec = create(root / "experiment", profile=PROFILE,
                      hours=CONTROLLED_FULL_SESSION_HOURS if full_session else 8,
                      controlled_full_session=full_session, controlled_native_sizing=native_sizing,
                      controlled_warrior_library=warrior_library)
        configure_logging()
        application = QApplication([MODULE])
        application.setApplicationName("Atlas Controlled PAPER Test")
        application.setOrganizationName("Atlas Controlled PAPER Test")
        composition = None
        closed = False
        try:
            db = root / "db" / "paper-execution.sqlite3"
            if db.exists() or db.is_symlink():
                raise ControlledPaperError("EXISTING_TEST_LEDGER_REJECTED")
            composition = create_desktop_composition(
                paper_persistence_path=db,
                operational_launcher=False,
            )
            if (composition.paper_trading_commands is None
                    or composition.equity_paper_experiment is None
                    or composition.daily_research is None):
                raise ControlledPaperError("NATIVE_TEST_CAPTURE_OR_COMMANDS_MISSING")
            from app.paper_trading.entry_exposure import PaperEntryExposureLimits
            expected_limits = PaperEntryExposureLimits.from_bounded_experiment(
                spec["limits"], int(FIXED["MAX_OPEN_POSITIONS"]),
                controlled_native_sizing=native_sizing,
            )
            if composition.paper_trading_commands.gateway.entry_exposure_limits != expected_limits:
                raise ControlledPaperError("CONTROLLED_GATEWAY_ENTRY_LIMITS_NOT_BOUND")
            expected_depth_source = (composition.paper_trading_commands.gateway.entry_quantity_cap
                                     if native_sizing else None)
            if (composition.warrior_forward_sidecar is None
                    or composition.quick_scalper_runtime is None
                    or composition.warrior_forward_sidecar._entry_quantity_cap != expected_depth_source
                    or composition.quick_scalper_runtime._entry_quantity_cap != expected_depth_source):
                raise ControlledPaperError("CONTROLLED_NATIVE_DEPTH_SIZING_NOT_BOUND")
            application.aboutToQuit.connect(
                lambda: _record_application_quit(composition.runtime_service)
            )
            # No crypto execution module or worker controller is constructed.
            from app.strategy_lab.crypto_monitor import CryptoMonitorReader
            monitor_reader = CryptoMonitorReader(crypto_monitor_root) if crypto_monitor_root is not None else None
            modules = _equity_only_modules(composition)
            window = MainWindow(
                composition.bus, composition.state_store, composition.runtime_service,
                composition.trading_service, composition.order_command_factory,
                chart_market_data_service=composition.chart_market_data_service,
                chart_default_symbol=composition.chart_default_symbol,
                warrior_forward_sidecar=composition.warrior_forward_sidecar,
                settings=QSettings(str(root / "qt.ini"), QSettings.Format.IniFormat),
                asset_modules=modules,
                equity_paper_experiment=composition.equity_paper_experiment,
                crypto_monitor_reader=monitor_reader,
                crypto_worker_controls=False,
            )
            if ("EXPERIMENTAL PAPER" not in window.dashboard.entry_admission_notice.text()
                    or window.asset_navigation.modules is not modules
                    or window.asset_navigation.status.text() != "Equity: OFF"):
                raise ControlledPaperError("CONTROLLED_DESKTOP_POLICY_OR_EQUITY_NAVIGATION_INVALID")
            window.setWindowTitle("Atlas — CONTROLLED PAPER TEST (LOCAL SIMULATOR)")
            window.show()

            def on_gui_ready():
                _record_gui_ready()
                print("CONTROLLED_PAPER_DESKTOP_READY=TRUE", flush=True)
                print("CONTROLLED_PAPER_PROFILE_ACTIVE=" + str(
                    composition.equity_paper_experiment.active()).upper(), flush=True)
                print("CONTROLLED_PAPER_EQUITY_ONLY=TRUE", flush=True)
                print("CONTROLLED_GATEWAY_ENTRY_LIMITS_BOUND=TRUE", flush=True)
                print("CONTROLLED_REGULAR_CLOSE_ENTRY_BUFFER_SECONDS="
                      + str(expected_limits.regular_close_entry_buffer_seconds), flush=True)
                print("CONTROLLED_ENTRY_DEPTH_PARTICIPATION="
                      + str(expected_limits.displayed_depth_participation_fraction), flush=True)
                print("CONTROLLED_PAPER_SIZING=" + ("NATIVE_ACCOUNT_BOUNDED" if native_sizing else "TEN_SHARE_SAFETY_TRIAL"), flush=True)
                print("CONTROLLED_WARRIOR_LIBRARY=" + str(warrior_library).upper(), flush=True)
                print("CONTROLLED_WARRIOR_FAMILIES=" + str(len(spec["families"]["WARRIOR_MOMENTUM"])), flush=True)
                print("CONTROLLED_PAPER_SESSION_HOURS=" + str(spec["limits"]["hours"]), flush=True)
                print("CONTROLLED_PAPER_SESSION_EXPIRES_AT=" + spec["expires_at"], flush=True)
                print("CRYPTO_MONITOR=" + ("READ_ONLY" if monitor_reader is not None else "ISOLATED"), flush=True)
                print("CRYPTO_WORKER_MUTATIONS=DENIED", flush=True)
                if smoke:
                    # No runtime START, broker connection or orders in the smoke.
                    QTimer.singleShot(0, application.quit)
                else:
                    print("WEBULL_ORDER_MUTATIONS=DENIED; CLICK_START_FOR_LOCAL_PAPER_TEST", flush=True)

            QTimer.singleShot(0, on_gui_ready)
            if composition.learning_collector is not None:
                composition.learning_collector.start()
            return_code = application.exec()
        finally:
            if composition is not None:
                closed = bool(composition.close())
        clean = return_code == 0 and closed
        if composition is not None:
            _write_end_evidence(root, composition, clean=clean, smoke=smoke)
        return clean


def child(root: Path, *, smoke: bool, crypto_monitor_root: Path | None = None,
          full_session: bool = False, native_sizing: bool = False,
          warrior_library: bool = False) -> int:
    _validate_library_selection(native_sizing=native_sizing, warrior_library=warrior_library)
    crypto_monitor_root = _crypto_monitor_root(crypto_monitor_root, smoke=smoke)
    receipt = _claim_fresh_root(root, native_sizing=native_sizing, warrior_library=warrior_library)
    try:
        env = build_environment(os.environ, root, smoke=smoke, native_sizing=native_sizing)
        # A direct child invocation cannot smuggle arbitrary paths/options.
        os.environ.clear()
        os.environ.update(env)
        for name in ("home", "appdata", "localappdata", "config", "cache", "tmp", "db", "research"):
            (root / name).mkdir()
        validate_configuration(env, native_sizing=native_sizing)
        _write_receipt(receipt, state="SMOKE" if smoke else "ACTIVE", native_sizing=native_sizing, warrior_library=warrior_library)
        if smoke:
            from tools.atlas_pr161_offline_network_guard import deny_python_network
            guard = deny_python_network()
        else:
            guard = nullcontext()
        with guard:
            clean = _desktop(root, smoke=smoke, crypto_monitor_root=crypto_monitor_root,
                             full_session=full_session, native_sizing=native_sizing, warrior_library=warrior_library)
        _write_receipt(receipt, state="CLOSED" if clean else "CLOSE_UNVERIFIED", native_sizing=native_sizing, warrior_library=warrior_library)
        print("CONTROLLED_PAPER_CLOSE=" + ("CLEAN" if clean else "UNVERIFIED"), flush=True)
        return 0 if clean else 1
    except BaseException:
        _write_receipt(receipt, state="FAILED", native_sizing=native_sizing, warrior_library=warrior_library)
        raise


def _source(credentials_file: Path) -> dict[str, str]:
    from dotenv import dotenv_values
    from app.configuration.environment import duplicate_dotenv_keys
    if not credentials_file.is_file():
        raise ControlledPaperError("EXPLICIT_CREDENTIALS_FILE_REQUIRED")
    duplicates = duplicate_dotenv_keys(credentials_file)
    if set(duplicates).intersection(CREDENTIAL_KEYS | {"LIVE_TRADING_ENABLED"}):
        raise ControlledPaperError("DUPLICATE_SCOPED_CREDENTIAL_SETTINGS")
    values = dotenv_values(credentials_file, interpolate=False)
    # Process settings explicitly override the selected file, never another .env.
    return {**{k: v for k, v in values.items() if v is not None}, **os.environ}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Validate settings only; no broker or GUI")
    mode.add_argument("--smoke", action="store_true", help="Offline real desktop open/close; never START")
    mode.add_argument("--run", action="store_true", help="Open fresh local PAPER test GUI; START is manual")
    mode.add_argument("--child-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--child-smoke", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--full-session", action="store_true",
                        help="Explicit 13-hour local PAPER session; existing risk and attempt limits unchanged")
    parser.add_argument("--native-sizing", action="store_true",
                        help="Separate bounded simulator trial using native account-based sizing; never authorizes broker orders")
    parser.add_argument("--warrior-library", action="store_true",
                        help="Explicit native Warrior library trial; requires --native-sizing; no model authority")
    parser.add_argument("--crypto-monitor-root", type=Path,
                        help="Optional existing crypto PAPER research directory; RUN read-only, never control workers")
    args = parser.parse_args(argv)
    try:
        _validate_library_selection(native_sizing=args.native_sizing, warrior_library=args.warrior_library)
        if args.child_root is not None:
            return child(args.child_root, smoke=args.child_smoke, crypto_monitor_root=args.crypto_monitor_root,
                         full_session=args.full_session, native_sizing=args.native_sizing,
                         warrior_library=args.warrior_library)
        monitor_root = _crypto_monitor_root(args.crypto_monitor_root, smoke=not args.run)
        if args.credentials_file is None:
            raise ControlledPaperError("EXPLICIT_CREDENTIALS_FILE_REQUIRED")
        source = _source(args.credentials_file)
        if args.check:
            with tempfile.TemporaryDirectory(prefix=PREFIX) as name:
                validate_configuration(build_environment(source, Path(name), native_sizing=args.native_sizing),
                                       native_sizing=args.native_sizing)
                if args.warrior_library:
                    from app.equity_overhaul.paper_experiment import create, load, CONTROLLED_FULL_SESSION_HOURS
                    path=Path(name)/"experiment"
                    create(path,profile=PROFILE,hours=CONTROLLED_FULL_SESSION_HOURS if args.full_session else 8,
                           controlled_full_session=args.full_session,controlled_native_sizing=True,
                           controlled_warrior_library=True)
                    _,spec=load(path/"experiment.json")
                    print("CONTROLLED_WARRIOR_FAMILIES="+str(len(spec["families"]["WARRIOR_MOMENTUM"])))
            print("CONTROLLED_PAPER_CONFIGURATION_VALIDATED")
            return 0
        root = Path(tempfile.mkdtemp(prefix=PREFIX)).resolve()
        validate_configuration(build_environment(source, root, native_sizing=args.native_sizing),
                               native_sizing=args.native_sizing)
        env = build_environment(source, root, smoke=args.smoke, native_sizing=args.native_sizing)
        print("CONTROLLED_PAPER_TEST_ROOT=" + str(root), flush=True)
        command = [sys.executable, "-m", MODULE, "--child-root", str(root)]
        if args.smoke:
            command.append("--child-smoke")
        if args.full_session:
            command.append("--full-session")
        if args.native_sizing:
            command.append("--native-sizing")
        if args.warrior_library:
            command.append("--warrior-library")
        if monitor_root is not None:
            command.extend(["--crypto-monitor-root", str(monitor_root)])
        try:
            return subprocess.run(
                command, cwd=root, env=env, check=False,
                timeout=SMOKE_TIMEOUT_SECONDS if args.smoke else None,
            ).returncode
        except subprocess.TimeoutExpired:
            # The parent kills the timed-out smoke worker. Its incomplete
            # receipt remains non-authoritative and the directory cannot resume.
            raise ControlledPaperError("OFFLINE_DESKTOP_SMOKE_TIMEOUT") from None
    except ControlledPaperError as exc:
        print("CONTROLLED_PAPER_BLOCKED=" + str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        # Never print credential payloads, SDK responses or arbitrary input.
        print("CONTROLLED_PAPER_FAILED=" + type(exc).__name__, file=sys.stderr)
        return 1
    finally:
        print("OPERATIONAL_START=NOT_AUTHORIZED", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
