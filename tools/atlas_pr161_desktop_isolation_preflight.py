"""PR161 desktop launch isolation preflight (source-only, no imports of app).

Check known high-risk desktop creation paths before any full GUI launch.
This command never imports the GUI, loads dotenv, opens SQLite, starts
workers, connects to Webull or issues orders. Mark the desktop UNSAFE unless
explicit independent isolation has been verified. Never use a PASS here to
authorize trading or an operational GUI launch.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


REQUIRED_BOUNDARIES: tuple[tuple[str, str, str], ...] = (
    ("gui_loads_dotenv", "app/gui/app.py", "load_dotenv(override=False)"),
    ("gui_builds_composition", "app/gui/app.py", "create_desktop_composition("),
    ("gui_creates_asset_modules", "app/gui/app.py", "create_asset_modules(composition)"),
    ("paper_gateway_created_in_composition",
     "app/composition/desktop.py", "create_paper_trading_command_composition("),
    ("paper_gateway_replays_history",
     "app/composition/desktop.py", "paper_trading_commands.order_book.history()"),
    ("warrior_capture_binding",
     "app/composition/desktop.py",
     "storage_path=operational_configuration.warrior_forward_capture_path"),
    ("symbol_intelligence_activated_on_creation",
     "app/composition/desktop.py",
     "start_desktop_symbol_intelligence(symbol_intelligence_bundle)"),
    ("broker_capable_driver_factory",
     "app/composition/desktop_runtime.py",
     "return _broker_driver_factory("),
    ("crypto_paper_store_created",
     "app/composition/asset_modules.py",
     "paper = CryptoPaper(execution_path.with_name('crypto-paper.sqlite3'))"),
    ("startup_default_paper_runtime",
     "app/composition/desktop_runtime.py",
     "runtime_mode: RuntimeMode = RuntimeMode.PAPER"),
)


def audit_source_boundaries(repo_root: Path) -> dict:
    root = repo_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("REPOSITORY_DIRECTORY_REQUIRED")
    matches = {}
    for identifier, relative, literal in REQUIRED_BOUNDARIES:
        file = root / relative
        try:
            source = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            matches[identifier] = "UNKNOWN"
            continue
        matches[identifier] = "PRESENT" if literal in source else "UNKNOWN"
    return {
        "status": "REQUIRES_ISOLATION",
        "source_boundaries": matches,
        "unknown_boundaries": sorted(
            name for name, value in matches.items() if value == "UNKNOWN"
        ),
        "startup_risks": [
            "GUI_LOADS_DOTENV",
            "PAPER_GATEWAY_AND_ORDER_HISTORY",
            "WARrior_CAPTURE_DATABASE",
            "CRYPTO_PAPER_DATABASE",
            "BROKER_CAPABLE_RUNTIME",
            "SYMBOL_INTELLIGENCE_STARTUP",
        ],
        "required_before_full_gui": [
            "ISOLATE_ALL_WRITABLE_DATABASE_PATHS",
            "PROVE_NO_BROKER_NETWORK_AND_NO_ORDER_MUTATIONS",
            "DISABLE_AUTONOMOUS_ENTRIES_AT_DISPATCH_BOUNDARY",
            "VALIDATE_GUI_START_STOP_UNDER_PROCESS_TREE_WATCHDOG",
        ],
        "safe_to_launch_operational_gui": False,
        "operational_database_opened": False,
        "broker_connected": False,
        "atlas_started": False,
        "orders_mutated": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = audit_source_boundaries(args.repo_root)
    except (ValueError, OSError):
        result = {
            "status": "BLOCKED", "reason": "SOURCE_BOUNDARY_INSPECTION_FAILED",
            "safe_to_launch_operational_gui": False,
            "atlas_started": False,
        }
    print(json.dumps(result, indent=2, sort_keys=True), flush=True)
    return 0 if result["status"] == "REQUIRES_ISOLATION" and not result["unknown_boundaries"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
