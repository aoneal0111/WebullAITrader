"""PR163 non-authorizing recovery command-graph boundary.

Only opens existing disposable PAPER databases in immutable inspection mode.
There is deliberately no lease issuance, mutation toggle, or live entrypoint.
"""
from __future__ import annotations

from pathlib import Path

from .command_composition import (
    PaperTradingCommandComposition,
    create_paper_trading_command_composition,
)


def open_recovery_inspection_composition(
    *, database_path: str | Path,
) -> PaperTradingCommandComposition:
    """Create only a strictly read-only, non-mutating PAPER inspection graph."""
    candidate = Path(database_path)
    if (not candidate.is_absolute()
        or candidate.name != "recovery.sqlite3"
        or not candidate.parent.is_dir()
        or candidate.parent.is_symlink()
        or not candidate.parent.name.startswith("atlas-pr163-recovery-")
        or candidate.is_symlink()
        or not candidate.is_file()):
        raise ValueError("PR163_EXISTING_DISPOSABLE_RECOVERY_STORE_REQUIRED")
    with candidate.open("rb") as source:
        if source.read(16) != b"SQLite format 3\\x00":
            raise ValueError("PR163_RECOVERY_SQLITE_HEADER_REQUIRED")
    composition = create_paper_trading_command_composition(
        persistence_path=str(candidate),
        order_mutations_enabled=False,
        store_read_only=True,
    )
    if composition.gateway.order_mutations_enabled is not False:
        composition.close()
        raise RuntimeError("PR163_RECOVERY_MUTATION_BOUNDARY_FAILED")
    return composition
