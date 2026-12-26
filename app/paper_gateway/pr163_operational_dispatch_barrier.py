"""PR163 operational pre-mutation barrier, deliberately NOT an issuer.

A passing test or broker GET cannot create operational authority. This
concrete denial-only object can be installed into the real PAPER gateway,
including the STOP/cancel/quote/recovery mutation boundaries, while an
independently issued and revocable production lease is unimplemented.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator


class UnissuedOperationalMutationBarrier:
    __slots__ = ()

    @contextmanager
    def hold(self) -> Iterator[None]:
        """Never yield mutation authority; preserve a scoped dispatch contract.

        An eventual production implementation must atomically serialize the
        lease generation check, outbound dispatch and revocation in the SAME
        authority domain. A one-time preflight boolean is not sufficient.
        """
        raise RuntimeError("PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED")
        yield  # pragma: no cover

    def __call__(self) -> None:
        raise RuntimeError("PR163_OPERATIONAL_DISPATCH_LEASE_NOT_ISSUED")
