"""No Grok order authority on the native Atlas desktop research architecture."""
from types import SimpleNamespace as NS

import pytest

from app.composition.grok_research_boundary import (
    GrokDesktopRole, require_native_trading_with_research_only_grok,
)


def config(*, grok_entries=False):
    return NS(grok_paper_entries_enabled=grok_entries)


def experiment(profile):
    return NS(spec={"profile": profile})


def test_native_default_routes_all_execution_to_atlas():
    role = require_native_trading_with_research_only_grok(config())
    assert isinstance(role, GrokDesktopRole)
    assert role.role == "POST_TRADE_RESEARCH_ONLY"
    assert role.native_warrior_execution and role.native_scalper_execution
    assert not role.grok_entry_approvals_enabled
    assert not role.grok_director_enabled
    assert not role.grok_order_mutations_enabled
    assert not role.grok_provider_calls_on_trading_path
    assert not role.automatic_strategy_promotion_enabled


@pytest.mark.parametrize("profile", ["GROK_WARRIOR_V5", "GROK_WARRIOR_ACCOUNT_V6"])
def test_legacy_grok_director_profiles_cannot_migrate_silently(profile):
    with pytest.raises(ValueError, match="GROK_CONTROL_PROFILE_RETIRED"):
        require_native_trading_with_research_only_grok(config(), experiment(profile))


def test_old_grok_paper_entry_authorization_is_rejected():
    with pytest.raises(ValueError, match="GROK_EXECUTION_REMOVED"):
        require_native_trading_with_research_only_grok(config(grok_entries=True))


def test_native_experiment_keeps_independent_strategy_control():
    role = require_native_trading_with_research_only_grok(config(), experiment("CENT_EXECUTABLE_V3"))
    assert role.native_warrior_execution and role.native_scalper_execution


def test_unverified_experiment_profile_fails_closed():
    with pytest.raises(ValueError, match="EXPERIMENT_PROFILE_UNVERIFIED"):
        require_native_trading_with_research_only_grok(config(), NS(spec=None))


def test_desktop_source_has_no_grok_execution_binding():
    # Source-level regression: desktop cannot accidentally reattach Grok's
    # model-based entry reviewer or director to the PAPER bridge.
    from pathlib import Path
    import app.composition.desktop as desktop
    text = Path(desktop.__file__).read_text(encoding="utf-8")
    assert "bind_warrior_control(" not in text
    assert "bind_grok_paper_entries(" not in text
    assert "create_grok_paper_suite(" not in text
    assert "require_native_trading_with_research_only_grok(operational_configuration)" in text
    assert "GROK_EXECUTION_TRIAL_RETIRED" in text
    assert "load_equity_experiment_manifest(" in text
