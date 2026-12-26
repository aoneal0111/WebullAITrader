"""PR163 offline account snapshot evidence contract; never an execution lease.

Accepts already-exported, inert records only. No imports of broker clients,
environment, storage, or order gateways. A complete-looking export is still
unverified until account provenance and broker ownership are independently
established. The output cannot authorize any order mutation or startup.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Sequence


@dataclass(frozen=True, slots=True)
class SnapshotPosition:
    symbol: str
    quantity: str


@dataclass(frozen=True, slots=True)
class SnapshotWorkingOrder:
    order_id: str
    symbol: str
    side: str
    role: str
    remaining_quantity: str
    lifecycle_id: str


@dataclass(frozen=True, slots=True)
class OfflineAccountSnapshot:
    account_ref: str
    environment: str
    snapshot_id: str
    captured_at: datetime
    positions_complete: bool
    working_orders_complete: bool
    positions_page_count: int
    working_orders_page_count: int
    positions: tuple[SnapshotPosition, ...]
    working_orders: tuple[SnapshotWorkingOrder, ...]
    source: str = "UNVERIFIED_OFFLINE_EXPORT"


def _quantity(raw: str) -> Decimal | None:
    try:
        quantity = Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return quantity if quantity.is_finite() and quantity >= 0 else None


def classify_offline_snapshot(
    snapshot: OfflineAccountSnapshot, *,
    expected_account_ref: str,
    evaluated_at: datetime,
    max_age_seconds: int = 30,
) -> dict[str, object]:
    """Return category-only diagnostics; identical records never confer authority."""
    problems: list[str] = []
    if not expected_account_ref or not snapshot.account_ref or snapshot.account_ref != expected_account_ref:
        problems.append("ACCOUNT_BINDING_UNVERIFIED")
    if snapshot.environment != "PAPER":
        problems.append("PAPER_ENVIRONMENT_UNVERIFIED")
    if not snapshot.snapshot_id.strip():
        problems.append("SNAPSHOT_ID_MISSING")
    if snapshot.source != "ACCOUNT_READ_ONLY_EXPORT":
        problems.append("SNAPSHOT_PROVENANCE_UNVERIFIED")
    if (evaluated_at.tzinfo is None or evaluated_at.utcoffset() is None
        or snapshot.captured_at.tzinfo is None
        or snapshot.captured_at.utcoffset() is None):
        problems.append("SNAPSHOT_CLOCK_UNVERIFIED")
    else:
        age = (evaluated_at - snapshot.captured_at).total_seconds()
        if age < 0 or age > max_age_seconds:
            problems.append("SNAPSHOT_STALE_OR_FUTURE")
    if not snapshot.positions_complete or snapshot.positions_page_count < 1:
        problems.append("POSITIONS_PAGINATION_INCOMPLETE")
    if not snapshot.working_orders_complete or snapshot.working_orders_page_count < 1:
        problems.append("WORKING_ORDERS_PAGINATION_INCOMPLETE")

    symbols = []
    for item in snapshot.positions:
        if not item.symbol.strip() or _quantity(item.quantity) is None:
            problems.append("POSITION_RECORD_INVALID")
        symbols.append(item.symbol)
    if any(count > 1 for count in Counter(symbols).values()):
        problems.append("DUPLICATE_POSITION_SYMBOL")

    ids = []
    for item in snapshot.working_orders:
        if (not item.order_id.strip() or not item.symbol.strip()
            or item.side not in ("BUY", "SELL")
            or item.role not in ("ENTRY", "STOP", "FIRST_TARGET", "OTHER")
            or not item.lifecycle_id.strip()
            or _quantity(item.remaining_quantity) is None
            or _quantity(item.remaining_quantity) == 0):
            problems.append("WORKING_ORDER_RECORD_INVALID")
        if item.role == "STOP" and item.side != "SELL":
            problems.append("STOP_ORDER_SIDE_INVALID")
        ids.append(item.order_id)
    if any(count > 1 for count in Counter(ids).values()):
        problems.append("DUPLICATE_WORKING_ORDER_ID")

    return {
        "mode": "OFFLINE_ACCOUNT_SNAPSHOT_CONTRACT_ONLY",
        "evidence_contract_consistent": not problems,
        "issues": tuple(dict.fromkeys(problems)),
        "position_records": len(snapshot.positions),
        "working_order_records": len(snapshot.working_orders),
        "authoritative_account_inventory_verified": False,
        "broker_order_ownership_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_READ_ONLY_ACCOUNT_EXPORT_PROVENANCE_REVIEW",
    }
