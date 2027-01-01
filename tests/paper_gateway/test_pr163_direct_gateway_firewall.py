"""PAPER gateway enforces the inspection firewall even outside composition."""
import pytest

from app.paper_gateway.durable_store import DurablePaperExecutionStore
from app.paper_gateway.gateway import PaperOrderGateway
from app.paper_trading.order_book import PaperOrderBook


def readonly(tmp_path):
    path = tmp_path / "disposable-gateway.sqlite3"
    original = DurablePaperExecutionStore(path, account_id="paper-account")
    original.close()
    return path, DurablePaperExecutionStore(
        path, account_id="paper-account", read_only=True,
    )


def test_direct_gateway_rejects_mutating_readonly_store_before_recovery(tmp_path):
    path, store = readonly(tmp_path)
    before = path.read_bytes()
    try:
        with pytest.raises(
            RuntimeError, match="READ_ONLY_PAPER_STORE_CANNOT_MUTATE_GATEWAY",
        ):
            PaperOrderGateway(
                PaperOrderBook(), durable_store=store,
                order_mutations_enabled=True,
            )
    finally:
        store.close()
    assert path.read_bytes() == before


def test_direct_inspection_gateway_cannot_mutate_or_reconcile(tmp_path):
    path, store = readonly(tmp_path)
    before = path.read_bytes()
    try:
        gateway = PaperOrderGateway(
            PaperOrderBook(), durable_store=store,
            order_mutations_enabled=False,
        )
        assert gateway.order_mutations_enabled is False
        with pytest.raises(
            RuntimeError, match="PAPER_GATEWAY_ORDER_MUTATIONS_DISABLED",
        ):
            gateway.reconcile_temporal_validity()
        assert store.orders() == ()
        assert store.events() == ()
    finally:
        store.close()
    assert path.read_bytes() == before


@pytest.mark.parametrize("mutations", [True, False])
def test_explicit_operational_gateway_recovery_blocked_before_store_access(
    tmp_path, mutations,
):
    path, store = readonly(tmp_path)
    before = path.read_bytes()
    try:
        with pytest.raises(
            RuntimeError,
            match="PR163_OPERATIONAL_GATEWAY_MUTATION_LEASE_NOT_AUTHORIZED",
        ):
            PaperOrderGateway(
                PaperOrderBook(),
                durable_store=store,
                order_mutations_enabled=mutations,
                operational_recovery=True,
            )
    finally:
        store.close()
    assert path.read_bytes() == before


@pytest.mark.parametrize("claimed", [True, 1, "true", None])
def test_operational_gateway_cannot_accept_truthy_or_ambiguous_flags(claimed):
    with pytest.raises(
        RuntimeError,
        match="PR163_OPERATIONAL_GATEWAY_MUTATION_LEASE_NOT_AUTHORIZED",
    ):
        PaperOrderGateway(
            PaperOrderBook(),
            operational_recovery=claimed,
        )
