"""Native account-source review is offline and nonauthorizing."""
from pathlib import Path

from app.composition.paper_native_account_sources import (
    inspect_native_account_sources,
)


def test_native_sources_are_distinct_and_both_blocked():
    local, webull = inspect_native_account_sources()
    assert local.source == "ATLAS_LOCAL_PAPER_DURABLE_STORE"
    assert local.source_role == "LOCAL_PAPER_EXECUTION_JOURNAL"
    assert webull.source == "WEBULL_NATIVE_TRANSPORT"
    assert webull.source_role == "EXTERNAL_BROKER_ACCOUNT"
    for result in (local, webull):
        assert result.requires_independent_account_inventory is True
        assert result.operational_start_authorized is False
        assert result.order_mutations_authorized is False
        assert result.paper_entries_authorized is False
        assert result.declared_capabilities["declared_capabilities_complete"] is False
        assert result.declared_capabilities["account_inventory_authoritative"] is False


def test_local_paper_journal_does_not_substitute_for_broker_inventory():
    local, _ = inspect_native_account_sources()
    gaps = local.declared_capabilities["gaps"]
    assert "ACCOUNT_POSITIONS_READER_MISSING" in gaps
    assert "POSITIONS_COMPLETENESS_PROOF_MISSING" in gaps
    assert "SOURCE_ATTESTATION_MISSING" in gaps


def test_native_webull_transport_has_no_complete_order_page_proof():
    _, webull = inspect_native_account_sources()
    gaps = webull.declared_capabilities["gaps"]
    assert "WORKING_ORDERS_COMPLETENESS_PROOF_MISSING" in gaps
    assert "POSITIONS_COMPLETENESS_PROOF_MISSING" in gaps
    assert "PAPER_ACCOUNT_BINDING_MISSING" in gaps
    assert "MUTATION_CAPABILITY_EXPOSED" in gaps


def test_native_source_review_is_not_wired_to_broker_or_launcher():
    src = Path("app/composition/paper_native_account_sources.py").read_text(
        encoding="utf-8",
    )
    assert "create_desktop_composition(" not in src
    assert "build_webull_broker(" not in src
    assert ".get_orders(" not in src
    assert ".get_positions(" not in src
    assert "dispatch_submit(" not in src
    assert "dispatch_cancel(" not in src
    assert "dispatch_replace(" not in src


def test_native_transport_current_order_read_is_single_unverified_page():
    src = Path("app/webull/transport.py").read_text(encoding="utf-8")
    start = src.index("    def get_orders(self):")
    end = src.index("    def get_cash(self):", start)
    order_reader = src[start:end]
    assert '"/openapi/trade/order/open"' in order_reader
    assert '"page_size": "100"' in order_reader
    assert "next_cursor" not in order_reader
    assert "page_number" not in order_reader
