"""Review advertised MCP order-read tool descriptors without executing a tool.

This is a metadata-only candidate classifier. Self-declared read-only hints
are NOT an attestation that a remote tool is safe, complete, or PAPER bound.
It intentionally cannot connect, invoke a tool, or grant startup authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True, slots=True)
class AdvertisedToolDescriptor:
    name: str
    input_schema: Mapping[str, object]
    read_only_hint: bool | None
    destructive_hint: bool | None


def inspect_mcp_open_orders_descriptor(
    descriptors: tuple[AdvertisedToolDescriptor, ...] | None,
) -> dict[str, object]:
    """Require a unique, typed descriptor with explicit account and page scope."""
    issues: list[str] = []
    if not isinstance(descriptors, tuple) or any(
        type(descriptor) is not AdvertisedToolDescriptor for descriptor in descriptors
    ):
        return _blocked(("TOOL_DESCRIPTORS_UNAVAILABLE",))
    candidates = [d for d in descriptors if d.name == "get_open_orders"]
    if not candidates:
        return _blocked(("OPEN_ORDERS_TOOL_NOT_ADVERTISED",))
    if len(candidates) != 1:
        return _blocked(("OPEN_ORDERS_TOOL_AMBIGUOUS",))
    tool = candidates[0]
    if tool.read_only_hint is not True or tool.destructive_hint is not False:
        issues.append("READ_ONLY_TOOL_ANNOTATIONS_INSUFFICIENT")
    schema = tool.input_schema
    if not isinstance(schema, Mapping) or schema.get("type") != "object":
        return _blocked(tuple(issues + ["OPEN_ORDERS_SCHEMA_INVALID"]))
    properties = schema.get("properties")
    required = schema.get("required")
    if (not isinstance(properties, Mapping)
        or not isinstance(required, (list, tuple))
        or not all(isinstance(x, str) for x in required)):
        return _blocked(tuple(issues + ["OPEN_ORDERS_SCHEMA_INVALID"]))
    if ("account_id" not in properties or "account_id" not in required
        or not isinstance(properties["account_id"], Mapping)
        or properties["account_id"].get("type") != "string"):
        issues.append("ACCOUNT_BINDING_ARGUMENT_NOT_REQUIRED")
    # Exactly one supported pagination mechanism must be explicit. An unpaged
    # result may omit orders even when the broker returns an empty list.
    pagination_arguments = ("cursor", "page_number")
    advertised = [
        argument for argument in pagination_arguments
        if argument in properties and isinstance(properties[argument], Mapping)
        and properties[argument].get("type") in (
            ("string",) if argument == "cursor" else ("integer",)
        )
    ]
    if len(advertised) != 1:
        issues.append("PAGINATION_ARGUMENT_NOT_EXPLICIT")
    return {
        **_blocked(tuple(dict.fromkeys(issues))),
        "candidate_tool_advertised": True,
        "descriptor_structurally_suitable": not issues,
    }


def _blocked(issues: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "MCP_METADATA_ONLY_ORDER_READER_DISCOVERY",
        "issues": issues,
        "candidate_tool_advertised": False,
        "descriptor_structurally_suitable": False,
        "source_provenance_verified": False,
        "completeness_verified": False,
        "actual_read_tool_executed": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "INDEPENDENT_READ_ONLY_TOOL_SEMANTICS_AND_COMPLETENESS_PROOF",
    }
