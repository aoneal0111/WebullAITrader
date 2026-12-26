"""Disposable intent journal never retries ambiguous broker submissions."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3

import pytest

from app.paper_gateway.pr163_disposable_mutation_intents import (
    DisposableMutationIntentLedger,
)


def ledger_path(tmp_path):
    folder = tmp_path / "atlas-pr163-intent-synthetic"
    folder.mkdir()
    return folder / "intent-test.sqlite3"


def prepared(ledger, key="order-1"):
    return ledger.prepare(
        intent_key=key, account_id="paper-account",
        campaign_id="campaign-a", startup_id="startup-a",
    )


def no_authority(result):
    assert result["automatic_retry_authorized"] is False
    assert result["order_mutations_authorized"] is False
    assert result["operational_start_authorized"] is False
    assert result["broker_dispatch_performed"] is False


def test_ambiguous_intent_quarantined_across_restarts(tmp_path):
    path = ledger_path(tmp_path)
    ledger = DisposableMutationIntentLedger(path)
    assert prepared(ledger)["state"] == "PREPARED"
    assert ledger.mark_dispatch_uncertain(intent_key="order-1")["state"] == "UNCERTAIN"
    restarted = DisposableMutationIntentLedger(path)
    result = restarted.inspect(intent_key="order-1")
    assert result["state"] == "UNCERTAIN"
    no_authority(result)
    with pytest.raises(RuntimeError, match="DISPATCH_REPLAY_FORBIDDEN"):
        restarted.mark_dispatch_uncertain(intent_key="order-1")
    assert prepared(restarted)["state"] == "UNCERTAIN"


def test_no_unverified_ack_can_clear_uncertainty(tmp_path):
    ledger = DisposableMutationIntentLedger(ledger_path(tmp_path))
    prepared(ledger)
    ledger.mark_dispatch_uncertain(intent_key="order-1")
    with pytest.raises(RuntimeError, match="EXTERNAL_ACK_EVIDENCE_REQUIRED"):
        ledger.acknowledge(intent_key="order-1", reference="claimed")
    assert ledger.inspect(intent_key="order-1")["state"] == "UNCERTAIN"


def test_verified_ack_is_durable_and_cannot_replay(tmp_path):
    path = ledger_path(tmp_path)
    ledger = DisposableMutationIntentLedger(path)
    prepared(ledger)
    ledger.mark_dispatch_uncertain(intent_key="order-1")
    result = ledger.acknowledge(
        intent_key="order-1", reference="synthetic-evidence",
        verified_external_evidence=True,
    )
    assert result["state"] == "ACKNOWLEDGED"
    no_authority(result)
    restarted = DisposableMutationIntentLedger(path)
    assert restarted.inspect(intent_key="order-1")["ack_reference"] == "synthetic-evidence"
    with pytest.raises(RuntimeError, match="DISPATCH_REPLAY_FORBIDDEN"):
        restarted.mark_dispatch_uncertain(intent_key="order-1")
    with pytest.raises(RuntimeError, match="ACK_TRANSITION_FORBIDDEN"):
        restarted.acknowledge(
            intent_key="order-1", reference="duplicate",
            verified_external_evidence=True,
        )


def test_reusing_idempotency_key_for_different_campaign_forbidden(tmp_path):
    ledger = DisposableMutationIntentLedger(ledger_path(tmp_path))
    prepared(ledger)
    with pytest.raises(RuntimeError, match="IDENTITY_REUSE_FORBIDDEN"):
        ledger.prepare(
            intent_key="order-1", account_id="paper-account",
            campaign_id="campaign-b", startup_id="startup-a",
        )
    assert ledger.inspect(intent_key="order-1")["campaign_id"] == "campaign-a"


def test_concurrent_preparation_yields_one_intent(tmp_path):
    path = ledger_path(tmp_path)
    ledger = DisposableMutationIntentLedger(path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: prepared(ledger), range(8)))
    assert all(result["state"] == "PREPARED" for result in results)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM simulated_mutation_intents").fetchone()[0] == 1


def test_concurrent_dispatch_claim_allows_only_one_transition(tmp_path):
    ledger = DisposableMutationIntentLedger(ledger_path(tmp_path))
    prepared(ledger)

    def attempt(_):
        try:
            return ledger.mark_dispatch_uncertain(intent_key="order-1")["state"]
        except RuntimeError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, range(6)))
    assert results.count("UNCERTAIN") == 1
    assert sum("DISPATCH_REPLAY_FORBIDDEN" in result for result in results) == 5
    assert ledger.inspect(intent_key="order-1")["state"] == "UNCERTAIN"


def test_intent_path_cannot_target_actual_paper_database(tmp_path):
    real = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(ValueError, match="DISPOSABLE_INTENT_PATH_REQUIRED"):
        DisposableMutationIntentLedger(real)
    assert not real.exists()


def test_operational_start_remains_blocked(tmp_path):
    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    ledger = DisposableMutationIntentLedger(ledger_path(tmp_path))
    ledger.mark_dispatch_uncertain(intent_key="order-1") if False else None
    target = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED"):
        create_paper_trading_command_composition(
            operational_recovery=True, persistence_path=str(target),
        )
    assert not target.exists()
