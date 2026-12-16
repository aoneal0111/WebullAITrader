"""Synthetic-only PAPER lifecycle projection comparison for Atlas PR #161.

Never touches broker APIs, production recovery, or operational SQLite. Index
retrieval must include *all* PAPER fills, contexts and session boundaries.
Projection is an audit model, not authorization for trading or protection.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import sqlite3

TYPES = ("OBSERVATION_SESSION", "PAPER_FILL", "MANAGEMENT_CONTEXT")
COLUMNS = "sequence,record_type,symbol,timestamp,payload_json"


@dataclass(frozen=True)
class LifecycleProjection:
    campaign: str | None
    lifecycle: str
    symbol: str
    entries: int
    exits: int
    remaining_from_fills: int
    last_context_phase: str | None
    last_context_remaining: int | None
    stop: str | None
    structural_stop: str | None
    planned_entry: str | None
    first_taken: bool | None
    second_taken: bool | None
    context_campaign: str | None
    inherited_fingerprint: str | None
    last_context_fingerprint: str | None


def _read_rows(connection: sqlite3.Connection, *, indexed: bool) -> list[tuple]:
    if not indexed:
        return list(connection.execute(
            f"SELECT {COLUMNS} FROM capture_records NOT INDEXED "
            "WHERE record_type IN ('OBSERVATION_SESSION','PAPER_FILL','MANAGEMENT_CONTEXT') "
            "ORDER BY sequence"
        ))
    rows = []
    for kind in TYPES:
        query = (
            f"SELECT {COLUMNS} FROM capture_records "
            "WHERE record_type=? ORDER BY timestamp,sequence"
        )
        plan = connection.execute("EXPLAIN QUERY PLAN " + query, (kind,)).fetchall()
        detail = " ".join(str(x[3]).upper() for x in plan)
        if "USING INDEX CAPTURE_TYPE_TIME" not in detail or "TEMP B-TREE" in detail:
            raise RuntimeError("INDEXED_STATE_READER_PLAN_INVALID")
        rows.extend(connection.execute(query, (kind,)))
    # Session inheritance and historical context supersession follow append
    # sequence, not a possibly out-of-order timestamp.
    rows.sort(key=lambda row: row[0])
    return rows


def _optional_decimal(value: object) -> str | None:
    if value is None:
        return None
    try:
        return str(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return "INVALID_DECIMAL"


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value))
    except (ValueError, TypeError):
        return None


def project_lifecycle_state(rows: list[tuple]) -> tuple[LifecycleProjection, ...]:
    """Audit-only projection, no assumptions about active broker positions.

    The key includes campaign to avoid merging same lifecycle labels across
    campaigns. Unknown lifecycle/campaign identity is kept unknown; the real
    runtime applies more restrictive fingerprint and migration checks.
    """
    state: dict[tuple[str | None, str, str], dict] = {}
    active_fingerprint: str | None = None
    for _seq, kind, symbol, _timestamp, payload_json in rows:
        payload = json.loads(payload_json)
        if kind == "OBSERVATION_SESSION":
            if payload.get("action") == "END":
                active_fingerprint = None
            elif payload.get("action") == "START":
                active_fingerprint = payload.get("configuration_fingerprint")
            continue
        lifecycle = payload.get("lifecycle_id")
        if not isinstance(lifecycle, str) or not lifecycle.strip():
            # Unattributed records must not create synthetic authority.
            continue
        campaign = payload.get("paper_campaign_id")
        campaign = None if campaign is None else str(campaign)
        key = (campaign, lifecycle, symbol)
        if key not in state:
            state[key] = {
                "entry": 0, "exit": 0, "quantity": 0,
                "context": None, "entry_fp": active_fingerprint,
                "context_fp": None,
            }
        item = state[key]
        if kind == "PAPER_FILL":
            shares = _optional_int(payload.get("filled_shares"))
            if shares is None or shares < 0:
                raise ValueError("INVALID_SYNTHETIC_FILL_QUANTITY")
            if payload.get("action") == "ENTRY":
                item["entry"] += 1
                item["quantity"] += shares
                if item["entry"] == 1:
                    item["entry_fp"] = active_fingerprint
            elif payload.get("action") == "EXIT":
                item["exit"] += 1
                item["quantity"] -= shares
        elif kind == "MANAGEMENT_CONTEXT":
            item["context"] = payload
            item["context_fp"] = active_fingerprint
    projections = []
    for (campaign, lifecycle, symbol), item in sorted(
        state.items(), key=lambda pair: tuple("" if v is None else v for v in pair[0])
    ):
        context = item["context"] or {}
        projections.append(LifecycleProjection(
            campaign=campaign, lifecycle=lifecycle, symbol=symbol,
            entries=item["entry"], exits=item["exit"],
            remaining_from_fills=item["quantity"],
            last_context_phase=context.get("phase"),
            last_context_remaining=_optional_int(context.get("remaining")),
            stop=_optional_decimal(context.get("stop")),
            structural_stop=_optional_decimal(context.get("structural_stop")),
            planned_entry=_optional_decimal(context.get("planned_entry")),
            first_taken=context.get("first_taken"),
            second_taken=context.get("second_taken"),
            context_campaign=(
                None if item["context"] is None else
                str(context.get("paper_campaign_id"))
                if context.get("paper_campaign_id") is not None else None
            ),
            inherited_fingerprint=item["entry_fp"],
            last_context_fingerprint=item["context_fp"],
        ))
    return tuple(projections)


def compare_synthetic_projected_state(
    connection: sqlite3.Connection, *, max_rows: int = 10000,
) -> tuple[LifecycleProjection, ...]:
    if not 1 <= max_rows <= 100000:
        raise ValueError("max_rows must be 1..100000")
    total = connection.execute("SELECT COUNT(*) FROM capture_records").fetchone()[0]
    if total > max_rows:
        raise RuntimeError("SYNTHETIC_STATE_LIMIT_EXCEEDED")
    baseline = project_lifecycle_state(_read_rows(connection, indexed=False))
    indexed = project_lifecycle_state(_read_rows(connection, indexed=True))
    if baseline != indexed:
        raise AssertionError("INDEXED_PROJECTION_DIVERGED")
    return indexed
