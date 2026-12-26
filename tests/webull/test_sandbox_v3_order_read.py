"""Sandbox-only v3 reader never mutates and never authorizes Atlas."""
import pytest

from app.webull.sandbox_v3_order_read import read_only_sandbox_order_inventory

URL = "https://api.sandbox.webull.com"
ACCOUNT = "synthetic-paper"


class RecordingGet:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def __call__(self, path, *, query):
        self.calls.append((path, dict(query)))
        return next(self.pages)


def _run(client, **kw):
    params = dict(
        configured_api_endpoint=URL,
        declared_environment="PAPER",
        account_id=ACCOUNT,
        read_get=client,
    )
    params.update(kw)
    return read_only_sandbox_order_inventory(**params)


def test_approved_scope_uses_only_native_get_and_passes_cursor():
    reader = RecordingGet((
        {"data": [{"account_id": ACCOUNT, "client_order_id": "stop-one"}],
         "pagination_key": "next"},
        {"data": [], "pagination_key": None},
    ))
    result = _run(reader)
    assert reader.calls == [
        ("/trading/orders/open-orders/list", {"account_id": ACCOUNT}),
        ("/trading/orders/open-orders/list",
         {"account_id": ACCOUNT, "pagination_key": "next"}),
    ]
    assert result["cursor_chain_complete"] is True
    assert result["order_count"] == 1
    assert result["source_authenticated"] is False
    assert result["account_inventory_authoritative"] is False
    assert result["operational_start_authorized"] is False
    assert result["order_mutations_authorized"] is False
    assert result["paper_entries_authorized"] is False
    assert "stop-one" not in repr(result)
    assert ACCOUNT not in repr(result)


@pytest.mark.parametrize("changes", [
    {"configured_api_endpoint": "https://api.webull.com"},
    {"configured_api_endpoint": "https://api.sandbox.webull.com/"},
    {"configured_api_endpoint": "https://api.sandbox.webull.com@evil.example"},
    {"declared_environment": "LIVE"},
    {"declared_environment": ""},
    {"account_id": ""},
    {"read_get": None},
])
def test_unsafe_scope_never_calls_reader(changes):
    reader = RecordingGet(())
    if "read_get" not in changes:
        changes["read_get"] = reader
    result = _run(reader, **changes)
    assert reader.calls == []
    assert result["issues"] == ("SANDBOX_ACCOUNT_SCOPE_NOT_VERIFIED",)
    assert result["operational_start_authorized"] is False


def test_failed_get_is_contained_and_does_not_report_completeness():
    def failed(*args, **kwargs):
        raise RuntimeError("synthetic network failure")
    result = _run(failed)
    assert result["issues"] == ("OFFLINE_V3_PAGE_READ_FAILED",)
    assert result["cursor_chain_complete"] is False
    assert result["order_mutations_authorized"] is False


def test_missing_record_account_id_still_blocks():
    reader = RecordingGet((
        {"data": [{"client_order_id": "stop-one"}], "pagination_key": None},
    ))
    result = _run(reader)
    assert result["issues"] == ("OFFLINE_V3_ORDER_ACCOUNT_UNVERIFIED",)
    assert result["operational_start_authorized"] is False


def test_adapter_not_invoked_by_operational_transport():
    from pathlib import Path
    operational = Path("app/webull/transport.py").read_text(encoding="utf-8")
    assert "read_only_sandbox_order_inventory" not in operational
    source = Path("app/webull/sandbox_v3_order_read.py").read_text(encoding="utf-8")
    assert ".post(" not in source
    assert "dispatch_submit(" not in source
    assert "dispatch_cancel(" not in source
    assert "dispatch_replace(" not in source
    assert "WebullBrokerTransport(" not in source
