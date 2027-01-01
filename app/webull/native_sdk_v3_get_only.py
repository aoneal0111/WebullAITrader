"""Isolated Webull SDK v3 GET-only sandbox order inventory diagnostic.

The SDK 2.0.14 high-level OrderOperationV3.get_order_open still uses its
legacy v2 API. This adapter constructs the documented v3 GET request through
the existing official authenticated SDK transport, then delegates envelope
and cursor verification to Atlas's existing read-only collector.

Not integrated into operational startup, the broker transport, or mutation
capability. Even successful v3 cursor traversal never authorizes trades.
"""
from __future__ import annotations

from collections.abc import Mapping

from .sandbox_v3_order_read import read_only_sandbox_order_inventory

SANDBOX_ENDPOINT = "https://api.sandbox.webull.com"
V3_OPEN_ORDERS_PATH = "/trading/orders/open-orders/list"


def inspect_native_sdk_v3_open_orders(
    *,
    endpoint: str,
    environment: str,
    account_id: str,
    trade_client: object,
    maximum_pages: int = 16,
) -> dict[str, object]:
    """Make only explicitly constructed v3 GET requests, never SDK order mutations."""
    if (endpoint != SANDBOX_ENDPOINT or environment != "PAPER"
        or type(account_id) is not str or not account_id.strip()):
        return _blocked("SANDBOX_ACCOUNT_SCOPE_NOT_VERIFIED")

    transport = getattr(getattr(trade_client, "order_v3", None), "client", None)
    sdk_get = getattr(transport, "get_response", None)
    if not callable(sdk_get):
        return _blocked("SDK_AUTHENTICATED_GET_TRANSPORT_MISSING")

    try:
        from webull.core.request import ApiRequest
    except Exception:
        return _blocked("SDK_V3_REQUEST_IMPORT_FAILED")

    observed_shape = "NO_RESPONSE"
    observed_transport = "NO_RESPONSE"
    observed_data_shape = "NOT_APPLICABLE"
    observed_nested_cursor = False
    observed_data_list_category = "NOT_APPLICABLE"

    def classify_shape(value: object) -> str:
        if isinstance(value, Mapping):
            if "data" in value and "pagination_key" in value:
                return "V3_CURSOR_ENVELOPE"
            if "data" in value:
                return "MAPPING_DATA_WITHOUT_CURSOR"
            if any(k in value for k in ("code", "error", "error_code", "message")):
                return "MAPPING_ERROR_OR_STATUS"
            return "MAPPING_UNRECOGNIZED"
        if isinstance(value, list):
            return "LEGACY_LIST_OR_UNEXPECTED_LIST"
        if value is None:
            return "EMPTY_RESPONSE"
        return "UNRECOGNIZED_RESPONSE_TYPE"

    def only_get(path: str, *, query: dict[str, str]) -> object:
        nonlocal observed_shape, observed_transport, observed_data_shape, observed_nested_cursor, observed_data_list_category
        if path != V3_OPEN_ORDERS_PATH or set(query) - {"account_id", "pagination_key"}:
            raise ValueError("read-only v3 request path or query rejected")
        if query.get("account_id") != account_id:
            raise ValueError("read-only v3 request account rejected")
        request = ApiRequest(path, version="v3", method="GET", query_params={})
        for key, value in query.items():
            request.add_query_param(key, value)
        response = sdk_get(request)
        if isinstance(response, (Mapping, list)) or response is None:
            observed_transport = "SDK_DECODED_VALUE"
            observed_shape = classify_shape(response)
            if isinstance(response, Mapping) and "data" in response:
                data = response["data"]
                observed_data_shape = (
                    "LIST" if isinstance(data, list) else
                    "MAPPING" if isinstance(data, Mapping) else
                    "NULL" if data is None else "SCALAR_OR_OTHER"
                )
                observed_nested_cursor = (
                    isinstance(data, Mapping) and "pagination_key" in data
                )
                observed_data_list_category = (
                    "EMPTY" if isinstance(data, list) and not data else
                    "NONEMPTY" if isinstance(data, list) else "NOT_APPLICABLE"
                )
            return response
        observed_transport = "HTTP_RESPONSE_OBJECT"
        status = getattr(response, "status_code", None)
        if status != 200:
            observed_transport = "HTTP_NON_200_OR_STATUS_UNKNOWN"
            raise ValueError("read-only broker GET failed")
        decoder = getattr(response, "json", None)
        if not callable(decoder):
            observed_transport = "HTTP_JSON_DECODER_UNAVAILABLE"
            raise ValueError("read-only broker response cannot be decoded")
        decoded = decoder()
        observed_shape = classify_shape(decoded)
        if isinstance(decoded, Mapping) and "data" in decoded:
            data = decoded["data"]
            observed_data_shape = (
                "LIST" if isinstance(data, list) else
                "MAPPING" if isinstance(data, Mapping) else
                "NULL" if data is None else "SCALAR_OR_OTHER"
            )
            observed_nested_cursor = (
                isinstance(data, Mapping) and "pagination_key" in data
            )
            observed_data_list_category = (
                "EMPTY" if isinstance(data, list) and not data else
                "NONEMPTY" if isinstance(data, list) else "NOT_APPLICABLE"
            )
        return decoded

    result = read_only_sandbox_order_inventory(
        configured_api_endpoint=endpoint,
        declared_environment=environment,
        account_id=account_id,
        read_get=only_get,
        maximum_pages=maximum_pages,
    )
    return {
        **result,
        "mode": "ISOLATED_SDK_V3_SANDBOX_GET_ONLY",
        # Category-only evidence. Never emit HTTP bodies, exception messages,
        # response keys, account/order IDs, request URLs, or credentials.
        "response_shape_category": observed_shape,
        "transport_category": observed_transport,
        "data_value_category": observed_data_shape,
        "nested_cursor_field_present": observed_nested_cursor,
        "data_list_category": observed_data_list_category,
        "account_inventory_authoritative": False,
        "source_authenticated": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
    }


def _blocked(issue: str) -> dict[str, object]:
    return {
        "mode": "ISOLATED_SDK_V3_SANDBOX_GET_ONLY",
        "issues": (issue,),
        "source_authenticated": False,
        "cursor_chain_complete": False,
        "account_inventory_authoritative": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
    }
