"""PR161 explicit reject-only runtime dependencies for offline desktop tests.

Constructed independently of Webull and PAPER gateways. These dependencies
fail closed if the GUI (or a test) attempts START, place or cancel. No
broker connection, order mutation, event stream or DB access is possible
through these objects. Caller must inject all three; configuring them does
not automatically override the full desktop's embedded PAPER gateway.
"""
from __future__ import annotations


class IsolatedDesktopDispatchDenied(RuntimeError):
    """An offline desktop attempted to reach an executable boundary."""


class RejectOnlyDriverFactory:
    def __init__(self) -> None:
        self.attempts = 0

    def __call__(self) -> object:
        self.attempts += 1
        raise IsolatedDesktopDispatchDenied(
            "PR161_OFFLINE_BROKER_RUNTIME_DENIED"
        )


class RejectOnlyOrderPlacementRuntime:
    def __init__(self) -> None:
        self.attempts = 0

    def place_order(self, request: object) -> object:
        self.attempts += 1
        raise IsolatedDesktopDispatchDenied(
            "PR161_OFFLINE_ORDER_PLACEMENT_DENIED"
        )


class RejectOnlyOrderCancellationRuntime:
    def __init__(self) -> None:
        self.attempts = 0

    def cancel_order(self, request: object) -> object:
        self.attempts += 1
        raise IsolatedDesktopDispatchDenied(
            "PR161_OFFLINE_ORDER_CANCELLATION_DENIED"
        )


def reject_only_dependencies() -> tuple[
    RejectOnlyDriverFactory,
    RejectOnlyOrderPlacementRuntime,
    RejectOnlyOrderCancellationRuntime,
]:
    return (
        RejectOnlyDriverFactory(),
        RejectOnlyOrderPlacementRuntime(),
        RejectOnlyOrderCancellationRuntime(),
    )


__all__ = [
    "IsolatedDesktopDispatchDenied",
    "RejectOnlyDriverFactory",
    "RejectOnlyOrderPlacementRuntime",
    "RejectOnlyOrderCancellationRuntime",
    "reject_only_dependencies",
]
