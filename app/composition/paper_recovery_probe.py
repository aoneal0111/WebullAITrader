"""Existing-database, disposable-only PAPER recovery probe.

This is a verification seam for restored local orders, not an operational
startup permit. It refuses broker drivers, trading strategies and any database
outside a dedicated disposable test directory. Always aborts desktop startup.
"""
from __future__ import annotations

from pathlib import Path

from .paper_startup_inspection import PaperStartupInspectionComplete


def probe_disposable_paper_recovery(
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
    if (runtime_mode != "PAPER" or environment != "PAPER"
        or live_trading_enabled or warrior_enabled or scalper_enabled
        or driver_factory is not None or placement_runtime is not None
        or cancellation_runtime is not None or order_book is not None):
        raise ValueError("RECOVERY_PROBE_SAFE_PAPER_CONFIGURATION_REQUIRED")
    if path is None:
        raise ValueError("RECOVERY_PROBE_DISPOSABLE_DATABASE_REQUIRED")
    candidate = Path(path)
    if (not candidate.is_absolute() or candidate.name != "recovery.sqlite3"
        or not candidate.parent.is_dir() or candidate.parent.is_symlink()
        or not candidate.parent.name.startswith("atlas-pr163-recovery-")
        or candidate.is_symlink() or not candidate.is_file()):
        raise ValueError("RECOVERY_PROBE_EXISTING_DISPOSABLE_DATABASE_REQUIRED")

    # An arbitrary existing file is never opened as SQLite. This is an explicitly
    # local test-copy boundary; it must never target an account database.
    with candidate.open("rb") as source:
        if source.read(16) != b"SQLite format 3\x00":
            raise ValueError("RECOVERY_PROBE_SQLITE_DATABASE_REQUIRED")

    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    from tools.atlas_pr163_readonly_reconciliation import inspect_paper_order_book

    commands = create_paper_trading_command_composition(
        persistence_path=str(candidate),
        order_mutations_enabled=False,
        store_read_only=True,
    )
    try:
        if commands.gateway.order_mutations_enabled is not False:
            raise RuntimeError("RECOVERY_PROBE_MUTATION_FIREWALL_NOT_ACTIVE")
        report = inspect_paper_order_book(
            commands.order_book, position_quantity_source=lambda _symbol: 0,
        )
        report.update({
            "mode": "EXISTING_DISPOSABLE_PAPER_RECOVERY_PROBE",
            "desktop_composition_constructed": False,
            "account_position_source_used": False,
            "order_mutations_authorized": False,
            "operational_start_authorized": False,
            "paper_entries_authorized": False,
            "broker_connected": False,
        })
    finally:
        commands.close()
    raise PaperStartupInspectionComplete(report)
