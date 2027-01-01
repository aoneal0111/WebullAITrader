"""PR163 catalog probe is local-only and never exercises account commands."""
from types import SimpleNamespace

import pytest

from tools.atlas_pr163_mcp_metadata_probe import (
    sanitize_descriptor, validate_loopback_mcp_url,
)
from app.broker.mcp_order_tool_discovery import (
    inspect_mcp_open_orders_descriptor,
)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765/mcp",
    "http://localhost:8765/mcp",
    "http://[::1]:8765/mcp",
    "http://127.0.0.1:8765/mcp/",
])
def test_only_loopback_metadata_endpoint_is_accepted(url):
    assert validate_loopback_mcp_url(url) == url


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8765/mcp",
    "http://example.com:8765/mcp",
    "http://127.0.0.1/mcp",
    "http://127.0.0.1:8765/other",
    "http://user:secret@127.0.0.1:8765/mcp",
    "http://127.0.0.1:8765/mcp?token=secret",
    "http://127.0.0.1:8765/mcp#fragment",
    "http://127.0.0.1:invalid/mcp",
    "file:///tmp/mcp",
])
def test_remote_or_unsafe_probe_url_is_rejected(url):
    with pytest.raises(ValueError):
        validate_loopback_mcp_url(url)


def test_mcp_tool_annotations_are_reviewed_without_execution():
    tool = SimpleNamespace(
        name="get_open_orders",
        inputSchema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string"},
                "cursor": {"type": "string"},
            },
            "required": ["account_id"],
        },
        annotations=SimpleNamespace(readOnlyHint=True, destructiveHint=False),
    )
    descriptor = sanitize_descriptor(tool)
    report = inspect_mcp_open_orders_descriptor((descriptor,))
    assert report["candidate_tool_advertised"] is True
    assert report["descriptor_structurally_suitable"] is True
    assert report["operational_start_authorized"] is False
    assert report["order_mutations_authorized"] is False


def test_unannotated_tool_does_not_establish_readonly_safety():
    descriptor = sanitize_descriptor(SimpleNamespace(
        name="get_open_orders",
        inputSchema={
            "type": "object",
            "properties": {"account_id": {"type": "string"}, "cursor": {"type": "string"}},
            "required": ["account_id"],
        },
        annotations=None,
    ))
    report = inspect_mcp_open_orders_descriptor((descriptor,))
    assert "READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT" in report["issues"]
    assert report["operational_start_authorized"] is False


def test_invalid_mcp_tool_descriptor_is_rejected():
    with pytest.raises(ValueError):
        sanitize_descriptor(SimpleNamespace(name="get_open_orders", inputSchema=None))


def test_probe_source_has_no_account_or_order_execution(monkeypatch):
    from pathlib import Path
    source = Path("tools/atlas_pr163_mcp_metadata_probe.py").read_text(encoding="utf-8")
    # The catalog call is the only MCP session operation other than initialize.
    assert "await session.list_tools()" in source
    assert "session.call_tool(" not in source
    assert "session.get_account" not in source
    assert "place_order(" not in source
    assert "cancel_order(" not in source
    assert "modify_order(" not in source
