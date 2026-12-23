"""PR163 bounded, GET-only historical SELL order detail diagnostic.

Only the two unresolved historical SELL order client IDs may be queried.
A broker detail is observation, not terminal settlement attestation or
permission to alter ledger, recover orders, or start trading.
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

SANDBOX = "https://api.sandbox.webull.com"
DETAIL_PATH = "/trading/orders/get"
_SAFE_ID = re.compile(r"^[A-Za-z0-9]{1,32}$")


def _report(issue: str, **values: object) -> dict[str, object]:
    return {
        "mode": "PR163_HISTORICAL_SELL_DETAILS_GET_ONLY",
        "issues": (issue,),
        "historical_accepted_sell_count": None,
        "detail_requests_attempted": 0,
        "detail_records_account_bound": 0,
        "detail_records_identity_bound": 0,
        "detail_status_categories": {},
        "historical_orders_reconciled": False,
        "broker_inventory_authoritative": False,
        "order_status_freshness_verified": False,
        "stop_coverage_verified": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "order_mutations_authorized": False,
        **values,
    }


def inspect_historical_sell_details_readonly(
    *, database_path: str | Path, endpoint: str, environment: str,
    account_id: str, trade_client: object,
) -> dict[str, object]:
    """No network unless sandbox scope, schema, IDs and account match."""
    if (endpoint != SANDBOX or environment != "PAPER"
        or type(account_id) is not str or not account_id.strip()):
        return _report("SANDBOX_SCOPE_UNVERIFIED")
    path = Path(database_path)
    if not path.is_file() or path.suffix.lower() not in (".sqlite3", ".sqlite", ".db"):
        return _report("PAPER_STORE_FILE_MISSING")
    try:
        uri = "file:" + quote(str(path.resolve()), safe="/:") + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as db:
            db.execute("PRAGMA query_only=ON")
            metadata = dict(db.execute(
                "SELECT key,value FROM metadata WHERE key IN "
                "('schema_version','environment','account_id','active_campaign_id')"
            ))
            if (metadata.get("environment") != "PAPER"
                or metadata.get("schema_version") != "1"
                or metadata.get("account_id") != account_id
                or not metadata.get("active_campaign_id")):
                return _report("PAPER_STORE_ACCOUNT_BINDING_UNVERIFIED")
            active = metadata["active_campaign_id"]
            targets = []
            for (raw,) in db.execute("SELECT payload FROM orders"):
                item = json.loads(raw)
                request = item["request"]
                if (item.get("paper_campaign_id") == active
                    or item.get("status") != "ACCEPTED"
                    or request.get("side") != "SELL"):
                    continue
                targets.append((request.get("client_order_id"), request.get("order_type")))
                if len(targets) > 2:
                    return _report("HISTORICAL_SELL_ORDER_BOUND_EXCEEDED",
                                   historical_accepted_sell_count=len(targets))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return _report("HISTORICAL_ORDER_LOCAL_READ_FAILED")
    if len(targets) != 2 or sorted(t[1] for t in targets) != ["LIMIT", "STOP"]:
        return _report("HISTORICAL_SELL_TARGET_SET_UNVERIFIED",
                       historical_accepted_sell_count=len(targets))
    ids = [item[0] for item in targets]
    if (any(type(x) is not str or not _SAFE_ID.fullmatch(x) for x in ids)
        or len(set(ids)) != 2):
        return _report("HISTORICAL_CLIENT_ORDER_IDS_UNVERIFIED",
                       historical_accepted_sell_count=2)

    get_response = getattr(getattr(getattr(trade_client, "order_v3", None),
                                  "client", None), "get_response", None)
    if not callable(get_response):
        return _report("SDK_READ_ONLY_GET_MISSING", historical_accepted_sell_count=2)
    try:
        from webull.core.request import ApiRequest
    except Exception:
        return _report("SDK_V3_REQUEST_IMPORT_FAILED", historical_accepted_sell_count=2)
    statuses = {}
    account_bound = identity_bound = attempted = 0
    for client_id in ids:
        try:
            request = ApiRequest(DETAIL_PATH, version="v3", method="GET",
                                 query_params={})
            request.add_query_param("account_id", account_id)
            request.add_query_param("client_order_id", client_id)
            attempted += 1
            response = get_response(request)
            if not isinstance(response, Mapping):
                if getattr(response, "status_code", None) != 200:
                    return _report("DETAIL_HTTP_RESPONSE_UNVERIFIED",
                                   historical_accepted_sell_count=2,
                                   detail_requests_attempted=attempted)
                response = response.json()
            if not isinstance(response, Mapping):
                return _report("DETAIL_RESPONSE_SHAPE_UNVERIFIED",
                               historical_accepted_sell_count=2,
                               detail_requests_attempted=attempted)
            record = response.get("data", response)
            if not isinstance(record, Mapping):
                return _report("DETAIL_RESPONSE_RECORD_UNVERIFIED",
                               historical_accepted_sell_count=2,
                               detail_requests_attempted=attempted)
            if record.get("account_id") != account_id:
                return _report("DETAIL_ACCOUNT_BINDING_UNVERIFIED",
                               historical_accepted_sell_count=2,
                               detail_requests_attempted=attempted)
            account_bound += 1
            if record.get("client_order_id") != client_id:
                return _report("DETAIL_ORDER_IDENTITY_UNVERIFIED",
                               historical_accepted_sell_count=2,
                               detail_requests_attempted=attempted,
                               detail_records_account_bound=account_bound)
            identity_bound += 1
            status = record.get("status")
            if type(status) is not str or not status or len(status) > 64:
                return _report("DETAIL_STATUS_SHAPE_UNVERIFIED",
                               historical_accepted_sell_count=2,
                               detail_requests_attempted=attempted,
                               detail_records_account_bound=account_bound,
                               detail_records_identity_bound=identity_bound)
            category = (
                status.upper() if status.upper() in {
                    "FILLED", "CANCELLED", "CANCELED", "REJECTED", "EXPIRED",
                    "ACCEPTED", "NEW", "PARTIALLY_FILLED",
                } else "OTHER_OR_UNKNOWN"
            )
            statuses[category] = statuses.get(category, 0) + 1
        except Exception:
            return _report("DETAIL_GET_FAILED_OR_UNSUPPORTED",
                           historical_accepted_sell_count=2,
                           detail_requests_attempted=attempted,
                           detail_records_account_bound=account_bound,
                           detail_records_identity_bound=identity_bound)
    return _report(
        "HISTORICAL_DETAILS_OBSERVED_NOT_RECONCILIATION",
        historical_accepted_sell_count=2,
        detail_requests_attempted=attempted,
        detail_records_account_bound=account_bound,
        detail_records_identity_bound=identity_bound,
        detail_status_categories=statuses,
    )
