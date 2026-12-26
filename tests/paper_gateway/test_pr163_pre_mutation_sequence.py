"""Offline PR163 startup-sequence proof cannot authorize PAPER mutations."""
from dataclasses import replace

import pytest

from app.paper_gateway.pr163_pre_mutation_sequence import (
    STEPS, assess_pre_mutation_startup,
)


def observations():
    return {
        **{step: True for step in STEPS},
        "source_kind": "DISPOSABLE",
        "operational_start_authorized": False,
        "order_mutations_authorized": False,
    }


def assert_no_authority(report):
    for name in (
        "operational_start_authorized", "order_mutations_authorized",
        "paper_entries_authorized", "live_trading_enabled",
        "mutation_lease_issued", "merge_authorized",
    ):
        assert report[name] is False


def test_complete_synthetic_sequence_is_still_non_authorizing():
    report = assess_pre_mutation_startup(
        observations=observations(), claimed_sequence=STEPS,
    )
    assert report["sequence_policy_satisfied"] is True
    assert report["issues"] == ()
    assert_no_authority(report)


@pytest.mark.parametrize("step", STEPS)
def test_every_missing_or_uncertain_step_fail_closed(step):
    values = observations()
    values[step] = None
    report = assess_pre_mutation_startup(
        observations=values, claimed_sequence=STEPS,
    )
    assert report["sequence_policy_satisfied"] is False
    assert step + "_UNVERIFIED" in report["issues"]
    assert_no_authority(report)


@pytest.mark.parametrize("sequence", [
    (), STEPS[:-1], tuple(reversed(STEPS)), STEPS + STEPS[-1:],
    STEPS[:2] + STEPS[3:],
])
def test_missing_duplicate_and_reordered_steps_rejected(sequence):
    report = assess_pre_mutation_startup(
        observations=observations(), claimed_sequence=sequence,
    )
    assert "STARTUP_SEQUENCE_OUT_OF_ORDER_OR_INCOMPLETE" in report["issues"]
    assert_no_authority(report)


@pytest.mark.parametrize("mutation,operational,source", [
    (True, False, "DISPOSABLE"),
    (False, True, "DISPOSABLE"),
    (False, False, "ORIGINAL"),
    (None, False, "DISPOSABLE"),
])
def test_unknown_authority_or_original_database_never_eligible(
    mutation, operational, source,
):
    values = observations()
    values.update({
        "order_mutations_authorized": mutation,
        "operational_start_authorized": operational,
        "source_kind": source,
    })
    report = assess_pre_mutation_startup(
        observations=values, claimed_sequence=STEPS,
    )
    assert report["sequence_policy_satisfied"] is False
    assert_no_authority(report)


def test_historical_stop_or_uncertain_ack_blocks_sequence():
    for name in (
        "VERIFY_HISTORICAL_STOP_PROVENANCE",
        "VERIFY_PRIOR_MUTATION_ACKNOWLEDGEMENTS",
    ):
        values = observations()
        values[name] = False
        report = assess_pre_mutation_startup(
            observations=values, claimed_sequence=STEPS,
        )
        assert report["sequence_policy_satisfied"] is False
        assert name + "_UNVERIFIED" in report["issues"]


def test_dry_run_never_opens_operational_command_graph(tmp_path):
    from app.paper_trading.command_composition import (
        create_paper_trading_command_composition,
    )
    report = assess_pre_mutation_startup(
        observations=observations(), claimed_sequence=STEPS,
    )
    assert report["sequence_policy_satisfied"] is True
    destination = tmp_path / "paper-execution.sqlite3"
    with pytest.raises(
        RuntimeError, match="PR163_OPERATIONAL_PAPER_MUTATION_LEASE_NOT_AUTHORIZED",
    ):
        create_paper_trading_command_composition(
            persistence_path=str(destination), operational_recovery=True,
        )
    assert not destination.exists()
