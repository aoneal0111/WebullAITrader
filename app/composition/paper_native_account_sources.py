"""Offline capability map for Atlas native PAPER and Webull account paths.

This is a source-code-backed classification, not a broker probe. No source
is constructed or called. Local PAPER state can prove local durability but
cannot independently confirm a remote account's working orders. Webull
transport get_orders currently makes a single page_size=100 request with
no visible completeness proof. Neither path grants startup authority.
"""
from __future__ import annotations

from dataclasses import dataclass

from .paper_account_source_preflight import (
    ReadOnlyAccountSourceCapabilities, audit_read_only_account_source,
)


@dataclass(frozen=True, slots=True)
class NativeAccountSourceAssessment:
    source: str
    declared_capabilities: dict[str, object]
    source_role: str
    requires_independent_account_inventory: bool
    operational_start_authorized: bool = False
    order_mutations_authorized: bool = False
    paper_entries_authorized: bool = False


def inspect_native_account_sources() -> tuple[NativeAccountSourceAssessment, ...]:
    """Conservative current-code inventory; never open either source."""
    sources = (
        (
            "ATLAS_LOCAL_PAPER_DURABLE_STORE",
            "LOCAL_PAPER_EXECUTION_JOURNAL",
            ReadOnlyAccountSourceCapabilities(
                source_name="ATLAS_LOCAL_PAPER_DURABLE_STORE",
                paper_account_binding=True,
                positions_read=False,
                working_orders_read=True,
                positions_pagination_proven=False,
                working_orders_pagination_proven=False,
                common_snapshot_identity=False,
                timestamp_consistency=False,
                stable_broker_order_ids=False,
                independent_source_attestation=False,
                mutations_exposed=True,
            ),
        ),
        (
            "WEBULL_NATIVE_TRANSPORT",
            "EXTERNAL_BROKER_ACCOUNT",
            ReadOnlyAccountSourceCapabilities(
                source_name="WEBULL_NATIVE_TRANSPORT",
                paper_account_binding=False,
                positions_read=True,
                working_orders_read=True,
                positions_pagination_proven=False,
                working_orders_pagination_proven=False,
                common_snapshot_identity=False,
                timestamp_consistency=False,
                stable_broker_order_ids=False,
                independent_source_attestation=False,
                mutations_exposed=True,
            ),
        ),
    )
    return tuple(
        NativeAccountSourceAssessment(
            source=name,
            source_role=role,
            declared_capabilities=audit_read_only_account_source(capabilities),
            requires_independent_account_inventory=True,
        )
        for name, role, capabilities in sources
    )
