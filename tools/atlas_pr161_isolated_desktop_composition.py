"""Isolated PR161 full desktop-composition and Qt smoke.

Never import app.gui.app, load a dotenv file, instantiate default Webull
driver, or use production storage. Runs inside a scrubbed subprocess and
disposable working directory. Uses explicitly injected reject-only driver,
placement and cancellation runtimes; production PAPER gateway is not built.

Only tests composition construction and Qt-shell lifecycle, not actual
trading readiness or live/paper execution.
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

from tools.atlas_pr161_isolated_gui_shell import scrubbed_environment
from tools.atlas_pr161_windows_worker_tree import WorkerProcessTree

MODULE = "tools.atlas_pr161_isolated_desktop_composition"
ALLOWED_ROOT_PREFIX = "atlas-pr161-full-composition-"


def close_qt_window_if_valid(window: object | None, is_valid) -> None:
    """Do not access Qt wrappers already destroyed by WA_DeleteOnClose."""
    if window is not None and is_valid(window) and window.isVisible():
        window.close()


def worker(root: Path) -> int:
    if not root.is_dir() or root.is_symlink() or not root.name.startswith(ALLOWED_ROOT_PREFIX):
        raise ValueError("ISOLATED_ROOT_REQUIRED")
    os.chdir(root)
    from tools.atlas_pr161_offline_network_guard import deny_python_network
    from tools.atlas_pr161_desktop_isolated_config import (
        isolated_config, validate_isolation,
    )
    settings = isolated_config(root)
    result = validate_isolation(settings, root)
    if not result["config_valid"]:
        raise ValueError("ISOLATED_CONFIG_INVALID")

    print("COMPOSITION_STAGE=CONFIGURATION_VALIDATED", flush=True)
    with deny_python_network():
        from PySide6.QtCore import QSettings, QTimer
        from PySide6.QtWidgets import QApplication
        from shiboken6 import isValid as qt_object_is_valid
        from app.configuration.loader import load_configuration
        from app.composition.desktop_runtime_config import DesktopRuntimeConfiguration
        from app.composition.runtime_mode import RuntimeMode
        from app.gui.main_window import MainWindow
        from tools.atlas_pr161_reject_only_desktop_dependencies import (
            reject_only_dependencies,
        )
        import app.composition.desktop as desktop_module

        configuration = load_configuration(env=settings)
        # Patch the desktop composition's own configuration binding only.
        # The child process contains no Webull credentials and no .env load.
        original_load = desktop_module.load_configuration
        desktop_module.load_configuration = lambda: configuration
        print("COMPOSITION_STAGE=CONFIGURATION_LOADED", flush=True)
        print("COMPOSITION_STAGE=QAPPLICATION_STARTING", flush=True)
        app = QApplication.instance() or QApplication(["atlas-pr161-isolated-full"])
        app.setQuitOnLastWindowClosed(True)
        print("COMPOSITION_STAGE=QAPPLICATION_CREATED", flush=True)
        driver, placement, cancellation = reject_only_dependencies()
        composition = None
        window = None
        try:
            print("COMPOSITION_STAGE=COMPOSITION_STARTING", flush=True)
            composition = desktop_module.create_desktop_composition(
                driver_factory=driver,
                configuration=DesktopRuntimeConfiguration(runtime_mode=RuntimeMode.PAPER),
                placement_runtime=placement,
                cancellation_runtime=cancellation,
                paper_persistence_path=root / "db" / "isolated-paper-execution.sqlite3",
            )
            print("COMPOSITION_STAGE=COMPOSED", flush=True)
            if composition.paper_trading_commands is not None:
                raise RuntimeError("PAPER_GATEWAY_WAS_CONSTRUCTED")
            if composition.autonomous_paper_bridge is not None:
                raise RuntimeError("AUTONOMOUS_BRIDGE_WAS_CONSTRUCTED")
            if composition.runtime_service.is_active:
                raise RuntimeError("BROKER_RUNTIME_WAS_STARTED")
            # The UI order page must have neither execution dependency.
            window = MainWindow(
                composition.bus,
                composition.state_store,
                composition.runtime_service,
                trading_service=None,
                order_command_factory=None,
                warrior_forward_sidecar=None,
                asset_modules=None,
                settings=QSettings(str(root / "qt.ini"), QSettings.Format.IniFormat),
            )
            if window.orders._trading_service is not None:
                raise RuntimeError("UI_ORDER_ENTRY_ENABLED")
            print("COMPOSITION_STAGE=GUI_CONSTRUCTED", flush=True)
            window.show()
            state = {"processed": False, "closed": False}
            def close_window():
                state["processed"] = bool(window.isVisible())
                window.close()
                state["closed"] = not window.isVisible()
                app.quit()
            QTimer.singleShot(150, close_window)
            QTimer.singleShot(5000, app.quit)
            event_result = app.exec()
            print("COMPOSITION_STAGE=QT_EVENT_LOOP_FINISHED", flush=True)
            if event_result != 0 or not state["processed"] or not state["closed"]:
                raise RuntimeError("GUI_LIFECYCLE_INCOMPLETE")
            print("COMPOSITION_GUI_PROCESSED=True", flush=True)
            print("COMPOSITION_GUI_CLOSED=True", flush=True)
            print("COMPOSITION_BROKER_ATTEMPTS=" + str(driver.attempts), flush=True)
            print("COMPOSITION_PLACEMENT_ATTEMPTS=" + str(placement.attempts), flush=True)
            print("COMPOSITION_CANCELLATION_ATTEMPTS=" + str(cancellation.attempts), flush=True)
            if driver.attempts or placement.attempts or cancellation.attempts:
                raise RuntimeError("DISPATCH_ATTEMPTED")
        finally:
            try:
                # MainWindow sets WA_DeleteOnClose: after close(), its Python
                # wrapper may remain even though the Qt C++ instance is gone.
                # A stale-wrapper isVisible() call raises RuntimeError and
                # previously masked the actual composition shutdown outcome.
                close_qt_window_if_valid(window, qt_object_is_valid)
                if composition is not None:
                    if not composition.close(timeout_seconds=5.0):
                        raise RuntimeError("COMPOSITION_CLOSE_INCOMPLETE")
            finally:
                desktop_module.load_configuration = original_load
        print("COMPOSITION_STAGE=CLOSED", flush=True)
    return 0


def classify_child_stderr(stderr: str) -> dict[str, object]:
    """Summarize stderr without copying paths, identifiers or exception text.

    Qt offscreen plugins routinely emit benign capability warnings. Unknown
    output remains visible as a *count*, never as arbitrary stderr content,
    and prevents a clean release-gate PASS.
    """
    messages = [line.strip() for line in stderr.splitlines() if line.strip()]
    expected = (
        "This plugin does not support propagateSizeHints()",
        "This plugin does not support raise()",
        "This plugin does not support grabbing the keyboard",
    )
    # These two messages are emitted together by the PySide6 Qt offscreen
    # platform when a wheel does not bundle the legacy Qt font directory.
    # Only the exact known explanatory text and a constrained missing-font
    # directory warning are recognized. No arbitrary font warning is exempt.
    qt_no_bundled_fonts = (
        "Note that Qt no longer ships fonts. Deploy some "
        "(from https://dejavu-fonts.github.io/) or switch to fontconfig."
    )
    def known_missing_qt_font_directory(line: str) -> bool:
        prefix = "QFontDatabase: Cannot find font directory "
        if not line.startswith(prefix) or len(line) > 512:
            return False
        directory = line[len(prefix):].rstrip(".")
        normalized = directory.replace("\\", "/").lower()
        return (
            normalized.endswith("/fonts")
            and ("pyside6/" in normalized or "/qt/" in normalized)
            and not any(char in directory for char in ("\\n", "\\r", "\\x00"))
        )

    def known_qt_font_explanation(line: str) -> bool:
        # Qt documentation has shipped minor whitespace/URL spelling
        # variants. Match only the complete warning with this fixed wording;
        # never exempt arbitrary fontconfig or other stderr diagnostics.
        import re
        return bool(re.fullmatch(
            r"Note that Qt no longer ships fonts\.\s+Deploy some\s+"
            r"\(from\s+https?://dejavu-fonts\.github\.io/?(?: for example|, for example)?\)"
            r"\s+or switch to fontconfig\.?",
            line,
        ))

    known_font_warnings = [
        line for line in messages
        if known_qt_font_explanation(line) or known_missing_qt_font_directory(line)
    ]
    benign = sum(line in expected for line in messages)
    # Fixed, coarse taxonomy: do not echo source strings, path fragments,
    # secret-bearing values, prefixes of arbitrary lines, or hashes.
    def shape(line: str) -> str:
        if line.startswith("This plugin does not support "):
            return "QT_PLUGIN_UNRECOGNIZED_CAPABILITY"
        if line.startswith("qt.qpa."):
            return "QT_PLATFORM_DIAGNOSTIC"
        if line.startswith("QStandardPaths:"):
            return "QT_STANDARD_PATHS_DIAGNOSTIC"
        if line.startswith("QFont") or line.startswith("qt.qpa.fonts:"):
            return "QT_FONT_DIAGNOSTIC"
        if line.startswith("QObject::") or line.startswith("QThread:"):
            return "QT_OBJECT_LIFECYCLE_DIAGNOSTIC"
        if line.startswith("RuntimeWarning:") or line.startswith("UserWarning:"):
            return "PYTHON_WARNING"
        if line.startswith("WARNING:") or line.startswith("ERROR:"):
            return "APPLICATION_LOG_DIAGNOSTIC"
        return "UNCLASSIFIED"
    unknown = [
        line for line in messages
        if line not in expected
        and not known_qt_font_explanation(line)
        and not known_missing_qt_font_directory(line)
    ]
    groups: dict[str, int] = {}
    for line in unknown:
        label = shape(line)
        groups[label] = groups.get(label, 0) + 1

    def qt_font_phrase_mismatch(line: str) -> dict[str, object]:
        """Compare structure to known warning without exposing unknown text.

        No raw offsets, substrings, hashes, identifiers or arbitrary lengths.
        The comparison never changes whether stderr blocks the release gate.
        """
        from difflib import SequenceMatcher
        target = qt_no_bundled_fonts
        # Never calculate a detailed match profile for unrelated output.
        if not (
            line.startswith("Note that Qt no longer ships fonts")
            and line.endswith("fontconfig.")
            and "dejavu-fonts.github.io" in line
            and 90 <= len(line) <= 150
        ):
            return {}
        operations = SequenceMatcher(None, target, line, autojunk=False).get_opcodes()
        change_types = {"replace": 0, "insert": 0, "delete": 0}
        changed_chars = 0
        regions: set[str] = set()
        for operation, start, end, actual_start, actual_end in operations:
            if operation == "equal":
                continue
            change_types[operation] += 1
            changed_chars += max(end - start, actual_end - actual_start)
            regions.add(
                "START" if start < 35 else
                "URL_SECTION" if start < 92 else "END"
            )
        return {
            "matches_expected_exactly": line == target,
            "relative_length": (
                "SAME" if len(line) == len(target) else
                "LONGER" if len(line) > len(target) else "SHORTER"
            ),
            "change_operations": change_types,
            "changed_characters_band": (
                "NONE" if not changed_chars else
                "ONE" if changed_chars == 1 else
                "TWO_TO_FOUR" if changed_chars <= 4 else
                "FIVE_PLUS"
            ),
            "change_regions": sorted(regions),
        }

    def diagnostic_signature(line: str) -> dict[str, object]:
        # Fixed-width structural clues only. Never include raw text, fragments,
        # hashes, exact lengths, identifiers or arbitrary exception details.
        # All quantized counts are bounded to avoid identifying long secrets.
        length = len(line)
        if length < 32:
            length_band = "UNDER_32"
        elif length < 96:
            length_band = "32_TO_95"
        elif length < 256:
            length_band = "96_TO_255"
        else:
            length_band = "256_PLUS"
        known_markers = {
            "QT_FONT_SYSTEM": ("QFont", "qt.qpa.fonts:", "Fontconfig", "fontconfig"),
            "QT_PLATFORM": ("qt.qpa.", "QStandardPaths:", "QWindows", "QPlatform"),
            "QT_STYLE": ("QCss", "QStyle", "Could not parse stylesheet"),
            "QT_OBJECT": ("QObject::", "QThread:", "QWidget::"),
            "PYTHON_TRACE": ("Traceback (most recent", "File ", "Exception:", "Error:"),
            "LOG_LEVEL": ("INFO ", "DEBUG ", "WARNING ", "ERROR ", "CRITICAL "),
            "LOG_TIMESTAMP": ("2026-", "2025-"),
            "PATH_INDICATOR": ("\\\\", "/home/", "/Users/", ":\\\\"),
        }
        present_markers = sorted(
            label for label, needles in known_markers.items()
            if any(needle in line for needle in needles)
        )
        return {
            "category": shape(line),
            "length_band": length_band,
            "markers": present_markers,
            "multiline_fragment": line.lstrip().startswith(("at ", "  File ")),
            # Boolean-only probes of the expected Qt explanatory warning.
            # Never return a substring, a hash, a path or the actual message.
            "qt_font_mismatch": qt_font_phrase_mismatch(line),
            "qt_font_explanation_clues": {
                "starts_note_that": line.startswith("Note that "),
                "contains_no_longer_ships_fonts": "Qt no longer ships fonts" in line,
                "contains_deploy_some": "Deploy some" in line,
                "contains_dejavu_domain": "dejavu-fonts.github.io" in line,
                "contains_switch_to_fontconfig": "switch to fontconfig" in line,
                "ends_fontconfig_period": line.endswith("fontconfig."),
                "contains_qfont_database": "QFontDatabase" in line,
            } if shape(line) == "UNCLASSIFIED" and
                 ("fontconfig" in line or "QFont" in line) else {},
        }

    return {
        "stderr_line_count": len(messages),
        "qt_offscreen_warning_count": benign,
        "known_qt_font_warning_count": len(known_font_warnings),
        "known_qt_font_directory_count": sum(known_missing_qt_font_directory(line) for line in messages),
        "known_qt_font_explanation_count": sum(known_qt_font_explanation(line) for line in messages),
        "unknown_stderr_line_count": len(unknown),
        "unknown_stderr_categories": groups,
        "unknown_stderr_signatures": [diagnostic_signature(line) for line in unknown[:8]],
        "unknown_stderr_signatures_truncated": len(unknown) > 8,
    }


def run_parent(watchdog_seconds: int, rss_limit_mib: int) -> dict:
    if not 15 <= watchdog_seconds <= 120 or not 256 <= rss_limit_mib <= 1024:
        raise ValueError("INVALID_LIMITS")
    result = {
        "status": "BLOCKED", "full_desktop_composition_tested": True,
        "operational_atlas_started": False, "broker_connected": False,
        "trading_authorized": False, "production_capture_opened": False,
    }
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=ALLOWED_ROOT_PREFIX) as root_name:
        root = Path(root_name)
        env = scrubbed_environment()
        env["HOME"] = str(root)
        env["USERPROFILE"] = str(root)
        env["APPDATA"] = str(root / "appdata")
        env["LOCALAPPDATA"] = str(root / "localappdata")
        child = subprocess.Popen(
            [sys.executable, "-m", MODULE, "--child-root", str(root)],
            cwd=str(Path(__file__).resolve().parents[1]), env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        watcher = WorkerProcessTree(child.pid)
        peak = 0
        observed = False
        failure = None
        try:
            while child.poll() is None:
                if time.monotonic() - start > watchdog_seconds:
                    failure = "WATCHDOG_EXPIRED"
                    watcher.terminate(child)
                    break
                try:
                    current, _ = watcher.snapshot()
                except (OSError, RuntimeError):
                    if child.poll() is None:
                        failure = "MEMORY_UNAVAILABLE"
                        watcher.terminate(child)
                    break
                observed = True
                peak = max(peak, current)
                if current > rss_limit_mib * 1048576:
                    failure = "RSS_LIMIT"
                    watcher.terminate(child)
                    break
                time.sleep(0.05)
            stdout, stderr = child.communicate(timeout=5)
        except BaseException:
            watcher.terminate(child)
            raise
        lines = stdout.splitlines()
        def field(name: str):
            prefix = name + "="
            return next((line[len(prefix):] for line in lines if line.startswith(prefix)), None)
        last_stage = next((line.partition("=")[2] for line in reversed(lines)
                           if line.startswith("COMPOSITION_STAGE=")), None)
        result.update(classify_child_stderr(stderr))
        result.update({
            "worker_exit": child.returncode,
            "stderr_present": bool(stderr),
            "error_class": field("COMPOSITION_ERROR_CLASS"),
            "error_origin": field("COMPOSITION_ERROR_ORIGIN"),
            "error_attribute": field("COMPOSITION_ERROR_ATTRIBUTE"),
            "last_stage": last_stage,
            "memory_observed": observed,
            "peak_rss_mib": round(peak / 1048576, 2),
            "failure_reason": failure,
            "qt_event_processed": field("COMPOSITION_GUI_PROCESSED") == "True",
            "window_closed": field("COMPOSITION_GUI_CLOSED") == "True",
            "broker_attempts": field("COMPOSITION_BROKER_ATTEMPTS"),
            "placement_attempts": field("COMPOSITION_PLACEMENT_ATTEMPTS"),
            "cancellation_attempts": field("COMPOSITION_CANCELLATION_ATTEMPTS"),
        })
        result["status"] = "PASS" if (
            failure is None and observed and child.returncode == 0
            and result["unknown_stderr_line_count"] == 0
            and last_stage == "CLOSED"
            and result["qt_event_processed"] and result["window_closed"]
            and all(result[key] == "0" for key in (
                "broker_attempts", "placement_attempts", "cancellation_attempts",
            ))
        ) else "BLOCKED"
    result["temporary_root_deleted"] = True
    result["elapsed_seconds"] = round(time.monotonic() - start, 2)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--watchdog-seconds", type=int, default=60)
    parser.add_argument("--rss-limit-mib", type=int, default=768)
    args = parser.parse_args()
    if args.child_root is not None:
        try:
            return worker(args.child_root)
        except BaseException as error:
            print("COMPOSITION_ERROR_CLASS=" + type(error).__name__, flush=True)
            from traceback import extract_tb
            origin = next((frame for frame in reversed(extract_tb(error.__traceback__))
                           if frame.filename.endswith(".py") and
                           ("app" in Path(frame.filename).parts or
                            "tools" in Path(frame.filename).parts)), None)
            if origin is not None:
                print("COMPOSITION_ERROR_ORIGIN=" + Path(origin.filename).name
                      + ":" + str(origin.lineno), flush=True)
            # Allowlist identifiers only; never emit a raw exception string.
            if isinstance(error, AttributeError) and getattr(error, "name", None) in {
                "load_configuration", "create_desktop_composition", "environment",
                "value", "close", "enabled", "evaluator", "runtime_mode",
                "paper_trading_commands", "trading_service", "symbol_intelligence",
            }:
                print("COMPOSITION_ERROR_ATTRIBUTE=" + error.name, flush=True)
            return 1
    try:
        result = run_parent(args.watchdog_seconds, args.rss_limit_mib)
    except BaseException as error:
        result = {"status": "BLOCKED", "error_class": type(error).__name__,
                  "operational_atlas_started": False}
    print(json.dumps(result, sort_keys=True, indent=2), flush=True)
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
