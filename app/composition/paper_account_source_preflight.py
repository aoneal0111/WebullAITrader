"""PR163 non-authorizing read-only PAPER account source capability audit.

Inspect adapter *interfaces*, not broker state. An account positions API
without complete working orders and pagination evidence can never establish
safe startup. No connection, credentials, execution, or filesystem reads.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ReadOnlyAccountSourceCapabilities:
    source_name: str
    paper_account_binding: bool
    positions_read: bool
    working_orders_read: bool
    positions_pagination_proven: bool
    working_orders_pagination_proven: bool
    common_snapshot_identity: bool
    timestamp_consistency: bool
    stable_broker_order_ids: bool
    independent_source_attestation: bool
    mutations_exposed: bool


def audit_read_only_account_source(
    capabilities: ReadOnlyAccountSourceCapabilities | None,
) -> dict[str, object]:
    """Classify declared capabilities; declarations never prove authenticity."""
    if type(capabilities) is not ReadOnlyAccountSourceCapabilities:
        return _report(("SOURCE_CAPABILITIES_MISSING",))
    gaps = []
    if not capabilities.source_name.strip():
        gaps.append("SOURCE_IDENTITY_MISSING")
    for field_name, issue in (
        ("paper_account_binding", "PAPER_ACCOUNT_BINDING_MISSING"),
        ("positions_read", "ACCOUNT_POSITIONS_READER_MISSING"),
        ("working_orders_read", "ACCOUNT_WORKING_ORDERS_READER_MISSING"),
        ("positions_pagination_proven", "POSITIONS_COMPLETENESS_PROOF_MISSING"),
        ("working_orders_pagination_proven", "WORKING_ORDERS_COMPLETENESS_PROOF_MISSING"),
        ("common_snapshot_identity", "CROSS_STREAM_SNAPSHOT_ID_MISSING"),
        ("timestamp_consistency", "CROSS_STREAM_TIMESTAMP_PROOF_MISSING"),
        ("stable_broker_order_ids", "STABLE_BROKER_ORDER_IDS_MISSING"),
        ("independent_source_attestation", "SOURCE_ATTESTATION_MISSING"),
    ):
        if getattr(capabilities, field_name) is not True:
            gaps.append(issue)
    if capabilities.mutations_exposed is not False:
        gaps.append("MUTATION_CAPABILITY_EXPOSED")
    return _report(tuple(gaps))


def _report(gaps: tuple[str, ...]) -> dict[str, object]:
    return {
        "mode": "READ_ONLY_ACCOUNT_SOURCE_CAPABILITY_PREFLIGHT",
        "declared_capabilities_complete": not gaps,
        "gaps": gaps,
        "source_provenance_verified": False,
        "account_inventory_authoritative": False,
        "order_ownership_authoritative": False,
        "order_mutations_authorized": False,
        "operational_start_authorized": False,
        "paper_entries_authorized": False,
        "next_gate": "IMPLEMENT_AND_INDEPENDENTLY_VERIFY_COMPLETE_PAPER_ACCOUNT_EXPORT",
    }


def existing_webull_mcp_client_capabilities() -> ReadOnlyAccountSourceCapabilities:
    """Conservative documented capabilities of app.broker.mcp_client.

    The current client has get_positions, get_accounts, and get_balance,
    but has no get_open_orders/get_working_orders API and returns a list
    without explicit pagination metadata. This is intentionally BLOCKED.
    """
    return ReadOnlyAccountSourceCapabilities(
        source_name="WEBULL_MCP_EXISTING_ACCOUNT_READ_API",
        paper_account_binding=False,
        positions_read=True,
        working_orders_read=False,
        positions_pagination_proven=False,
        working_orders_pagination_proven=False,
        common_snapshot_identity=False,
        timestamp_consistency=False,
        stable_broker_order_ids=False,
        independent_source_attestation=False,
        mutations_exposed=False,
    )
