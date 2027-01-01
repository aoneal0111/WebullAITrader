"""Explicit, non-authorizing, read-only native Webull sandbox inventory probe.

No desktop composition, recovery journal, order gateway, or mutation methods.
Default execution performs no network calls. The operator must explicitly
supply --connect-readonly. Reports contain only categories and counts.
"""
from __future__ import annotations

import argparse
import inspect
import hashlib
import json
import os
from collections.abc import Mapping
from decimal import Decimal


SANDBOX = "https://api.sandbox.webull.com"


def _blocked(*issues, **counts):
    return {
        "mode": "NATIVE_PAPER_READ_ONLY_PROBE",
        "issues": list(issues),
        "position_count": counts.get("position_count", 0),
        "open_order_count": counts.get("open_order_count", 0),
        "page_count": counts.get("page_count", 0),
        "position_coverage_verified": False,
        "order_inventory_authoritative": False,
        "startup_authorized": False,
        "order_mutations_authorized": False,
    }


def inspect_native_readonly(
    *,
    environment: str,
    endpoint: str,
    account_id: str,
    client: object,
    maximum_pages: int = 16,
    _record_evidence: list[bytes] | None = None,
) -> dict[str, object]:
    """Call only account GET methods and cursor-paginated order GET methods."""
    if (environment not in ("PAPER", "SANDBOX")
        or endpoint != SANDBOX
        or not isinstance(account_id, str) or not account_id.strip()
        or not 1 <= maximum_pages <= 64):
        return _blocked("SANDBOX_SCOPE_INVALID")

    accounts = getattr(getattr(client, "account_v2", None), "get_account_list", None)
    positions = getattr(getattr(client, "account_v2", None), "get_account_position", None)
    orders = getattr(getattr(client, "order_v3", None), "get_order_open", None)
    if not all(callable(fn) for fn in (accounts, positions, orders)):
        return _blocked("READ_ONLY_SDK_METHODS_MISSING")
    try:
        signature = inspect.signature(orders)
    except (TypeError, ValueError):
        return _blocked("ORDER_PAGINATION_SIGNATURE_UNVERIFIED")
    cursor_v3 = "pagination_key" in signature.parameters
    legacy_cursor = ("last_client_order_id" in signature.parameters
                     and "page_size" in signature.parameters)
    if not cursor_v3 and not legacy_cursor:
        return _blocked("ORDER_PAGINATION_SDK_UPGRADE_REQUIRED")

    def decode(value):
        if isinstance(value, (dict, list)):
            return value
        if getattr(value, "status_code", 200) != 200:
            raise ValueError("unexpected SDK status")
        if not callable(getattr(value, "json", None)):
            raise TypeError("unknown SDK response")
        return value.json()

    try:
        account_data = decode(accounts())
        account_list = account_data if isinstance(account_data, list) else (
            account_data.get("data") if isinstance(account_data, Mapping) else None
        )
        if (not isinstance(account_list, list)
            or sum(1 for a in account_list
                   if isinstance(a, Mapping) and a.get("account_id") == account_id) != 1):
            return _blocked("PAPER_ACCOUNT_BINDING_UNVERIFIED")
        position_data = decode(positions(account_id))
        position_list = position_data if isinstance(position_data, list) else (
            position_data.get("data") if isinstance(position_data, Mapping) else None
        )
        if not isinstance(position_list, list):
            return _blocked("POSITIONS_RESPONSE_UNVERIFIED")
        position_symbols = set()
        for item in position_list:
            if not isinstance(item, Mapping):
                return _blocked("POSITIONS_RECORDS_UNVERIFIED")
            if "account_id" in item and item["account_id"] != account_id:
                return _blocked("POSITION_ACCOUNT_BINDING_MISMATCH")
            symbol = item.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                return _blocked("POSITIONS_RECORDS_UNVERIFIED")
            if symbol in position_symbols:
                return _blocked("DUPLICATE_POSITION_SYMBOL")
            position_symbols.add(symbol)
            try:
                quantity = Decimal(str(item["quantity"]))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                return _blocked("POSITIONS_RECORDS_UNVERIFIED")
            if not quantity.is_finite():
                return _blocked("POSITIONS_RECORDS_UNVERIFIED")
        # Evidence stays process-local, is never printed, persisted, or
        # used as authorization. It detects changes hidden by equal counts.
        if _record_evidence is not None:
            _record_evidence.append(_snapshot_digest(position_list))
        if legacy_cursor and not cursor_v3:
            # SDK 2.0.14 uses v2 GET /openapi/trade/order/open with
            # last_client_order_id. A short final page is only a legacy
            # pagination heuristic, NOT a time-consistent broker attestation.
            page_size = 100
            cursor = None
            seen = set()
            identities = set()
            total = 0
            for page in range(1, maximum_pages + 1):
                response = decode(orders(
                    account_id, page_size=page_size,
                    last_client_order_id=cursor,
                ))
                records = response if isinstance(response, list) else (
                    response.get("data") if isinstance(response, Mapping) else None
                )
                if not isinstance(records, list) or len(records) > page_size:
                    return _blocked(
                        "LEGACY_ORDER_PAGE_SHAPE_UNVERIFIED",
                        position_count=len(position_list), page_count=page,
                    )
                last_id = None
                for item in records:
                    if not isinstance(item, Mapping):
                        return _blocked("ORDER_RECORD_INVALID",
                                        position_count=len(position_list))
                    if "account_id" in item and item["account_id"] != account_id:
                        return _blocked("ORDER_ACCOUNT_BINDING_MISMATCH",
                                        position_count=len(position_list))
                    order_id = item.get("client_order_id")
                    if not isinstance(order_id, str) or not order_id.strip() or order_id in identities:
                        return _blocked("ORDER_IDENTITY_MISSING_OR_DUPLICATE",
                                        position_count=len(position_list))
                    identities.add(order_id)
                    last_id = order_id
                    total += 1
                    if total > 10000:
                        return _blocked("ORDER_RECORD_BOUND_EXCEEDED",
                                        position_count=len(position_list))
                if _record_evidence is not None:
                    _record_evidence.append(_snapshot_digest(records))
                if len(records) < page_size:
                    return _blocked(
                        "LEGACY_PAGINATION_OBSERVED_NOT_AUTHORITATIVE",
                        position_count=len(position_list),
                        open_order_count=total, page_count=page,
                    )
                if not last_id or last_id == cursor or last_id in seen:
                    return _blocked("ORDER_CURSOR_REPEATED_OR_INVALID",
                                    position_count=len(position_list))
                seen.add(last_id)
                cursor = last_id
            return _blocked("ORDER_PAGE_BOUND_EXCEEDED",
                            position_count=len(position_list),
                            open_order_count=total, page_count=maximum_pages)
        cursor = None
        seen = set()
        order_ids = set()
        count = 0
        for page in range(1, maximum_pages + 1):
            response = decode(orders(account_id, pagination_key=cursor))
            if not isinstance(response, Mapping) or not isinstance(response.get("data"), list):
                return _blocked("ORDER_CURSOR_ENVELOPE_UNVERIFIED",
                                position_count=len(position_list), page_count=page)
            if "pagination_key" not in response:
                return _blocked("ORDER_CURSOR_TERMINATION_UNVERIFIED",
                                position_count=len(position_list), page_count=page)
            for item in response["data"]:
                if not isinstance(item, Mapping):
                    return _blocked("ORDER_RECORD_INVALID", position_count=len(position_list))
                if "account_id" in item and item["account_id"] != account_id:
                    return _blocked("ORDER_ACCOUNT_BINDING_MISMATCH",
                                    position_count=len(position_list))
                key = item.get("client_order_id")
                if not isinstance(key, str) or not key or key in order_ids:
                    return _blocked("ORDER_IDENTITY_MISSING_OR_DUPLICATE",
                                    position_count=len(position_list))
                order_ids.add(key)
                count += 1
                if count > 10000:
                    return _blocked("ORDER_RECORD_BOUND_EXCEEDED", position_count=len(position_list))
            if _record_evidence is not None:
                _record_evidence.append(_snapshot_digest(response["data"]))
            next_key = response["pagination_key"]
            if next_key is None:
                return _blocked("BROKER_STATUS_FRESHNESS_AND_STOP_COVERAGE_UNVERIFIED",
                                position_count=len(position_list),
                                open_order_count=count, page_count=page)
            if not isinstance(next_key, str) or not next_key.strip() or next_key in seen:
                return _blocked("ORDER_CURSOR_REPEATED_OR_INVALID",
                                position_count=len(position_list), page_count=page)
            seen.add(next_key)
            cursor = next_key
        return _blocked("ORDER_PAGE_BOUND_EXCEEDED",
                        position_count=len(position_list), page_count=maximum_pages)
    except Exception:
        return _blocked("READ_ONLY_SDK_QUERY_FAILED")



def _snapshot_digest(records: list[object]) -> bytes:
    """Canonical in-memory digest; no order/position records are returned."""
    payload = json.dumps(records, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).digest()


def inspect_repeated_native_readonly(
    *,
    environment: str,
    endpoint: str,
    account_id: str,
    client: object,
    maximum_pages: int = 16,
) -> dict[str, object]:
    """Two sequential GET-only observations, never a broker-ready snapshot.

    In-memory record digests detect changed positions or orders even when
    counts are identical. Matching records still cannot prove broker freshness,
    ownership, or protective STOP coverage.
    """
    first_evidence: list[bytes] = []
    second_evidence: list[bytes] = []
    first = inspect_native_readonly(
        environment=environment, endpoint=endpoint, account_id=account_id,
        client=client, maximum_pages=maximum_pages,
        _record_evidence=first_evidence,
    )
    good = {
        "LEGACY_PAGINATION_OBSERVED_NOT_AUTHORITATIVE",
        "BROKER_STATUS_FRESHNESS_AND_STOP_COVERAGE_UNVERIFIED",
    }
    if len(first["issues"]) != 1 or first["issues"][0] not in good:
        return {
            **first,
            "repeat_observations": 1,
            "repeat_count_consistency": False,
            "repeat_snapshot_authoritative": False,
        }
    second = inspect_native_readonly(
        environment=environment, endpoint=endpoint, account_id=account_id,
        client=client, maximum_pages=maximum_pages,
        _record_evidence=second_evidence,
    )
    consistent = (
        second["issues"] == first["issues"]
        and all(second[key] == first[key] for key in (
            "position_count", "open_order_count", "page_count"
        ))
        and first_evidence == second_evidence
    )
    if consistent and (second["position_count"] or second["open_order_count"]):
        issue = "REPEATED_NONEMPTY_INVENTORY_REQUIRES_STOP_RECONCILIATION"
    elif consistent:
        issue = "REPEATED_COUNTS_CONSISTENT_NOT_AUTHORITATIVE"
    else:
        issue = "REPEATED_ACCOUNT_OBSERVATIONS_INCONSISTENT"
    return {
        **second,
        "issues": [issue],
        "repeat_observations": 2,
        "repeat_count_consistency": consistent,
        "repeat_snapshot_authoritative": False,
        "position_coverage_verified": False,
        "order_inventory_authoritative": False,
        "startup_authorized": False,
        "order_mutations_authorized": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Atlas read-only native PAPER evidence (no trades)")
    parser.add_argument("--connect-readonly", action="store_true")
    parser.add_argument("--repeat-readonly", action="store_true")
    args = parser.parse_args(argv)
    if args.repeat_readonly and not args.connect_readonly:
        report = _blocked("REPEAT_REQUIRES_EXPLICIT_READ_ONLY_OPT_IN")
    elif not args.connect_readonly:
        report = _blocked("NETWORK_NOT_REQUESTED")
    else:
        # Scope the probe to explicit process environment values. Unlike the
        # operational configuration loader, no unrelated runtime settings,
        # trading databases, or .env parsing are needed here.
        values = os.environ
        scoped = (
            "WEBULL_TRADING_ACCOUNT_ID",
            "WEBULL_TRADING_APP_KEY",
            "WEBULL_TRADING_APP_SECRET",
        )
        scoped_present = tuple(bool(values.get(name, "").strip()) for name in scoped)
        if any(scoped_present) and not all(scoped_present):
            report = _blocked("PARTIAL_SCOPED_TRADING_IDENTITY")
        else:
            def setting(primary, legacy):
                return values.get(primary, "").strip() or values.get(legacy, "").strip()

            account_id = setting("WEBULL_TRADING_ACCOUNT_ID", "WEBULL_ACCOUNT_ID")
            key = setting("WEBULL_TRADING_APP_KEY", "WEBULL_API_KEY")
            secret = setting("WEBULL_TRADING_APP_SECRET", "WEBULL_API_SECRET")
            endpoint = setting("WEBULL_TRADING_API_BASE_URL", "WEBULL_API_BASE_URL")
            environment = setting("WEBULL_TRADING_ENVIRONMENT", "TRADING_ENVIRONMENT")
            live = values.get("LIVE_TRADING_ENABLED", "").strip().lower()
            if live not in ("", "false", "0"):
                report = _blocked("LIVE_TRADING_FLAG_ENABLED_OR_INVALID")
            elif environment != "PAPER" or endpoint != SANDBOX:
                report = _blocked("SANDBOX_SCOPE_INVALID")
            elif not account_id or not key or not secret:
                report = _blocked("TRADING_CREDENTIALS_OR_ACCOUNT_MISSING")
            else:
                try:
                    from app.webull.http_client import create_official_trade_client
                except Exception:
                    report = _blocked("WEBULL_SDK_IMPORT_FAILED")
                else:
                    try:
                        client = create_official_trade_client(
                            app_key=key, app_secret=secret,
                            endpoint=endpoint, timeout_seconds=Decimal("10"),
                        )
                    except Exception:
                        report = _blocked("WEBULL_SDK_INITIALIZATION_FAILED")
                    else:
                        audit = (inspect_repeated_native_readonly
                                 if args.repeat_readonly else inspect_native_readonly)
                        report = audit(
                            environment=environment, endpoint=endpoint,
                            account_id=account_id, client=client,
                        )
    print(json.dumps(report, sort_keys=True))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
