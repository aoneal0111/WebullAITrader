"""Native SDK v3 GET-only bridge exercises genuine ApiRequest without network."""
from app.webull.native_sdk_v3_get_only import (
    SANDBOX_ENDPOINT, V3_OPEN_ORDERS_PATH, inspect_native_sdk_v3_open_orders,
)


class FakeAuthenticatedSdkTransport:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.requests = []

    def get_response(self, request):
        self.requests.append(request)
        return next(self.pages)


class Client:
    def __init__(self, pages):
        class OrderV3:
            pass
        self.order_v3 = OrderV3()
        self.order_v3.client = FakeAuthenticatedSdkTransport(pages)


def run(client, **kw):
    params = dict(endpoint=SANDBOX_ENDPOINT, environment="PAPER",
                  account_id="synthetic-paper", trade_client=client)
    params.update(kw)
    report = inspect_native_sdk_v3_open_orders(**params)
    assert report["operational_start_authorized"] is False
    assert report["order_mutations_authorized"] is False
    assert report["paper_entries_authorized"] is False
    assert report["account_inventory_authoritative"] is False
    return report


def test_sdk_v3_request_construction_and_two_pages(monkeypatch):
    import webull.core.request as request_module

    class RecordingApiRequest:
        def __init__(self, path, *, version, method, query_params):
            self.path = path
            self.version = version
            self.method = method
            self.query = dict(query_params)
        def add_query_param(self, name, value):
            self.query[name] = value

    monkeypatch.setattr(request_module, "ApiRequest", RecordingApiRequest)
    client = Client([
        {"data": [{
            "account_id": "synthetic-paper", "client_order_id": "stop-a",
        }], "pagination_key": "next"},
        {"data": [], "pagination_key": None},
    ])
    report = run(client)
    assert report["cursor_chain_complete"] is True
    assert report["order_count"] == 1
    assert report["source_authenticated"] is False
    assert report["issues"] == ("OFFLINE_V3_SOURCE_ATTESTATION_UNVERIFIED",)
    requests = client.order_v3.client.requests
    assert [(r.path, r.version, r.method, r.query) for r in requests] == [
        (V3_OPEN_ORDERS_PATH, "v3", "GET", {"account_id": "synthetic-paper"}),
        (V3_OPEN_ORDERS_PATH, "v3", "GET",
         {"account_id": "synthetic-paper", "pagination_key": "next"}),
    ]
    assert "stop-a" not in repr(report)


def test_unsafe_endpoint_blocks_before_any_sdk_call():
    client = Client([])
    report = run(client, endpoint="https://api.webull.com")
    assert report["issues"] == ("SANDBOX_ACCOUNT_SCOPE_NOT_VERIFIED",)
    assert client.order_v3.client.requests == []


def test_missing_get_transport_fails_closed():
    client = Client([])
    client.order_v3.client = object()
    report = run(client)
    assert report["issues"] == ("SDK_AUTHENTICATED_GET_TRANSPORT_MISSING",)


def test_invalid_v3_response_never_authorizes():
    client = Client([{"data": [], "pagination_key": "unending"}])
    report = run(client, maximum_pages=1)
    assert report["issues"] == ("OFFLINE_V3_PAGE_LIMIT_EXCEEDED",)
    assert report["cursor_chain_complete"] is False


def test_module_never_imported_by_operational_transport():
    from pathlib import Path
    src = Path("app/webull/native_sdk_v3_get_only.py").read_text(encoding="utf-8")
    operational = Path("app/webull/transport.py").read_text(encoding="utf-8")
    assert "native_sdk_v3_get_only" not in operational
    for forbidden in (
        ".post(", "place_order(", "cancel_order(", "replace_order(",
        "dispatch_submit(", "dispatch_cancel(", "dispatch_replace(",
    ):
        assert forbidden not in src


def test_sanitized_mapping_error_category_never_leaks_broker_response():
    secret = "unprintable-sensitive-broker-response"
    report = run(Client([{
        "code": "SENSITIVE_CODE", "message": secret,
        "account_id": "other-account",
    }]))
    assert report["issues"] == ("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",)
    assert report["response_shape_category"] == "MAPPING_ERROR_OR_STATUS"
    assert report["transport_category"] == "SDK_DECODED_VALUE"
    assert secret not in repr(report)
    assert "SENSITIVE_CODE" not in repr(report)
    assert "other-account" not in repr(report)


def test_data_without_cursor_is_diagnostic_only():
    report = run(Client([{"data": []}]))
    assert report["issues"] == ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)
    assert report["response_shape_category"] == "MAPPING_DATA_WITHOUT_CURSOR"
    assert report["cursor_chain_complete"] is False


def test_legacy_list_is_never_assumed_to_be_v3():
    report = run(Client([[]]))
    assert report["issues"] == ("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",)
    assert report["response_shape_category"] == "LEGACY_LIST_OR_UNEXPECTED_LIST"


def test_empty_sdk_value_is_unrecognized():
    report = run(Client([None]))
    assert report["issues"] == ("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",)
    assert report["response_shape_category"] == "EMPTY_RESPONSE"


def test_valid_v3_envelope_reports_shape_but_not_authority():
    report = run(Client([{"data": [], "pagination_key": None}]))
    assert report["response_shape_category"] == "V3_CURSOR_ENVELOPE"
    assert report["cursor_chain_complete"] is True
    assert report["source_authenticated"] is False


def test_nested_data_shape_is_categorical_only():
    sensitive = "private-client-order-id"
    report = run(Client([{"data": {
        "pagination_key": None,
        "orders": [{"client_order_id": sensitive}],
    }}]))
    assert report["issues"] == ("OFFLINE_V3_PAGE_RECORDS_INVALID",) or report["issues"] == ("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",)
    assert report["data_value_category"] == "MAPPING"
    assert report["nested_cursor_field_present"] is True
    assert sensitive not in repr(report)


def test_data_list_without_cursor_reports_list_category():
    report = run(Client([{"data": []}]))
    assert report["data_value_category"] == "LIST"
    assert report["nested_cursor_field_present"] is False


def test_data_null_without_cursor_reports_null_category():
    report = run(Client([{"data": None}]))
    assert report["data_value_category"] == "NULL"
    assert report["nested_cursor_field_present"] is False


def test_cursorless_empty_data_list_remains_unverified():
    report = run(Client([{"data": []}]))
    assert report["data_list_category"] == "EMPTY"
    assert report["issues"] == ("OFFLINE_V3_EMPTY_CURSORLESS_TERMINAL_UNATTESTED",)
    assert report["cursor_chain_complete"] is False
    assert report["account_inventory_authoritative"] is False


def test_cursorless_nonempty_data_list_remains_unverified_and_redacted():
    sensitive = "private-account-order-identity"
    report = run(Client([{"data": [{
        "client_order_id": sensitive,
        "account_id": "synthetic-paper",
    }]}]))
    assert report["data_list_category"] == "NONEMPTY"
    assert report["issues"] == ("OFFLINE_V3_RESPONSE_ENVELOPE_INVALID",)
    assert report["cursor_chain_complete"] is False
    assert sensitive not in repr(report)
