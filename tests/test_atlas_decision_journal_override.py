"""Verify diagnostic journal override without opening or mutating the journal."""
from __future__ import annotations

from app.trade_intelligence.decision_intelligence.service import configured_historical_decision_intelligence
from app.trade_intelligence.decision_intelligence.service import _DEFAULT_ARTIFACT


def test_journal_override_is_opt_in_and_does_not_change_historical_artifact(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("ATLAS_DECISION_INTELLIGENCE_JOURNAL_PATH", raising=False)
    default = configured_historical_decision_intelligence()
    assert str(default.journal_path).replace("\\", "/").endswith(
        "data/decision_intelligence/runtime_observations.sqlite3"
    )
    assert default.artifact_path == _DEFAULT_ARTIFACT

    isolated = tmp_path / "taxonomy-journal.sqlite3"
    monkeypatch.setenv("ATLAS_DECISION_INTELLIGENCE_JOURNAL_PATH", str(isolated))
    redirected = configured_historical_decision_intelligence()
    assert redirected.journal_path == isolated
    assert redirected.artifact_path == _DEFAULT_ARTIFACT
    assert not isolated.exists()
