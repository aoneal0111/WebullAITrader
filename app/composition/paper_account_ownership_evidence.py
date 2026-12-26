"""PR163 offline account/STOP ownership comparison; never grants startup.

The inputs must be explicitly captured evidence, not live broker objects.
This module is an evidence classifier only. Unknown, stale, incomplete,
duplicate, or discrepant state is reported as blocked, with no order dispatch.
Even exact synthetic agreement cannot authorize a launcher or entries.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Mapping


def _quantity(value: object) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and result >= 0 else None


def compare_offline_paper_ownership(
    *, local_positions: Mapping[str, object],
    account_positions: Mapping[str, object],
    local_stops: Mapping[str, tuple[tuple[str, object], ...]],
    account_stops: Mapping[str, tuple[tuple[str, object], ...]],
    account_snapshot_at: datetime | None,
    captured_at: datetime,
    provenance: str,
    maximum_age_seconds: int = 30,
) -> dict[str, object]:
    """Classify offline evidence; never infer authority from matching values."""
    if captured_at.tzinfo is None or captured_at.utcoffset() is None:
        raise ValueError("CAPTURE_TIME_MUST_BE_AWARE")
    problems = []
    if provenance != "ACCOUNT_READ_ONLY_EXPORT":
        problems.append("ACCOUNT_PROVENANCE_UNVERIFIED")
    if account_snapshot_at is None or account_snapshot_at.tzinfo is None or account_snapshot_at.utcoffset() is None:
        problems.append("ACCOUNT_SNAPSHOT_TIMESTAMP_MISSING")
    else:
        age = (captured_at - account_snapshot_at).total_seconds()
        if age < 0 or age > maximum_age_seconds:
            problems.append("ACCOUNT_SNAPSHOT_NOT_FRESH")
    # A missing symbol in an account export is not automatically proof of zero.
    local_position_symbols = set(local_positions)
    account_position_symbols = set(account_positions)
    local_stop_symbols = set(local_stops)
    account_stop_symbols = set(account_stops)
    local_symbols = local_position_symbols | local_stop_symbols
    account_symbols = account_position_symbols | account_stop_symbols
    # A STOP record cannot substitute for a missing position inventory row.
    # Compare each source independently so overlapping order symbols cannot
    # mask incomplete account position or working-order exports.
    if (local_position_symbols != account_position_symbols
        or local_stop_symbols != account_stop_symbols):
        problems.append("ACCOUNT_LOCAL_SYMBOL_SCOPE_MISMATCH")
    for symbol in sorted(local_symbols | account_symbols):
        lq = _quantity(local_positions.get(symbol))
        aq = _quantity(account_positions.get(symbol))
        if lq is None or aq is None or lq != aq:
            problems.append("POSITION_QUANTITY_UNVERIFIED:" + symbol)
        local = local_stops.get(symbol, ())
        account = account_stops.get(symbol, ())
        def normalize(stops):
            found = []
            for order_id, qty in stops:
                count = _quantity(qty)
                if not isinstance(order_id, str) or not order_id.strip() or count is None:
                    return None
                found.append((order_id, str(count)))
            return Counter(found)
        lc, ac = normalize(local), normalize(account)
        if lc is None or ac is None or lc != ac:
            problems.append("STOP_OWNERSHIP_UNVERIFIED:" + symbol)
        if lq is not None and lq > 0:
            if lc is None or len(local) != 1 or _quantity(local[0][1]) != lq:
                problems.append("PROTECTIVE_STOP_COVERAGE_UNVERIFIED:" + symbol)
        elif local or account:
            problems.append("FLAT_POSITION_HAS_WORKING_STOP:" + symbol)
    # The source may still omit unreported symbols/orders or contain stale
    # acknowledgements. Matching exports are necessary, never sufficient.
    return {
        "mode": "OFFLINE_PAPER_OWNERSHIP_EVIDENCE_ONLY",
        "evidence_consistent": not problems,
        "issues": tuple(dict.fromkeys(problems)),
        "authoritative_account_inventory_verified": False,
        "broker_side_protective_order_ownership_verified": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_ACCOUNT_AUTHORITY_AND_STARTUP_LEASE_REVIEW",
    }
