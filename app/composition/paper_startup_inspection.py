"""Fail-closed, disposable-only inspection at Atlas' desktop startup entrypoint.

Never authorizes desktop construction or broker order reconciliation. The
inspection creates the genuine deterministic PAPER command gateway against an
explicitly isolated database, reads recovered local orders, then closes it.
No production capture, broker client, default launcher, or order mutation path
is opened. This is NOT an account-connected startup test.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class PaperStartupInspectionComplete(RuntimeError):
    """An inspection-only invocation has deliberately blocked normal startup."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        super().__init__("PAPER_STARTUP_INSPECTION_COMPLETE_OPERATIONAL_START_DENIED")


def inspect_disposable_paper_startup(
    path: str | Path | None, *,
    runtime_mode: str,
    environment: str,
    live_trading_enabled: bool,
    warrior_enabled: bool,
    scalper_enabled: bool,
    driver_factory: object,
    placement_runtime: object,
    cancellation_runtime: object,
    order_book: object,
) -> None:
    """Run a safe local gateway read, then always abort desktop construction.

    In particular, inspect-only mode cannot be switched on for an existing
    operational capture, supplied external order book, or broker-backed port.
    """
    if (runtime_mode != "PAPER" or environment != "PAPER"
        or live_trading_enabled or warrior_enabled or scalper_enabled
        or driver_factory is not None or placement_runtime is not None
        or cancellation_runtime is not None or order_book is not None):
        raise ValueError("INSPECTION_ONLY_SAFE_PAPER_CONFIGURATION_REQUIRED")
    if path is None:
        raise ValueError("INSPECTION_ONLY_DISPOSABLE_PATH_REQUIRED")
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.name != "inspection.sqlite3":
        raise ValueError("INSPECTION_ONLY_DISPOSABLE_PATH_REQUIRED")
    parent = candidate.parent
    if (not parent.is_dir() or parent.is_symlink()
        or not parent.name.startswith("atlas-pr163-inspection-")
        or candidate.is_symlink() or candidate.exists()):
        # No existing DB is opened, even if it is inside the disposable root.
        raise ValueError("INSPECTION_ONLY_FRESH_DISPOSABLE_DATABASE_REQUIRED")

    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    from tools.atlas_pr163_readonly_reconciliation import inspect_paper_order_book

    commands = create_paper_trading_command_composition(
        persistence_path=str(candidate), order_mutations_enabled=False,
    )
    try:
        # Do not trust the factory argument alone: verify the actual gateway
        # dispatch policy before reading restored orders or claiming isolation.
        if commands.gateway.order_mutations_enabled is not False:
            raise RuntimeError("INSPECTION_GATEWAY_MUTATION_FIREWALL_NOT_ACTIVE")
        report = inspect_paper_order_book(
            commands.order_book,
            position_quantity_source=lambda _symbol: 0,
        )
        report["desktop_composition_constructed"] = False
        report["paper_gateway_constructed"] = True
        report["inspection_database_disposable"] = True
        report["account_position_source_used"] = False
        report["operational_start_authorized"] = False
        report["paper_entries_authorized"] = False
    finally:
        commands.close()
    raise PaperStartupInspectionComplete(report)
