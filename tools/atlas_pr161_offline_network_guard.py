"""PR161 offline network-denial guard for future isolated desktop smoke tests.

Only a subprocess running an isolated, credential-free test may enable this.
It is NOT an alternative to redirecting every writable store. The guard
rejects Python socket connections and name resolution, including socket
clients created before the guard is entered; it restores originals on exit.
A later full desktop test must separately prove native SDK transport
isolation, every persistent path and order dispatch denial before launch.
"""
from __future__ import annotations

from contextlib import contextmanager
import socket
from typing import Iterator


class OfflineNetworkDenied(OSError):
    pass


@contextmanager
def deny_python_network() -> Iterator[None]:
    """Fail closed on Python-level network calls; no external requests made."""
    names = ("connect", "connect_ex", "bind", "listen", "sendto")
    socket_names = {}
    module_names = ("create_connection", "getaddrinfo", "gethostbyname",
                    "gethostbyname_ex", "gethostbyaddr", "getnameinfo")
    module_originals = {}
    original_socket = socket.socket

    def deny(*args, **kwargs):
        raise OfflineNetworkDenied("PR161_OFFLINE_NETWORK_DENIED")

    try:
        for name in names:
            original = getattr(original_socket, name, None)
            if original is not None:
                socket_names[name] = original
                setattr(original_socket, name, deny)
        for name in module_names:
            original = getattr(socket, name, None)
            if original is not None:
                module_originals[name] = original
                setattr(socket, name, deny)
        yield
    finally:
        for name, original in socket_names.items():
            setattr(original_socket, name, original)
        for name, original in module_originals.items():
            setattr(socket, name, original)


__all__ = ["deny_python_network", "OfflineNetworkDenied"]
