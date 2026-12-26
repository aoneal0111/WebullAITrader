"""PR163 disposable intent crash windows; no broker dispatch or live orders."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from app.paper_gateway.pr163_disposable_mutation_intents import (
    DisposableMutationIntentLedger,
)


def fixture(tmp_path):
    folder = tmp_path / "atlas-pr163-intent-crash"
    folder.mkdir()
    path = folder / "intent-test.sqlite3"
    ledger = DisposableMutationIntentLedger(path)
    ledger.prepare(
        intent_key="stop-1", account_id="paper-account",
        campaign_id="campaign-a", startup_id="startup-a",
    )
    return path


def subprocess_crash(path, action):
    source = textwrap.dedent("""
        import os
        import sys
        from app.paper_gateway.pr163_disposable_mutation_intents import (
            DisposableMutationIntentLedger,
        )
        ledger = DisposableMutationIntentLedger(sys.argv[1])
        if sys.argv[2] == "after_uncertain":
            ledger.mark_dispatch_uncertain(intent_key="stop-1")
        os._exit(79)
    """)
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", source, str(path), action],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert completed.returncode == 79, completed.stderr


def test_crash_before_dispatch_fence_preserves_prepared_state(tmp_path):
    path = fixture(tmp_path)
    subprocess_crash(path, "before_uncertain")
    restarted = DisposableMutationIntentLedger(path)
    result = restarted.inspect(intent_key="stop-1")
    assert result["state"] == "PREPARED"
    assert result["automatic_retry_authorized"] is False
    assert result["broker_dispatch_performed"] is False


def test_crash_after_dispatch_fence_preserves_uncertainty(tmp_path):
    path = fixture(tmp_path)
    subprocess_crash(path, "after_uncertain")
    restarted = DisposableMutationIntentLedger(path)
    result = restarted.inspect(intent_key="stop-1")
    assert result["state"] == "UNCERTAIN"
    assert result["automatic_retry_authorized"] is False
    with pytest.raises(RuntimeError, match="DISPATCH_REPLAY_FORBIDDEN"):
        restarted.mark_dispatch_uncertain(intent_key="stop-1")


def test_crash_and_untrusted_ack_claim_cannot_clear_uncertainty(tmp_path):
    path = fixture(tmp_path)
    subprocess_crash(path, "after_uncertain")
    restarted = DisposableMutationIntentLedger(path)
    with pytest.raises(RuntimeError, match="INDEPENDENT_ACK_VERIFIER_NOT_IMPLEMENTED"):
        restarted.acknowledge(
            intent_key="stop-1", reference="unsupported",
            verified_external_evidence=True,
        )
    after = DisposableMutationIntentLedger(path).inspect(intent_key="stop-1")
    assert after["state"] == "UNCERTAIN"
    assert after["ack_reference"] is None
    assert after["order_mutations_authorized"] is False
