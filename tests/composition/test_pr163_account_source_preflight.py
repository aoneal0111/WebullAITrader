"""PR163 account-source capability audit. Never connects to an account."""
from dataclasses import replace

import pytest

from app.composition.paper_account_source_preflight import (
    ReadOnlyAccountSourceCapabilities,
    audit_read_only_account_source,
    existing_webull_mcp_client_capabilities,
)


def _complete():
    return ReadOnlyAccountSourceCapabilities(
        source_name="synthetic-offline-exporter",
        paper_account_binding=True,
        positions_read=True,
        working_orders_read=True,
        positions_pagination_proven=True,
        working_orders_pagination_proven=True,
        common_snapshot_identity=True,
        timestamp_consistency=True,
        stable_broker_order_ids=True,
        independent_source_attestation=True,
        mutations_exposed=False,
    )


def test_existing_client_missing_orders_and_pagination_cannot_authorize():
    capabilities = existing_webull_mcp_client_capabilities()
    report = audit_read_only_account_source(capabilities)
    assert "ACCOUNT_WORKING_ORDERS_READER_MISSING" in report["gaps"]
    assert "POSITIONS_COMPLETENESS_PROOF_MISSING" in report["gaps"]
    assert "WORKING_ORDERS_COMPLETENESS_PROOF_MISSING" in report["gaps"]
    assert report["declared_capabilities_complete"] is False
    assert report["order_mutations_authorized"] is False
    assert report["operational_start_authorized"] is False
    assert report["paper_entries_authorized"] is False


def test_all_declared_capabilities_still_not_proof_of_authority():
    report = audit_read_only_account_source(_complete())
    assert report["declared_capabilities_complete"] is True
    assert report["gaps"] == ()
    assert report["source_provenance_verified"] is False
    assert report["account_inventory_authoritative"] is False
    assert report["order_ownership_authoritative"] is False
    assert report["operational_start_authorized"] is False


@pytest.mark.parametrize("field,issue", [
    ("paper_account_binding", "PAPER_ACCOUNT_BINDING_MISSING"),
    ("positions_read", "ACCOUNT_POSITIONS_READER_MISSING"),
    ("working_orders_read", "ACCOUNT_WORKING_ORDERS_READER_MISSING"),
    ("positions_pagination_proven", "POSITIONS_COMPLETENESS_PROOF_MISSING"),
    ("working_orders_pagination_proven", "WORKING_ORDERS_COMPLETENESS_PROOF_MISSING"),
    ("common_snapshot_identity", "CROSS_STREAM_SNAPSHOT_ID_MISSING"),
    ("timestamp_consistency", "CROSS_STREAM_TIMESTAMP_PROOF_MISSING"),
    ("stable_broker_order_ids", "STABLE_BROKER_ORDER_IDS_MISSING"),
    ("independent_source_attestation", "SOURCE_ATTESTATION_MISSING"),
])
def test_each_missing_capability_blocks_readiness(field, issue):
    report = audit_read_only_account_source(replace(_complete(), **{field: False}))
    assert issue in report["gaps"]
    assert report["declared_capabilities_complete"] is False
    assert report["operational_start_authorized"] is False


def test_exposing_mutation_capability_blocks_readonly_boundary():
    report = audit_read_only_account_source(
        replace(_complete(), mutations_exposed=True),
    )
    assert "MUTATION_CAPABILITY_EXPOSED" in report["gaps"]
    assert report["order_mutations_authorized"] is False


def test_missing_capability_declaration_fails_closed():
    report = audit_read_only_account_source(None)
    assert report["gaps"] == ("SOURCE_CAPABILITIES_MISSING",)
    assert report["operational_start_authorized"] is False


def test_missing_source_identity_fails_closed():
    report = audit_read_only_account_source(replace(_complete(), source_name=""))
    assert "SOURCE_IDENTITY_MISSING" in report["gaps"]
    assert report["paper_entries_authorized"] is False
