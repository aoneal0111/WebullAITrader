"""PR163 bounded Webull sandbox history GET diagnostic, never an ACK authority.

Uses the official SDK's read-only order-history method. A single first page
cannot establish absence, pagination completeness, broker-time consistency,
STOP coverage, or dispatch authorization. No raw identifiers are returned.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json

SANDBOX = "https://api.sandbox.webull.com"


def _blocked(*issues: str, observation_count: int = 0) -> dict[str, object]:
    return {
        "mode": "PR163_SANDBOX_HISTORY_GET_ONLY",
        "issues": tuple(dict.fromkeys(issues)),
        "observation_count": observation_count,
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


def _parse(response: object, *, account_id: str, target_id: str) -> tuple[str, str] | None:
    if isinstance(response, list):
        records = response
    elif isinstance(response, Mapping):
        records = response.get("data")
    else:
        return None
    if not isinstance(records, list) or len(records) > 100:
        return None
    found = []
    for item in records:
        if not isinstance(item, Mapping):
            return None
        if "account_id" in item and item["account_id"] != account_id:
            return None
        if item.get("client_order_id") == target_id:
            if item.get("account_id") != account_id:
                return None
            found.append(item)
    if len(found) != 1:
        return None
    item = found[0]
    if (not isinstance(item.get("order_id"), str)
        or not item["order_id"].strip()
        or item.get("status") not in (
            "ACCEPTED", "FILLED", "PARTIALLY_FILLED", "CANCELLED",
            "CANCELED", "REJECTED", "EXPIRED",
        )):
        return None
    if not isinstance(item.get("symbol"), str) or not item["symbol"].strip():
        return None
    if item.get("side") not in ("BUY", "SELL"):
        return None
    try:
        quantity = Decimal(str(item["quantity"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if not quantity.is_finite() or quantity <= 0:
        return None
    selected = {
        "account_id": account_id, "client_order_id": target_id,
        "order_id": item["order_id"], "status": item["status"],
        "symbol": item["symbol"], "side": item["side"],
        "quantity": str(quantity),
    }
    digest = hashlib.sha256(
        json.dumps(selected, sort_keys=True).encode("utf-8"),
    ).hexdigest()
    return digest, item["status"]


def inspect_sandbox_history_ack_get_only(
    *,
    endpoint: str,
    environment: str,
    account_id: str,
    target_client_order_id: str,
    start_date: date,
    end_date: date,
    trade_client: object,
) -> dict[str, object]:
    """At most two identical, bounded history GETs, no mutation capability."""
    if (endpoint != SANDBOX or environment != "PAPER"
        or type(account_id) is not str or not account_id.strip()
        or type(target_client_order_id) is not str or not target_client_order_id.strip()
        or type(start_date) is not date or type(end_date) is not date
        or end_date < start_date
        or end_date - start_date > timedelta(days=7)):
        return _blocked("SANDBOX_HISTORY_SCOPE_UNVERIFIED")
    history = getattr(getattr(trade_client, "order_v3", None),
                      "get_order_history", None)
    if not callable(history):
        return _blocked("SDK_HISTORY_GET_MISSING")
    observations = []
    for _ in range(2):
        try:
            raw = history(
                account_id, page_size=100,
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                last_client_order_id=None,
            )
            if not isinstance(raw, (Mapping, list)):
                if getattr(raw, "status_code", None) != 200:
                    return _blocked("SDK_HISTORY_GET_FAILED", observation_count=len(observations))
                decoder = getattr(raw, "json", None)
                if not callable(decoder):
                    return _blocked("SDK_HISTORY_SHAPE_UNVERIFIED", observation_count=len(observations))
                raw = decoder()
            parsed = _parse(raw, account_id=account_id, target_id=target_client_order_id)
        except Exception:
            return _blocked("SDK_HISTORY_GET_FAILED", observation_count=len(observations))
        if parsed is None:
            # No result on the first page is never a proved absence/rejection.
            return _blocked("HISTORY_TARGET_UNVERIFIED_OR_AMBIGUOUS",
                            observation_count=len(observations) + 1)
        observations.append(parsed)
    if observations[0] != observations[1]:
        return _blocked("HISTORY_REPEATED_OBSERVATIONS_CONFLICT",
                        observation_count=2)
    report = _blocked("HISTORY_CONSISTENT_NOT_BROKER_ATTESTATION",
                      observation_count=2)
    return {
        **report,
        "target_record_consistent": True,
        "target_record_status": observations[0][1],
        # Even consistent records cannot authenticate historical STOP claims.
        "broker_source_authenticated": False,
        "order_acknowledged": False,
    }
