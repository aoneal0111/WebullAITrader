"""Guarded PR161 GUI-shell smoke test (NOT full desktop composition).

Runs the REAL MainWindow with in-memory state and reject-only broker/order
dependencies. Never invokes create_desktop_composition, dotenv, Webull SDK,
PAPER gateway, operational capture, or real account credentials.

This is a Qt shell test: full Atlas runtime integration is a later gate.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from tools.atlas_pr161_windows_worker_tree import WorkerProcessTree

MODULE = "tools.atlas_pr161_isolated_gui_shell"
MAX_WORKER_SECONDS = 60
MAX_RSS_MIB = 1024


def scrubbed_environment() -> dict[str, str]:
    forbidden = (
        "WEBULL_", "GROK_", "OPENAI_", "ALPACA_", "ANTHROPIC_",
        "ATLAS_", "AUTHORIZATION_DATABASE_PATH",
        "EXECUTION_DATABASE_PATH", "MARKET_EVENT_DATABASE_PATH",
        "EMERGENCY_STOP_DATABASE_PATH", "TRADING_ENVIRONMENT",
    )
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(forbidden)
        and not any(word in key.upper() for word in
                    ("SECRET", "TOKEN", "PASSWORD", "API_KEY", "ACCOUNT_ID"))
    }
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WEBULL_TRADING_ENVIRONMENT"] = "PAPER"
    env["LIVE_TRADING_ENABLED"] = "false"
    env["GROK_MODE"] = "OFF"
    env["ATLAS_GROK_PAPER_ENTRIES_ENABLED"] = "false"
    return env


def child(root: Path) -> int:
    if not root.is_dir() or not root.name.startswith("atlas-pr161-qt-shell-"):
        raise ValueError("DISPOSABLE_QT_ROOT_REQUIRED")
    os.chdir(root)
    print("GUI_SHELL_STAGE=ROOT_VALIDATED", flush=True)
    from tools.atlas_pr161_offline_network_guard import deny_python_network

    with deny_python_network():
        from PySide6.QtCore import QSettings, QTimer
        from PySide6.QtWidgets import QApplication
        from app.operations_core import ApplicationStateStore, OperationsBus
        from app.composition.desktop_runtime import create_desktop_runtime_service
        from app.composition.runtime_mode import RuntimeMode
        from app.gui.main_window import MainWindow
        from app.services.trading_service import TradingService
        from tools.atlas_pr161_reject_only_desktop_dependencies import (
            reject_only_dependencies,
        )

        print("GUI_SHELL_STAGE=IMPORTS_COMPLETE", flush=True)
        application = QApplication.instance() or QApplication(["atlas-pr161-gui-shell"])
        print("GUI_SHELL_STAGE=QAPPLICATION_CREATED", flush=True)
        application.setQuitOnLastWindowClosed(True)
        bus = OperationsBus()
        state_store = ApplicationStateStore(bus)
        print("GUI_SHELL_STAGE=STATE_CREATED", flush=True)
        driver, placement, cancellation = reject_only_dependencies()
        runtime = create_desktop_runtime_service(
            bus, driver_factory=driver, runtime_mode=RuntimeMode.PAPER,
        )
        trading = TradingService(placement, cancellation)
        print("GUI_SHELL_STAGE=REJECT_ONLY_RUNTIME_CREATED", flush=True)
        settings = QSettings(str(root / "qt-settings.ini"), QSettings.Format.IniFormat)
        print("GUI_SHELL_STAGE=QT_SETTINGS_CREATED", flush=True)
        window = MainWindow(
            bus, state_store, runtime,
            # OrdersPage requires both trading service and command factory,
            # or neither. Pass neither for a visibly disabled order entry.
            # The reject-only TradingService remains available to test its
            # boundary but is not exposed to interactive Qt widgets.
            trading_service=None,
            order_command_factory=None,
            settings=settings,
            warrior_forward_sidecar=None,
            asset_modules=None,
        )
        if window.orders._trading_service is not None:
            raise RuntimeError("ORDER_PAGE_NOT_DISABLED")
        if window.orders._order_command_factory is not None:
            raise RuntimeError("ORDER_FACTORY_NOT_DISABLED")
        print("GUI_SHELL_STAGE=MAIN_WINDOW_CONSTRUCTED", flush=True)
        window.show()
        print("GUI_SHELL_STAGE=MAIN_WINDOW_SHOWN", flush=True)
        state = {"gui_event_processed": False, "gui_closed": False}
        def check_and_close():
            state["gui_event_processed"] = bool(window.isVisible())
            window.close()
            state["gui_closed"] = not window.isVisible()
            application.quit()
        QTimer.singleShot(150, check_and_close)
        QTimer.singleShot(5000, application.quit)
        result = application.exec()
        print("GUI_SHELL_STAGE=QT_EVENT_LOOP_FINISHED", flush=True)
        closed = bool(state["gui_closed"])
        assert runtime.close(timeout_seconds=1.0)
        print("GUI_SHELL_QT_EVENT_PROCESSED=" + str(state["gui_event_processed"]), flush=True)
        print("GUI_SHELL_WINDOW_CLOSED=" + str(closed), flush=True)
        print("GUI_SHELL_BROKER_DRIVER_ATTEMPTS=" + str(driver.attempts), flush=True)
        print("GUI_SHELL_ORDER_PLACEMENT_ATTEMPTS=" + str(placement.attempts), flush=True)
        print("GUI_SHELL_ORDER_CANCELLATION_ATTEMPTS=" + str(cancellation.attempts), flush=True)
        if result != 0 or not closed or not state["gui_event_processed"]:
            return 1
        if driver.attempts or placement.attempts or cancellation.attempts:
            return 1
    return 0


def run_parent(deadline_seconds: int, rss_limit_mib: int) -> dict:
    if not 10 <= deadline_seconds <= MAX_WORKER_SECONDS:
        raise ValueError("INVALID_WATCHDOG")
    if not 256 <= rss_limit_mib <= MAX_RSS_MIB:
        raise ValueError("INVALID_RSS_LIMIT")
    started = time.monotonic()
    outcome = {
        "status": "BLOCKED",
        "full_atlas_composition_started": False,
        "operational_db_opened": False,
        "broker_connected": False,
        "trading_authorized": False,
        "gui_shell_only": True,
    }
    with tempfile.TemporaryDirectory(prefix="atlas-pr161-qt-shell-") as directory:
        root = Path(directory)
        child_process = subprocess.Popen(
            [sys.executable, "-m", MODULE, "--child-root", str(root)],
            env=scrubbed_environment(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        watcher = WorkerProcessTree(child_process.pid)
        stop_reason = None
        max_rss = 0
        observed = False
        try:
            while child_process.poll() is None:
                if time.monotonic() - started > deadline_seconds:
                    stop_reason = "WATCHDOG_EXPIRED"
                    watcher.terminate(child_process)
                    break
                try:
                    rss, _ = watcher.snapshot()
                except (RuntimeError, OSError):
                    if child_process.poll() is None:
                        stop_reason = "RSS_UNAVAILABLE"
                        watcher.terminate(child_process)
                    break
                observed = True
                max_rss = max(rss, max_rss)
                if rss > rss_limit_mib * 1048576:
                    stop_reason = "RSS_LIMIT"
                    watcher.terminate(child_process)
                    break
                time.sleep(0.05)
            stdout, stderr = child_process.communicate(timeout=5)
        except BaseException:
            watcher.terminate(child_process)
            raise
        lines = stdout.splitlines()
        def field(label: str) -> str | None:
            prefix = label + "="
            return next((line[len(prefix):] for line in lines
                         if line.startswith(prefix)), None)
        outcome.update({
            "worker_exit": child_process.returncode,
            "worker_stderr_present": bool(stderr),
            "worker_error_class": field("GUI_SHELL_ERROR_CLASS"),
            "worker_error_origin": field("GUI_SHELL_ERROR_ORIGIN"),
            "last_child_stage": next((line.partition("=")[2] for line in reversed(lines)
                                if line.startswith("GUI_SHELL_STAGE=")), None),
            "rss_mib_peak": round(max_rss / 1048576, 2),
            "memory_observed": observed,
            "failure_reason": stop_reason,
            "qt_event_processed": field("GUI_SHELL_QT_EVENT_PROCESSED") == "True",
            "window_closed": field("GUI_SHELL_WINDOW_CLOSED") == "True",
            "broker_driver_attempts": field("GUI_SHELL_BROKER_DRIVER_ATTEMPTS"),
            "order_placement_attempts": field("GUI_SHELL_ORDER_PLACEMENT_ATTEMPTS"),
            "order_cancellation_attempts": field("GUI_SHELL_ORDER_CANCELLATION_ATTEMPTS"),
        })
        outcome["status"] = (
            "PASS" if stop_reason is None and observed and
            child_process.returncode == 0 and
            outcome["qt_event_processed"] and outcome["window_closed"] and
            all(outcome[key] == "0" for key in (
                "broker_driver_attempts", "order_placement_attempts",
                "order_cancellation_attempts",
            )) else "BLOCKED"
        )
    outcome["temporary_root_deleted"] = True
    outcome["elapsed_seconds"] = round(time.monotonic()-started, 2)
    return outcome


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--watchdog-seconds", type=int, default=45)
    parser.add_argument("--rss-limit-mib", type=int, default=768)
    args = parser.parse_args()
    if args.child_root:
        try:
            return child(args.child_root)
        except BaseException as error:
            print("GUI_SHELL_ERROR_CLASS=" + type(error).__name__, flush=True)
            from traceback import extract_tb
            frames = extract_tb(error.__traceback__)
            allowed = {"main_window.py", "runtime_service.py", "state_store.py",
                       "isolated_gui_shell.py", "asset_navigation.py",
                       "dashboard.py", "qt_state_bridge.py", "theme.py"}
            origin = next((frame for frame in reversed(frames)
                           if Path(frame.filename).name in allowed), None)
            if origin is not None:
                print("GUI_SHELL_ERROR_ORIGIN=" + Path(origin.filename).name
                      + ":" + str(origin.lineno), flush=True)
            return 1
    try:
        outcome = run_parent(args.watchdog_seconds, args.rss_limit_mib)
    except Exception as error:
        # No arbitrary exception messages or stderr emitted to console.
        outcome = {"status": "BLOCKED", "failure_class": type(error).__name__,
                   "full_atlas_composition_started": False}
    print(json.dumps(outcome, sort_keys=True, indent=2), flush=True)
    return 0 if outcome["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
