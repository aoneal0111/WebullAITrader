"""Bounded SDK history GET, without broker acknowledgement or trading authority.

Uses the official Webull sandbox order-history GET only. Legacy page-size
termination is a heuristic, not authenticated completeness. Uncertain orders
remain quarantined even when two identical record scans agree.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json

SANDBOX = "https://api.sandbox.webull.com"
_PAGE_SIZE = 100
_MAX_PAGES = 8


def _blocked(*issues: str, observation_count: int = 0, page_count: int = 0) -> dict[str, object]:
    return {
        "mode": "PR163_SANDBOX_HISTORY_GET_ONLY",
        "issues": tuple(dict.fromkeys(issues)),
        "observation_count": observation_count,
        "page_count": page_count,
        "target_record_consistent": False,
        "target_record_status": "UNVERIFIED",
        "absence_proven": False,
        "broker_source_authenticated": False,
        "order_acknowledged": False,
        "automatic_retry_authorized": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "broker_dispatch_performed": False,
    }


def _quantity(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        result = Decimal(str(value))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return result if result.is_finite() and result > 0 else None


def _records(raw: object) -> list[object] | None:
    if isinstance(raw, list):
        records = raw
    elif isinstance(raw, Mapping):
        records = raw.get("data")
    else:
        return None
    return records if isinstance(records, list) and len(records) <= _PAGE_SIZE else None


def _inspect_page(
    records: list[object], *, account_id: str, target_id: str,
    expected_order: Mapping[str, object] | None,
    seen: set[str], page_fingerprints: list[str],
) -> tuple[tuple[str, str] | None, str | None, str | None]:
    """Return candidate, last cursor, issue; reject all duplicates and cross-account rows."""
    candidate = None
    cursor = None
    for item in records:
        if not isinstance(item, Mapping):
            return None, None, "HISTORY_ROW_INVALID"
        if item.get("account_id") != account_id:
            return None, None, "HISTORY_ROW_ACCOUNT_UNVERIFIED"
        client_id = item.get("client_order_id")
        if not isinstance(client_id, str) or not client_id.strip():
            return None, None, "HISTORY_CLIENT_ID_UNVERIFIED"
        if client_id in seen:
            return None, None, "HISTORY_DUPLICATE_CLIENT_ORDER_ID"
        seen.add(client_id)
        # Record a sanitized, stable account-snapshot fingerprint for every
        # row, including unrelated orders; never return order identities.
        # If the SDK returns an unstable/missing row shape, refuse comparison.
        if (not isinstance(item.get("order_id"), str)
            or not item["order_id"].strip()
            or item.get("status") not in (
                "ACCEPTED", "FILLED", "PARTIALLY_FILLED", "CANCELLED",
                "CANCELED", "REJECTED", "EXPIRED",
            )
            or not isinstance(item.get("symbol"), str)
            or not item["symbol"].strip()
            or item.get("side") not in ("BUY", "SELL")
            or _quantity(item.get("quantity")) is None):
            return None, None, "HISTORY_ROW_IDENTITY_UNVERIFIED"
        page_fingerprints.append(json.dumps({
            "client_order_id": client_id,
            "order_id": item["order_id"],
            "status": item["status"],
            "symbol": item["symbol"],
            "side": item["side"],
            "quantity": str(_quantity(item["quantity"])),
        }, sort_keys=True))
        cursor = client_id
        if client_id != target_id:
            continue
        if (not isinstance(item.get("order_id"), str)
            or not item["order_id"].strip()
            or item.get("status") not in (
                "ACCEPTED", "FILLED", "PARTIALLY_FILLED", "CANCELLED",
                "CANCELED", "REJECTED", "EXPIRED",
            )):
            return None, None, "HISTORY_TARGET_STATUS_OR_REFERENCE_INVALID"
        if (not isinstance(item.get("symbol"), str)
            or not item["symbol"].strip()
            or item.get("side") not in ("BUY", "SELL")):
            return None, None, "HISTORY_TARGET_DETAILS_INVALID"
        quantity = _quantity(item.get("quantity"))
        if quantity is None:
            return None, None, "HISTORY_TARGET_QUANTITY_INVALID"
        if expected_order is not None:
            if (item["symbol"] != expected_order.get("symbol")
                or item["side"] != expected_order.get("side")
                or quantity != _quantity(expected_order.get("quantity"))):
                return None, None, "HISTORY_EXPECTED_ORDER_MISMATCH"
        selected = {
            "account_id": account_id, "client_order_id": target_id,
            "order_id": item["order_id"], "status": item["status"],
            "symbol": item["symbol"], "side": item["side"],
            "quantity": str(quantity),
        }
        digest = hashlib.sha256(
            json.dumps(selected, sort_keys=True).encode("utf-8"),
        ).hexdigest()
        candidate = (digest, item["status"])
    return candidate, cursor, None


def inspect_sandbox_history_ack_get_only(
    *, endpoint: str, environment: str, account_id: str,
    target_client_order_id: str, start_date: date, end_date: date,
    trade_client: object, expected_order: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """At most 16 bounded GET pages over two observations, never a mutation."""
    if (endpoint != SANDBOX or environment != "PAPER"
        or type(account_id) is not str or not account_id.strip()
        or type(target_client_order_id) is not str or not target_client_order_id.strip()
        or type(start_date) is not date or type(end_date) is not date
        or end_date < start_date or end_date - start_date > timedelta(days=7)
        or (expected_order is not None and (
            not isinstance(expected_order, Mapping)
            or expected_order.get("client_order_id") != target_client_order_id
            or not isinstance(expected_order.get("symbol"), str)
            or not expected_order["symbol"].strip()
            or expected_order.get("side") not in ("BUY", "SELL")
            or _quantity(expected_order.get("quantity")) is None
        ))):
        return _blocked("SANDBOX_HISTORY_SCOPE_UNVERIFIED")
    history = getattr(getattr(trade_client, "order_v3", None),
                      "get_order_history", None)
    if not callable(history):
        return _blocked("SDK_HISTORY_GET_MISSING")

    observations = []
    total_pages = 0
    for observation in range(2):
        cursor = None
        seen: set[str] = set()
        target = None
        page_fingerprints: list[str] = []
        for page in range(_MAX_PAGES):
            try:
                raw = history(
                    account_id, page_size=_PAGE_SIZE,
                    start_date=start_date.isoformat(),
                    end_date=end_date.isoformat(),
                    last_client_order_id=cursor,
                )
                if not isinstance(raw, (Mapping, list)):
                    if getattr(raw, "status_code", None) != 200:
                        return _blocked("SDK_HISTORY_GET_FAILED", observation_count=observation, page_count=total_pages)
                    decoder = getattr(raw, "json", None)
                    if not callable(decoder):
                        return _blocked("SDK_HISTORY_SHAPE_UNVERIFIED", observation_count=observation, page_count=total_pages)
                    raw = decoder()
                records = _records(raw)
            except Exception:
                return _blocked("SDK_HISTORY_GET_FAILED", observation_count=observation, page_count=total_pages)
            total_pages += 1
            if records is None:
                return _blocked("HISTORY_PAGE_SHAPE_UNVERIFIED", observation_count=observation + 1, page_count=total_pages)
            candidate, last_id, issue = _inspect_page(
                records, account_id=account_id,
                target_id=target_client_order_id,
                expected_order=expected_order, seen=seen,
                page_fingerprints=page_fingerprints,
            )
            if issue:
                return _blocked(issue, observation_count=observation + 1, page_count=total_pages)
            if candidate is not None:
                if target is not None:
                    return _blocked("HISTORY_DUPLICATE_TARGET", observation_count=observation + 1, page_count=total_pages)
                target = candidate
            if len(records) < _PAGE_SIZE:
                # Short last page is only a legacy SDK pagination heuristic.
                # Never infer absence or proven broker delivery from it.
                if target is None:
                    return _blocked("HISTORY_TARGET_UNVERIFIED_OR_AMBIGUOUS",
                                    observation_count=observation + 1, page_count=total_pages)
                account_digest = hashlib.sha256(
                    json.dumps(sorted(page_fingerprints)).encode("utf-8"),
                ).hexdigest()
                observations.append((target, account_digest))
                break
            if not last_id or last_id == cursor:
                return _blocked("HISTORY_CURSOR_UNVERIFIED",
                                observation_count=observation + 1, page_count=total_pages)
            cursor = last_id
        else:
            return _blocked("HISTORY_PAGE_BOUND_REACHED",
                            observation_count=observation + 1, page_count=total_pages)
    if observations[0][0] != observations[1][0]:
        return _blocked("HISTORY_REPEATED_OBSERVATIONS_CONFLICT",
                        observation_count=2, page_count=total_pages)
    if observations[0][1] != observations[1][1]:
        return _blocked("HISTORY_ACCOUNT_SNAPSHOT_CHANGED",
                        observation_count=2, page_count=total_pages)
    report = _blocked("HISTORY_CONSISTENT_NOT_BROKER_ATTESTATION",
                      observation_count=2, page_count=total_pages)
    return {
        **report,
        "target_record_consistent": True,
        "target_record_status": observations[0][0][1],
        "broker_source_authenticated": False,
        "order_acknowledged": False,
    }
