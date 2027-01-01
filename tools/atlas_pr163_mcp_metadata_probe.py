"""Operator-invoked, metadata-only MCP catalog probe for PR163.

Uses MCP list_tools, never call_tool. No account information, orders,
credentials, or trade actions are requested. A passing descriptor review
does not authorize Atlas startup. The URL must be loopback HTTP without
userinfo, query, or fragment; no implicit remote endpoint is supported.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.broker.mcp_order_tool_discovery import (
    AdvertisedToolDescriptor, inspect_mcp_open_orders_descriptor,
)


def validate_loopback_mcp_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("LOCAL_MCP_URL_REQUIRED")
    parsed = urlsplit(value)
    if (parsed.scheme != "http"
        or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
        or parsed.path not in ("/mcp", "/mcp/")):
        raise ValueError("LOCAL_MCP_URL_REJECTED")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("LOCAL_MCP_URL_REJECTED") from exc
    if port is None:
        raise ValueError("LOCAL_MCP_PORT_REQUIRED")
    return value


def sanitize_descriptor(tool: object) -> AdvertisedToolDescriptor:
    name = getattr(tool, "name", None)
    schema = getattr(tool, "inputSchema", None)
    hints = getattr(tool, "annotations", None)
    if not isinstance(name, str) or not isinstance(schema, dict):
        raise ValueError("MCP_TOOL_METADATA_INVALID")
    return AdvertisedToolDescriptor(
        name=name,
        input_schema=schema,
        read_only_hint=getattr(hints, "readOnlyHint", None),
        destructive_hint=getattr(hints, "destructiveHint", None),
    )


async def inspect_local_mcp_catalog(url: str) -> dict[str, object]:
    """Request only MCP catalog metadata, never execute a listed tool."""
    import anyio
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    validate_loopback_mcp_url(url)
    with anyio.fail_after(12):
        async with streamable_http_client(url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
    # A paginated catalog is not a complete inventory. Never infer that an
    # endpoint is missing from an incomplete catalog view.
    if getattr(result, "nextCursor", None):
        return _error("MCP_CATALOG_PAGINATION_UNVERIFIED")
    try:
        descriptors = tuple(sanitize_descriptor(tool) for tool in result.tools)
        report = inspect_mcp_open_orders_descriptor(descriptors)
        return {
            "mode": "LOCAL_MCP_CATALOG_METADATA_ONLY",
            "catalog_tool_count": len(descriptors),
            "candidate_advertised": report["candidate_tool_advertised"],
            "descriptor_structurally_suitable": report["descriptor_structurally_suitable"],
            "issues": report["issues"],
            "tool_invocation_performed": False,
            "account_data_retrieved": False,
            "account_authority_verified": False,
            "operational_start_authorized": False,
            "order_mutations_authorized": False,
        }
    except Exception:
        return _error("MCP_CATALOG_METADATA_INVALID")


def _error(code: str) -> dict[str, object]:
    return {
        "mode": "LOCAL_MCP_CATALOG_METADATA_ONLY",
        "candidate_advertised": False,
        "descriptor_structurally_suitable": False,
        "issues": (code,),
        "tool_invocation_performed": False,
        "account_data_retrieved": False,
        "account_authority_verified": False,
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="PR163 loopback MCP catalog-only probe")
    parser.add_argument("--url", required=True, help="Local MCP endpoint, e.g. http://127.0.0.1:8765/mcp")
    args = parser.parse_args()
    try:
        url = validate_loopback_mcp_url(args.url)
        result = asyncio.run(inspect_local_mcp_catalog(url))
    except Exception:
        result = _error("MCP_CATALOG_UNAVAILABLE")
    print(json.dumps(result, sort_keys=True))
    return 0 if not result["issues"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
