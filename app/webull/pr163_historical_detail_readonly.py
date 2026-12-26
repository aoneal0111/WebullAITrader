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

    try:
        order_v3 = getattr(trade_client, "order_v3", None)
        transport = getattr(order_v3, "client", None)
        get_response = getattr(transport, "get_response", None)
    except Exception:
        return _report("SDK_READ_ONLY_GET_MISSING", historical_accepted_sell_count=2)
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


def main(argv=None) -> int:
    """Explicit operator opt-in, category-only output, no trading composition."""
    import argparse
    import os
    parser = argparse.ArgumentParser(description="Bounded historical PAPER detail GET")
    parser.add_argument("--paper-db", required=True)
    parser.add_argument("--connect-readonly", action="store_true")
    args = parser.parse_args(argv)
    if not args.connect_readonly:
        report = _report("NETWORK_NOT_REQUESTED")
    else:
        env = os.environ
        def setting(primary: str, legacy: str) -> str:
            return env.get(primary, "").strip() or env.get(legacy, "").strip()
        scoped = [env.get(k, "").strip() for k in (
            "WEBULL_TRADING_ACCOUNT_ID", "WEBULL_TRADING_APP_KEY",
            "WEBULL_TRADING_APP_SECRET",
        )]
        account = setting("WEBULL_TRADING_ACCOUNT_ID", "WEBULL_ACCOUNT_ID")
        endpoint = setting("WEBULL_TRADING_API_BASE_URL", "WEBULL_API_BASE_URL")
        environment = setting("WEBULL_TRADING_ENVIRONMENT", "TRADING_ENVIRONMENT")
        live = env.get("LIVE_TRADING_ENABLED", "").strip().lower()
        if any(scoped) and not all(scoped):
            report = _report("PARTIAL_SCOPED_IDENTITY")
        elif (endpoint != SANDBOX or environment != "PAPER"
              or live not in ("", "false", "0")):
            report = _report("PAPER_SANDBOX_SCOPE_UNVERIFIED")
        else:
            key = setting("WEBULL_TRADING_APP_KEY", "WEBULL_API_KEY")
            secret = setting("WEBULL_TRADING_APP_SECRET", "WEBULL_API_SECRET")
            if not all((account, key, secret)):
                report = _report("BROKER_IDENTITY_INCOMPLETE")
            else:
                # Verify local PAPER store account binding before SDK creation,
                # so a synthetic local account can never be queried as another.
                from contextlib import closing
                try:
                    uri = "file:" + quote(str(Path(args.paper_db).resolve()), safe="/:") + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True)) as db:
                        db.execute("PRAGMA query_only=ON")
                        row = db.execute(
                            "SELECT value FROM metadata WHERE key='account_id'"
                        ).fetchone()
                    matches = row is not None and row[0] == account
                except (sqlite3.Error, OSError, ValueError):
                    matches = False
                if not matches:
                    report = _report("PAPER_STORE_ACCOUNT_BINDING_UNVERIFIED")
                else:
                    try:
                        from decimal import Decimal
                        from app.webull.http_client import create_official_trade_client
                        client = create_official_trade_client(
                            app_key=key, app_secret=secret,
                            endpoint=endpoint, timeout_seconds=Decimal("10"),
                        )
                        report = inspect_historical_sell_details_readonly(
                            database_path=args.paper_db, endpoint=endpoint,
                            environment=environment, account_id=account,
                            trade_client=client,
                        )
                    except Exception:
                        report = _report("SDK_GET_INITIALIZATION_FAILED")
    print(json.dumps(report, sort_keys=True, indent=2))
    # Evidence may be present without ever granting authorization.
    return 0 if report.get("detail_requests_attempted") == 2 else 2


if __name__ == "__main__":
    raise SystemExit(main())
