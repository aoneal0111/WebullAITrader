"""PR161 operational PAPER readiness: deliberately NON-AUTHORIZING source preflight.

Reads only repository source files, never imports app modules or loads local
configuration, env files, databases, broker credentials, or GUI. A PASS means
only that known safety boundaries are still present in source. It is NOT
permission to start Atlas, open the production capture, or place orders.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REQUIRED_SOURCE_MARKERS = (
    ("gui_dotenv_boundary", "app/gui/app.py", "load_dotenv(override=False)"),
    ("gui_paper_owner_lease", "app/gui/app.py", "acquire_runtime_ownership("),
    ("gui_constructs_real_composition", "app/gui/app.py", "create_desktop_composition("),
    ("default_paper_gateway", "app/composition/desktop.py",
     "create_paper_trading_command_composition("),
    ("paper_history_reconciliation", "app/composition/desktop.py",
     "position_projection.reconcile_from_paper_orders("),
    ("paper_protection_reconciliation", "app/composition/desktop.py",
     "reconcile_protection=autonomous_paper_bridge.reconcile_protection"),
    ("paper_working_buy_quarantine", "app/composition/desktop.py",
     "quarantine_working_buys("),
    ("paper_capture_path", "app/composition/desktop.py",
     "operational_configuration.warrior_forward_capture_path"),
    ("report_worker_shutdown", "app/composition/desktop_lifecycle.py",
     "warrior_forward_sidecar.stop"),
    ("runtime_close", "app/composition/desktop_lifecycle.py",
     "composition.runtime_service.close("),
    ("recovery_cancel", "app/strategies/warrior_momentum/desktop_sidecar.py",
     "self._bar_recovery_cancel.set()"),
    ("streamed_bar_recovery", "app/strategies/warrior_momentum/desktop_sidecar.py",
     "records_for_bar_recovery("),
)
# These are order-mutating operations invoked during *construction* of the
# default PAPER desktop. Their existence requires a separate reject-only
# behavioral gate; this preflight cannot prove whether they would execute.
POTENTIAL_STARTUP_MUTATIONS = (
    ("working_buy_quarantine_cancellation", "app/equity_overhaul/admission.py",
     "self.service.cancel_order(request)"),
    ("correlated_exit_cancellation", "app/strategies/warrior_momentum/autonomous_paper.py",
     "self.trading_service.cancel_order("),
    ("startup_quarantine_invocation", "app/composition/desktop.py",
     "qualified_equity_service.quarantine_working_buys("),
    ("startup_protection_reconciliation", "app/composition/desktop.py",
     "reconcile_protection=autonomous_paper_bridge.reconcile_protection"),
)


def inspect(root: Path) -> dict[str, object]:
    root = root.resolve(strict=True)
    missing = []
    for name, relative, marker in REQUIRED_SOURCE_MARKERS:
        candidate = root / relative
        if not candidate.is_file():
            missing.append(name)
            continue
        try:
            source = candidate.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            missing.append(name)
            continue
        if marker not in source:
            missing.append(name)
    startup_mutation_evidence = []
    for name, relative, marker in POTENTIAL_STARTUP_MUTATIONS:
        candidate = root / relative
        try:
            present = marker in candidate.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            present = False
        if present:
            startup_mutation_evidence.append(name)
    return {
        "source_boundaries_present": not missing,
        "missing_boundary_ids": sorted(missing),
        "source_boundaries_checked": len(REQUIRED_SOURCE_MARKERS),
        "potential_startup_order_mutations": sorted(startup_mutation_evidence),
        "startup_order_mutation_gate": "NOT_SAFE_TO_EXERCISE_WITH_REAL_ACCOUNT",
        "isolation_integration_previous_result": "MUST_VERIFY_SEPARATELY",
        "real_paper_gateway_exercised": False,
        "production_capture_opened": False,
        "broker_connected": False,
        "account_inventory_verified": False,
        "stop_reconciliation_with_real_orders_verified": False,
        "live_trading_authorized": False,
        "paper_entries_authorized": False,
        "safe_to_start_operational_atlas": False,
        "safe_to_merge_pr": False,
        "next_gate": "CONTROLLED_OFFLINE_PAPER_EXECUTION_AND_RECONCILIATION",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        result = inspect(args.repo)
    except (ValueError, OSError):
        result = {
            "source_boundaries_present": False,
            "missing_boundary_ids": ["REPOSITORY_NOT_READABLE"],
            "safe_to_start_operational_atlas": False,
            "safe_to_merge_pr": False,
        }
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["source_boundaries_present"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
