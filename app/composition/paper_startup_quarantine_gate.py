"""Fail-closed startup boundary between BUY quarantine and STOP reconciliation.

This guard never decides whether quarantine succeeded. It requires the
existing production quarantine result, and prevents later order mutations
when that result is false or uncertain. No broker calls originate here.
"""
from __future__ import annotations

from collections.abc import Callable


def reconcile_protection_after_confirmed_quarantine(
    *,
    quarantine_ok: bool,
    close_commands: Callable[[], object],
    reconcile_protection: Callable[[], object],
) -> object:
    """Run protection reconciliation only after confirmed BUY quarantine."""
    if quarantine_ok is not True:
        close_commands()
        raise RuntimeError(
            "Unqualified working BUY cancellation is unconfirmed; desktop startup stopped"
        )
    try:
        return reconcile_protection()
    except BaseException:
        close_commands()
        raise
