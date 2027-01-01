"""Offline research batch reads only frozen report files, never trading data."""
from hashlib import sha256
import json

import pytest

from app.asset_modules import grok_research_batch as batch


def report(**overrides):
    base = {
        "schema": "ATLAS_POST_TRADE_RESEARCH_V1",
        "session_date": "2026-12-17",
        "evidence_manifest_sha256": "b" * 64,
        "journal_verified": True,
        "missed_opportunity_inventory_complete": True,
        "evidence_complete": True,
        "research_only": True,
        "promotion_authorized": False,
        "grok_trading_authority": False,
        "trading_commands_generated": 0,
        "actual": {"realized_pnl": "25.00"},
        "trades": [],
        "missed_setups": [],
    }
    base.update(overrides)
    raw = json.dumps(base, sort_keys=True, separators=(",", ":"), allow_nan=False)
    base["report_sha256"] = sha256(raw.encode()).hexdigest()
    return base


def write_report(tmp_path, value=None):
    source = tmp_path / "frozen-report.json"
    source.write_text(json.dumps(report() if value is None else value))
    return source


def test_disabled_batch_preserves_frozen_report_and_creates_research_only_output(tmp_path, monkeypatch):
    source = write_report(tmp_path)
    original = source.read_bytes()
    monkeypatch.setattr(batch, "run_isolated_grok_research",
                        lambda *a, **kw: pytest.fail("worker must remain OFF"))
    # OFF should still call the optional boundary, which is allowed to
    # return DISABLED, but never start the network subprocess.
    from app.asset_modules.grok_optional_research import GrokResearchOutcome
    monkeypatch.setattr(batch, "run_isolated_grok_research",
                        lambda report, *, enabled: GrokResearchOutcome(
                            "DISABLED", False, False, 0, 0) if not enabled
                            else pytest.fail("enabled unexpectedly"))
    output = tmp_path / "research-result.json"
    value = batch.run_batch(source, output, grok_enabled=False)
    assert source.read_bytes() == original
    assert value["grok_status"] == "DISABLED"
    assert value["orders_authorized"] == 0
    assert not value["promotion_authorized"]
    assert json.loads(output.read_text()) == value


def test_unavailable_provider_still_writes_result(tmp_path, monkeypatch):
    from app.asset_modules.grok_optional_research import GrokResearchOutcome
    source = write_report(tmp_path)
    monkeypatch.setattr(batch, "run_isolated_grok_research",
                        lambda *_args, **_kw: GrokResearchOutcome(
                            "UNAVAILABLE", False, False, 0, 0,
                            reason="MODEL_NOT_VERIFIED"))
    output = tmp_path / "unavailable.json"
    value = batch.run_batch(source, output, grok_enabled=True)
    assert value["grok_status"] == "UNAVAILABLE"
    assert value["grok_reason"] == "MODEL_NOT_VERIFIED"
    assert output.is_file()
    assert value["native_report_unchanged"]


def test_bad_digest_and_incomplete_inventory_are_refused(tmp_path):
    source = write_report(tmp_path)
    altered = json.loads(source.read_text())
    altered["actual"]["realized_pnl"] = "99999.00"
    source.write_text(json.dumps(altered))
    with pytest.raises(ValueError, match="DIGEST_MISMATCH"):
        batch.run_batch(source, tmp_path / "out.json", grok_enabled=False)
    assert not (tmp_path / "out.json").exists()
    source.write_text(json.dumps(report(missed_opportunity_inventory_complete=False,
                                        evidence_complete=False)))
    with pytest.raises(ValueError, match="VERIFIED_RESEARCH_EVIDENCE_REQUIRED"):
        batch.run_batch(source, tmp_path / "out.json", grok_enabled=False)


def test_refuse_overwrite_or_source_alias(tmp_path):
    source = write_report(tmp_path)
    with pytest.raises(ValueError, match="NEW_RESEARCH_OUTPUT_REQUIRED"):
        batch.run_batch(source, source, grok_enabled=False)
    output = tmp_path / "existing.json"
    output.write_text("keep")
    with pytest.raises(ValueError, match="NEW_RESEARCH_OUTPUT_REQUIRED"):
        batch.run_batch(source, output, grok_enabled=False)
    assert output.read_text() == "keep"


def test_no_unsafe_symlink_or_oversized_report(tmp_path):
    source = write_report(tmp_path)
    link = tmp_path / "linked-report.json"
    try:
        link.symlink_to(source)
    except (NotImplementedError, OSError):
        pytest.skip("symlink creation not supported")
    with pytest.raises(ValueError, match="REGULAR_FROZEN_REPORT_REQUIRED"):
        batch.run_batch(link, tmp_path / "out.json", grok_enabled=False)
    source.write_bytes(b"x" * (batch.MAX_REPORT_BYTES + 1))
    with pytest.raises(ValueError, match="SIZE_BOUND"):
        batch.run_batch(source, tmp_path / "out.json", grok_enabled=False)


def test_cli_reports_fails_without_exposing_sensitive_path(tmp_path, capsys):
    from app.asset_modules.grok_research_batch import main
    status = main(["--report", str(tmp_path / "missing-key-secret.json"),
                   "--output", str(tmp_path / "out.json")])
    captured = capsys.readouterr()
    assert status == 2
    assert captured.err.strip() == "OFFLINE_RESEARCH_BATCH_REFUSED"
    assert "missing-key-secret" not in captured.err
