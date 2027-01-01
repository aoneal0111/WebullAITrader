"""Cross-process disposable PR163 generation and crash recovery tests.

Only tests synthetic SQLite files under tmp_path. Operational startup stays blocked.
"""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

from app.paper_gateway.pr163_disposable_generation_fence import (
    DisposableRecoveryGenerationFence,
)


def fence_path(tmp_path):
    folder = tmp_path / "atlas-pr163-lease-processes"
    folder.mkdir()
    return folder / "lease-test.sqlite3"


def child_environment():
    env = os.environ.copy()
    repo = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = repo + os.pathsep + env.get("PYTHONPATH", "")
    return env


def test_concurrent_separate_processes_cannot_reuse_generation(tmp_path):
    db = fence_path(tmp_path)
    DisposableRecoveryGenerationFence(db)
    script = textwrap.dedent("""
        import sys
        from app.paper_gateway.pr163_disposable_generation_fence import (
            DisposableRecoveryGenerationFence,
        )
        print(DisposableRecoveryGenerationFence(sys.argv[1]).invalidate(
            account_id="paper-account",
            campaign_id="campaign-a",
            startup_id=sys.argv[2],
        ), flush=True)
    """)
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(db), "process-" + str(i)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=child_environment(),
        )
        for i in range(4)
    ]
    results = [p.communicate(timeout=20) for p in processes]
    assert [p.returncode for p in processes] == [0] * 4, results
    assert sorted(int(out.strip()) for out, _ in results) == [1, 2, 3, 4]
    reopened = DisposableRecoveryGenerationFence(db).snapshot()
    assert reopened["generation"] == 4
    assert reopened["mutation_lease_issued"] is False
    assert reopened["order_mutations_authorized"] is False


def test_terminated_writer_does_not_publish_uncommitted_generation(tmp_path):
    db = fence_path(tmp_path)
    fence = DisposableRecoveryGenerationFence(db)
    assert fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="before-crash",
    ) == 1
    original = fence.snapshot()
    script = textwrap.dedent("""
        import os
        import sqlite3
        import sys
        connection = sqlite3.connect(sys.argv[1], timeout=5)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE generation_fence SET generation=999,startup_id='crashed' WHERE id=1"
        )
        os._exit(73)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(db)],
        capture_output=True, text=True, timeout=20,
        env=child_environment(),
    )
    assert result.returncode == 73, result.stderr
    assert DisposableRecoveryGenerationFence(db).snapshot() == original
    assert fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="after-crash",
    ) == 2
    final = DisposableRecoveryGenerationFence(db).snapshot()
    assert final["generation"] == 2
    assert final["startup_id"] == "after-crash"
    assert final["operational_start_authorized"] is False


def test_cross_process_boundary_does_not_authorize_operational_composition(tmp_path):
    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    import pytest

    db = fence_path(tmp_path)
    fence = DisposableRecoveryGenerationFence(db)
    fence.invalidate(
        account_id="paper-account", campaign_id="campaign-a",
        startup_id="synthetic-process",
    )
    target = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED",
    ):
        create_paper_trading_command_composition(
            operational_recovery=True, persistence_path=str(target),
        )
    assert not target.exists()
