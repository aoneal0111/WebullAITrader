"""PR163 offline evidence comparison for synthetic broker snapshots.

A structurally matching observation is NOT independent broker attestation:
there is no authenticated broker adapter, and this module cannot acknowledge
an intent, release its quarantine, dispatch, or authorize operational startup.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation


def _quantity(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def compare_disposable_ack_evidence(
    *,
    intent: Mapping[str, object],
    expected_order: Mapping[str, object],
    broker_observations: Sequence[Mapping[str, object]] | None,
) -> dict[str, object]:
    """Compare fully scoped evidence; never promote a synthetic observation."""
    issues: list[str] = []
    if intent.get("state") != "UNCERTAIN":
        issues.append("UNCERTAIN_INTENT_REQUIRED")
    for key in ("intent_key", "account_id", "campaign_id", "startup_id"):
        if not isinstance(intent.get(key), str) or not intent[key].strip():
            issues.append("INTENT_SCOPE_INCOMPLETE")
            break

    order_keys = ("client_order_id", "symbol", "side", "quantity")
    if any(expected_order.get(key) is None for key in order_keys):
        issues.append("EXPECTED_ORDER_INCOMPLETE")
    if expected_order.get("client_order_id") != intent.get("intent_key"):
        issues.append("EXPECTED_CLIENT_ORDER_ID_MISMATCH")
    if expected_order.get("side") not in ("BUY", "SELL"):
        issues.append("EXPECTED_ORDER_SIDE_INVALID")
    qty = _quantity(expected_order.get("quantity"))
    if qty is None:
        issues.append("EXPECTED_ORDER_QUANTITY_INVALID")
    if (not isinstance(broker_observations, (list, tuple))
        or len(broker_observations) == 0):
        issues.append("BROKER_OBSERVATIONS_MISSING")
        observations = ()
    else:
        observations = broker_observations

    # Every matching candidate must be unique; duplicate or contradictory
    # observations remain ambiguous regardless of what one row claims.
    matches = [
        row for row in observations
        if isinstance(row, Mapping)
        and row.get("client_order_id") == intent.get("intent_key")
    ]
    if len(matches) != 1:
        issues.append("BROKER_MATCH_NOT_UNIQUE")
    else:
        row = matches[0]
        for key in ("account_id", "campaign_id", "startup_id"):
            if row.get(key) != intent.get(key):
                issues.append("BROKER_" + key.upper() + "_MISMATCH")
        for key in ("symbol", "side"):
            if row.get(key) != expected_order.get(key):
                issues.append("BROKER_" + key.upper() + "_MISMATCH")
        if qty is None or _quantity(row.get("quantity")) != qty:
            issues.append("BROKER_QUANTITY_MISMATCH")
        if (not isinstance(row.get("broker_order_id"), str)
            or not row["broker_order_id"].strip()):
            issues.append("BROKER_ORDER_REFERENCE_MISSING")
        if row.get("status") not in ("ACCEPTED", "FILLED", "PARTIALLY_FILLED"):
            issues.append("BROKER_ACK_STATUS_UNVERIFIED")
    return {
        "mode": "PR163_SYNTHETIC_ACK_EVIDENCE_COMPARISON",
        "synthetic_fields_match": not issues,
        "issues": tuple(dict.fromkeys(issues)),
        "independent_broker_evidence_authenticated": False,
        "intent_acknowledged": False,
        "automatic_retry_authorized": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "broker_dispatch_performed": False,
        "merge_authorized": False,
    }
