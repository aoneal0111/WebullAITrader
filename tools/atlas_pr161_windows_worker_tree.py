"""Windows-native process-tree RSS and termination for isolated PR161 workers.

The Windows virtual-environment python.exe can be a redirector and spawn the
actual interpreter. Tracking only Popen.pid can miss almost all memory.
Never use this helper with general Atlas/GUI PIDs; it is restricted to the
isolated worker process launched by the calling benchmark.
"""
from __future__ import annotations

import ctypes
import os
import subprocess

from tools.atlas_pr161_isolated_snapshot_stream_stress import process_rss_bytes


def running_on_windows() -> bool:
    return os.name == "nt"


def windows_process_parent_map() -> dict[int, int]:
    """Read native Windows process table without psutil, subprocess or WMI."""
    if not running_on_windows():
        raise RuntimeError("WINDOWS_PROCESS_TABLE_REQUIRED")
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel.Process32FirstW.argtypes = (ctypes.c_void_p, ctypes.POINTER(ProcessEntry))
    kernel.Process32FirstW.restype = wintypes.BOOL
    kernel.Process32NextW.argtypes = (ctypes.c_void_p, ctypes.POINTER(ProcessEntry))
    kernel.Process32NextW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateToolhelp32Snapshot(0x2, 0)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise OSError("WINDOWS_PROCESS_SNAPSHOT_FAILED")
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel.Process32FirstW(handle, ctypes.byref(entry)):
            raise OSError("WINDOWS_PROCESS_ITERATION_FAILED")
        found = {}
        while True:
            found[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not kernel.Process32NextW(handle, ctypes.byref(entry)):
                break
        return found
    finally:
        kernel.CloseHandle(handle)


def descendant_ids(root: int, parents: dict[int, int]) -> set[int]:
    """Only descend from one explicitly launched isolated worker PID."""
    if root <= 0:
        raise ValueError("INVALID_WORKER_PID")
    found = {root}
    changed = True
    while changed:
        changed = False
        for pid, parent in parents.items():
            if pid not in found and parent in found and pid > 0:
                found.add(pid)
                changed = True
    return found


class WorkerProcessTree:
    def __init__(self, root_pid: int):
        if root_pid <= 0:
            raise ValueError("INVALID_WORKER_PID")
        self.root_pid = root_pid
        self.seen = {root_pid}
        self.peak = 0
        self.peak_process_count = 0

    def snapshot(self) -> tuple[int, int]:
        """Return total RSS for live isolated descendants; fail if unreadable."""
        if not running_on_windows():
            rss = process_rss_bytes(self.root_pid)
            if rss is None:
                raise RuntimeError("WORKER_RSS_UNAVAILABLE")
            self.peak = max(self.peak, rss)
            return rss, 1
        parents = windows_process_parent_map()
        # Remember PIDs while they are still parented to the launcher.
        # The worker can be reparented if its launcher exits.
        tracked = set(self.seen)
        for root in tuple(tracked):
            tracked.update(descendant_ids(root, parents))
        self.seen.update(tracked)
        alive = tracked.intersection(parents)
        total = 0
        for pid in alive:
            rss = process_rss_bytes(pid)
            if rss is None:
                raise RuntimeError("WORKER_RSS_UNAVAILABLE")
            total += rss
        if not alive:
            raise RuntimeError("WORKER_PROCESS_MISSING")
        self.peak = max(self.peak, total)
        self.peak_process_count = max(self.peak_process_count, len(alive))
        return total, len(alive)

    def terminate(self, child) -> None:
        """Terminate only launched child and its discovered descendants."""
        if running_on_windows():
            # /T includes descendants; /F is needed if worker is hung.
            # Target all recorded PIDs because the redirector can exit early.
            for pid in sorted(self.seen, reverse=True):
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, check=False,
                )
        if child.poll() is None:
            child.kill()
