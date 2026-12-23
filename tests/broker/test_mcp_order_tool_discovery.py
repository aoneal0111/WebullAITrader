"""Metadata-only tool discovery is never broker account authorization."""
from dataclasses import replace

import pytest

from app.broker.mcp_client import READ_ONLY_TOOLS
from app.broker.mcp_order_tool_discovery import (
    AdvertisedToolDescriptor, inspect_mcp_open_orders_descriptor,
)


def _descriptor(**changes):
    values = dict(
        name="get_open_orders",
        input_schema={
            "type": "object",
            "properties": {
                "account_id": {"type": "string"},
                "cursor": {"type": "string"},
            },
            "required": ["account_id"],
        },
        read_only_hint=True,
        destructive_hint=False,
    )
    values.update(changes)
    return AdvertisedToolDescriptor(**values)


def _inspect(*tools):
    return inspect_mcp_open_orders_descriptor(tuple(tools))


def test_suitable_advertisement_never_calls_remote_tool_or_grants_authority():
    result = _inspect(_descriptor())
    assert result["candidate_tool_advertised"] is True
    assert result["descriptor_structurally_suitable"] is True
    assert result["issues"] == ()
    assert result["actual_read_tool_executed"] is False
    assert result["source_provenance_verified"] is False
    assert result["completeness_verified"] is False
    assert result["order_mutations_authorized"] is False
    assert result["operational_start_authorized"] is False


def test_existing_mcp_allowlist_stays_narrow():
    assert READ_ONLY_TOOLS == {
        "get_account_list", "get_account_balance", "get_account_positions"
    }
    assert "get_open_orders" not in READ_ONLY_TOOLS


@pytest.mark.parametrize("tools,issue", [
    ((), "OPEN_ORDERS_TOOL_NOT_ADVERTISED"),
    ((_descriptor(), _descriptor()), "OPEN_ORDERS_TOOL_AMBIGUOUS"),
    ((_descriptor(name="place_order"),), "OPEN_ORDERS_TOOL_NOT_ADVERTISED"),
    ((_descriptor(read_only_hint=None),), "READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT"),
    ((_descriptor(read_only_hint=False),), "READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT"),
    ((_descriptor(destructive_hint=True),), "READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT"),
    ((_descriptor(destructive_hint=None),), "READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT"),
    ((_descriptor(input_schema={}),), "OPEN_ORDERS_SCHEMA_INVALID"),
    ((_descriptor(input_schema={"type": "object", "properties": {}}),), "OPEN_ORDERS_SCHEMA_INVALID"),
    ((_descriptor(input_schema={
        "type": "object", "properties": {"cursor": {"type": "string"}},
        "required": [],
    }),), "ACCOUNT_BINDING_ARGUMENT_NOT_REQUIRED"),
    ((_descriptor(input_schema={
        "type": "object", "properties": {
            "account_id": {"type": "string"},
        },
        "required": ["account_id"],
    }),), "PAGINATION_ARGUMENT_NOT_EXPLICIT"),
    ((_descriptor(input_schema={
        "type": "object", "properties": {
            "account_id": {"type": "string"},
            "cursor": {"type": "string"},
            "page_number": {"type": "integer"},
        },
        "required": ["account_id"],
    }),), "PAGINATION_ARGUMENT_NOT_EXPLICIT"),
])
def test_unavailable_ambiguous_or_unverifiable_descriptors_block(tools, issue):
    result = _inspect(*tools)
    assert issue in result["issues"]
    assert result["descriptor_structurally_suitable"] is False
    assert result["order_mutations_authorized"] is False
    assert result["operational_start_authorized"] is False


def test_page_number_schema_can_be_candidate_only():
    descriptor = _descriptor(input_schema={
        "type": "object",
        "properties": {
            "account_id": {"type": "string"},
            "page_number": {"type": "integer"},
        },
        "required": ["account_id"],
    })
    result = _inspect(descriptor)
    assert result["descriptor_structurally_suitable"] is True
    assert result["source_provenance_verified"] is False


def test_invalid_input_fails_closed():
    report = inspect_mcp_open_orders_descriptor((object(),))
    assert "TOOL_DESCRIPTORS_UNAVAILABLE" in report["issues"]
    assert report["actual_read_tool_executed"] is False
    assert report["operational_start_authorized"] is False
