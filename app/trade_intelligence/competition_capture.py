"""Observation-only snapshot of the already-computed candidate plan.

No recomputation, authorization or candidate ranking occurs here.
"""


def freeze_adapted_plan(plan):
    try:
        return dict(
            schema="ADAPTED_ENTRY_PLAN_OBSERVATION_V1",
            authority="OBSERVATION_ONLY",
            signal_timestamp=plan.timestamp,
            entry_trigger=plan.entry_trigger,
            comparison_trigger=plan.structural_entry_trigger or plan.entry_trigger,
            structural_stop=plan.structural_stop_price,
            adapted_stop=plan.stop_price,
            targets=tuple(plan.target_levels),
            risk_per_share=plan.risk_per_share,
        )
    except Exception:
        # Research capture must not become an additional execution gate.
        return None
