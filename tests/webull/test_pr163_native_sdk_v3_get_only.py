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
