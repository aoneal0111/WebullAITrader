"""Grok availability must never gate native Atlas or promote model output."""
from types import MappingProxyType

import pytest

from app.asset_modules.grok_optional_research import optional_grok_research


REPORT = MappingProxyType({
    "research_only": True, "promotion_authorized": False,
    "schema": "ATLAS_POST_TRADE_RESEARCH_V1",
})


def test_disabled_provider_is_never_called():
    def forbidden(_):
        raise AssertionError("Grok must not be invoked")
    result = optional_grok_research(
        REPORT, enabled=False, provider_verified=True, analyze=forbidden)
    assert result.status == "DISABLED"
    assert not result.trading_affected
    assert result.orders_authorized == 0


def test_missing_verification_is_skipped_and_preserves_native_operation():
    def forbidden(_):
        raise AssertionError("unverified Grok must not run")
    for enabled, verified, model in [(True, False, forbidden),
                                     (True, True, None)]:
        result = optional_grok_research(
            REPORT, enabled=enabled, provider_verified=verified, analyze=model)
        assert result.status == "UNAVAILABLE"
        assert not result.model_verified
        assert result.reason == "MODEL_NOT_VERIFIED"
        assert not result.trading_affected
        assert result.orders_authorized == result.strategy_changes_authorized == 0


@pytest.mark.parametrize("problem", [
    RuntimeError("secret token in provider failure"),
    TimeoutError("Grok timed out"),
    ConnectionError("Grok unavailable"),
])
def test_provider_errors_are_contained_without_secrets(problem):
    def fail(_):
        raise problem
    result = optional_grok_research(
        REPORT, enabled=True, provider_verified=True, analyze=fail)
    assert result.status == "UNAVAILABLE"
    assert result.reason == "RESEARCH_ANALYSIS_FAILED"
    assert "secret" not in str(result)
    assert not result.trading_affected
    assert result.orders_authorized == result.strategy_changes_authorized == 0


def test_model_cannot_create_orders_or_update_parameters_through_report():
    result = optional_grok_research(
        REPORT, enabled=True, provider_verified=True, analyze=lambda _: {
            "narrative": "Entry was two minutes late",
            "hypotheses": ["Replay an earlier VWAP trigger"],
            "order": {"side": "BUY", "quantity": 1000},
            "risk_config": {"risk_limit": 999999},
            "promotion_authorized": True,
        })
    assert result.status == "ANALYZED"
    assert set(result.research) == {"narrative", "hypotheses"}
    assert not result.trading_affected
    assert result.orders_authorized == result.strategy_changes_authorized == 0


@pytest.mark.parametrize("response", [
    None, "", {}, {"narrative": "ok", "hypotheses": [4]},
    {"narrative": "ok", "hypotheses": ["x"] * 13},
    {"narrative": "x" * 4001, "hypotheses": []},
])
def test_invalid_model_output_degrades_research_only(response):
    result = optional_grok_research(
        REPORT, enabled=True, provider_verified=True,
        analyze=lambda _: response)
    assert result.status == "UNAVAILABLE"
    assert result.reason == "RESEARCH_ANALYSIS_FAILED"


def test_unverified_or_executable_report_is_not_accepted():
    with pytest.raises(ValueError, match="research-only"):
        optional_grok_research({}, enabled=True, provider_verified=True)
    with pytest.raises(ValueError, match="promotion"):
        optional_grok_research(
            {"research_only": True, "promotion_authorized": True},
            enabled=True, provider_verified=True)


def test_daily_recording_and_desktop_do_not_verify_grok_before_native_trading():
    # Independent source-boundary regression: no model credential or provider
    # request is constructed by desktop startup or the capture constructor.
    from pathlib import Path
    from app.composition import desktop
    from app.asset_modules import daily_research

    desktop_text = Path(desktop.__file__).read_text(encoding="utf-8")
    research_text = Path(daily_research.__file__).read_text(encoding="utf-8")
    assert "create_grok_paper_suite(" not in desktop_text
    assert "bind_grok_paper_entries(" not in desktop_text
    assert "bind_warrior_control(" not in desktop_text
    assert "configured_execution(configuration" not in research_text
    assert "self.grok_execution=None" in research_text
