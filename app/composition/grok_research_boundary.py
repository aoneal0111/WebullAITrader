"""Source-level Grok responsibility boundary for the Atlas PAPER desktop.

Native Atlas owns all entry, exit, sizing and order decisions. The only
supported Grok role is analysis from separately verified session evidence.
This module has no broker, model, network or filesystem imports.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.asset_modules.paper_profiles import GROK_CONTROL_PROFILES


@dataclass(frozen=True, slots=True)
class GrokDesktopRole:
    role: str = "POST_TRADE_RESEARCH_ONLY"
    native_warrior_execution: bool = True
    native_scalper_execution: bool = True
    grok_entry_approvals_enabled: bool = False
    grok_director_enabled: bool = False
    grok_order_mutations_enabled: bool = False
    grok_provider_calls_on_trading_path: bool = False
    automatic_strategy_promotion_enabled: bool = False


def require_native_trading_with_research_only_grok(configuration, equity_experiment=None) -> GrokDesktopRole:
    """Fail closed on legacy Grok trading flags/profiles.

    Never reinterpret a Grok-controlled experiment profile as native trading;
    it can change risk settings, fingerprints, execution gates and review
    ownership. Migration requires an explicitly native profile with its
    separate PAPER validation, not a silent fallback.
    """
    if getattr(configuration, "grok_paper_entries_enabled", False):
        raise ValueError(
            "GROK_EXECUTION_REMOVED: disable Grok PAPER entries; Atlas native "
            "strategies own execution and Grok is post-trade research only"
        )
    profile = None
    if equity_experiment is not None:
        spec = getattr(equity_experiment, "spec", None)
        if not isinstance(spec, dict):
            raise ValueError("EXPERIMENT_PROFILE_UNVERIFIED")
        profile = spec.get("profile")
    if profile in GROK_CONTROL_PROFILES:
        raise ValueError(
            "GROK_CONTROL_PROFILE_RETIRED: select a native Atlas PAPER "
            "experiment; never migrate its account-risk policy implicitly"
        )
    return GrokDesktopRole()
