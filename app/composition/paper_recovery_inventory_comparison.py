"""PR163 closed-world offline PAPER inventory and STOP reconciliation.

Consumes inert, previously validated exports plus explicit local recovery facts.
Neither source proves actual broker ownership; this is a discrepancy review,
not an account reader or execution authorization. All working-order roles
outside an exact, owned STOP are separately flagged, never silently ignored.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .paper_account_snapshot_contract import (
    OfflineAccountSnapshot,
    SnapshotWorkingOrder,
)


@dataclass(frozen=True, slots=True)
class LocalRecoveryPosition:
    symbol: str
    quantity: str


@dataclass(frozen=True, slots=True)
class LocalRecoveryStop:
    order_id: str
    symbol: str
    remaining_quantity: str
    lifecycle_id: str


def _quantity(raw: object) -> Decimal | None:
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and number >= 0 else None


def review_offline_recovery_inventory(
    *, snapshot: OfflineAccountSnapshot | None,
    local_positions: tuple[LocalRecoveryPosition, ...],
    local_stops: tuple[LocalRecoveryStop, ...],
    snapshot_contract_consistent: bool,
) -> dict[str, object]:
    """Compare closed-world records without using account or mutation ports."""
    issues: list[str] = []
    if snapshot is None or type(snapshot) is not OfflineAccountSnapshot:
        return _blocked(("ACCOUNT_SNAPSHOT_MISSING",))
    if snapshot_contract_consistent is not True:
        issues.append("ACCOUNT_CONTRACT_NOT_ESTABLISHED")
    if (snapshot.environment != "PAPER" or snapshot.positions_complete is not True
        or snapshot.working_orders_complete is not True
        or snapshot.source != "ACCOUNT_READ_ONLY_EXPORT"):
        issues.append("ACCOUNT_EXPORT_NOT_VERIFIED")
    if not isinstance(local_positions, tuple) or not isinstance(local_stops, tuple):
        return _blocked(("LOCAL_RECOVERY_INPUT_INVALID",))
    if (any(type(p) is not LocalRecoveryPosition for p in local_positions)
        or any(type(o) is not LocalRecoveryStop for o in local_stops)):
        return _blocked(("LOCAL_RECOVERY_RECORD_INVALID",))

    def position_map(positions):
        seen = {}
        for item in positions:
            if not item.symbol or item.symbol in seen:
                issues.append("POSITION_IDENTITY_DUPLICATE_OR_MISSING")
            qty = _quantity(item.quantity)
            if qty is None:
                issues.append("POSITION_QUANTITY_INVALID")
            seen[item.symbol] = qty
        return seen

    account_positions = position_map(snapshot.positions)
    recovered_positions = position_map(local_positions)
    if set(account_positions) != set(recovered_positions):
        issues.append("POSITION_SCOPE_DIFFERENCE")
    for symbol in sorted(set(account_positions) | set(recovered_positions)):
        if (account_positions.get(symbol) is None
            or recovered_positions.get(symbol) is None
            or account_positions.get(symbol) != recovered_positions.get(symbol)):
            issues.append("POSITION_QUANTITY_DIFFERENCE")

    account_orders = snapshot.working_orders
    if any(type(order) is not SnapshotWorkingOrder for order in account_orders):
        return _blocked(("ACCOUNT_WORKING_ORDER_INVALID",))
    ids = [order.order_id for order in account_orders]
    if any(not item for item in ids) or len(ids) != len(set(ids)):
        issues.append("ACCOUNT_ORDER_IDENTITY_INVALID")
    # All live working orders matter, not just protective STOP orders.
    extras = [order for order in account_orders if order.role != "STOP"]
    if extras:
        issues.append("NON_STOP_WORKING_ORDERS_REQUIRE_REVIEW")
    account_stops = [order for order in account_orders if order.role == "STOP"]
    if any(order.side != "SELL" for order in account_stops):
        issues.append("STOP_SIDE_INVALID")
    local_ids = [stop.order_id for stop in local_stops]
    if any(not item for item in local_ids) or len(local_ids) != len(set(local_ids)):
        issues.append("LOCAL_STOP_IDENTITY_INVALID")

    def stop_identity(order):
        quantity = _quantity(order.remaining_quantity)
        if quantity is None or quantity == 0 or not order.symbol or not order.lifecycle_id:
            issues.append("STOP_RECORD_INVALID")
        return (order.order_id, order.symbol, str(quantity), order.lifecycle_id)

    account_keys = Counter(stop_identity(order) for order in account_stops)
    local_keys = Counter(stop_identity(order) for order in local_stops)
    if account_keys != local_keys:
        issues.append("STOP_OWNERSHIP_OR_QUANTITY_DIFFERENCE")

    for symbol in sorted(set(account_positions) | set(recovered_positions)):
        quantity = account_positions.get(symbol)
        stops = [s for s in account_stops if s.symbol == symbol]
        if quantity is None:
            issues.append("POSITION_STOP_COVERAGE_UNKNOWN")
        elif quantity > 0 and (
            len(stops) != 1 or _quantity(stops[0].remaining_quantity) != quantity
        ):
            issues.append("POSITION_STOP_COVERAGE_MISMATCH")
        elif quantity == 0 and stops:
            issues.append("FLAT_POSITION_HAS_STOP")
    if any(order.symbol not in account_positions for order in account_stops):
        issues.append("ORPHAN_STOP_WITHOUT_POSITION")

    return _blocked(tuple(dict.fromkeys(issues)), compared=True)


def _blocked(issues: tuple[str, ...], *, compared: bool = False) -> dict[str, object]:
    return {
        "mode": "OFFLINE_RECOVERY_INVENTORY_COMPARISON_ONLY",
        "closed_world_evidence_consistent": compared and not issues,
        "issues": issues,
        "account_source_authenticated": False,
        "order_ownership_authoritative": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "ACCOUNT_SOURCE_AUTHORITY_AND_RECONCILIATION_LEASE_REVIEW",
    }
