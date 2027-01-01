"""Pure point-in-time PAPER geometry comparison; never an order authority."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D


@dataclass(frozen=True, slots=True)
class GeometryComparison:
    first_target_r: D | None
    final_target_r: D | None
    displacement_percent: D | None
    reasons: tuple[str, ...]

    @property
    def eligible(self):
        return not self.reasons and self.first_target_r is not None and self.final_target_r is not None

    def ranking_key(self, *, strict_ready: bool, setup_score: D):
        if not self.eligible:
            raise ValueError("ineligible comparison cannot be ranked")
        return (strict_ready, self.first_target_r, self.final_target_r,
                setup_score, -self.displacement_percent)


def compare_geometry(*, bid: D | None, ask: D | None, trigger: D, stop: D,
                     targets: tuple[D, ...], maximum_displacement_percent: D,
                     minimum_first_r: D, minimum_final_r: D) -> GeometryComparison:
    """Compare frozen targets at the observed ask, charging the quoted spread.

    This is an economic *proxy* only, not a win probability or executable
    approval. The canonical runtime still enforces quote age, structural
    anti-chase, risk, account, halt, ownership, and order authority.
    """
    inputs = (bid, ask, trigger, stop, maximum_displacement_percent,
              minimum_first_r, minimum_final_r, *targets)
    if (bid is None or ask is None or any(not isinstance(x, D) or not x.is_finite() for x in inputs)
            or not 0 < bid <= ask or not 0 < stop < trigger or len(targets) < 2
            or maximum_displacement_percent < 0 or minimum_first_r < 0 or minimum_final_r < 0
            or any(t <= trigger for t in targets) or tuple(sorted(targets)) != targets):
        return GeometryComparison(None, None, None, ("GEOMETRY_OR_QUOTE_UNAVAILABLE",))
    reasons = []
    if bid < trigger:
        reasons.append("EXECUTABLE_TRIGGER_NOT_CONFIRMED")
    if bid <= stop:
        reasons.append("BID_AT_OR_BELOW_STOP")
    entry = max(trigger, ask)
    displacement = (entry-trigger)/trigger*D(100)
    if displacement > maximum_displacement_percent or entry-trigger > D("0.50"):
        reasons.append("ENTRY_PRICE_DISPLACED")
    spread = ask-bid
    risk = entry-stop+spread
    first_r = (targets[0]-entry-spread)/risk
    final_r = (targets[-1]-entry-spread)/risk
    if first_r < minimum_first_r or final_r < minimum_final_r:
        reasons.append("INSUFFICIENT_REMAINING_REWARD")
    return GeometryComparison(first_r, final_r, displacement, tuple(reasons))
