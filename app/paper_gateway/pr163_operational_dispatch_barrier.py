"""PR163 operational pre-mutation barrier, deliberately NOT an issuer.

A passing test or broker GET cannot create operational authority. This
concrete denial-only object can be installed into the real PAPER gateway,
including the STOP/cancel/quote/recovery mutation boundaries, while an
independently issued and revocable production lease is unimplemented.
"""
from __future__ import annotations


class UnissuedOperationalMutationBarrier:
    __slots__ = ()

    def __call__(self) -> None:
        raise RuntimeError("PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED")
