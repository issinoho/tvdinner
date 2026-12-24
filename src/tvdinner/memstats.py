"""Memory figures for the periodic "Memory:" log line (see
player.Player.cache_stats and cli.py's _memory_log_loop).

Exists to tell three kinds of growth apart after the fact: mpv's stream
cache (cache total), memory that was freed but that the C allocator hasn't
handed back to the OS (heap free), and a genuine leak (heap used, or RSS
the heap doesn't account for, with the cache flat). Added after a six-hour
live session grew to 2.9GB and was OOM-killed with nothing in the log to
say which it was.

Everything here is best-effort: a figure the platform can't supply is left
out rather than raising.

The log answered that question: heap free, not a leak. Each demuxer mpv
starts (every channel switch, reconnect and HLS segment run) allocates on
its own thread, glibc gives busy threads their own arenas (up to 8 per
core), and memory freed into one arena is neither reused by the others nor
handed back to the OS. A day of live TV with reconnects pushed heap free
past 1.3GB and the process to 2.8GB. limit_malloc_arenas and
release_free_heap are the fix."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path

_MB = 1024 * 1024


class _Mallinfo2(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena", "ordblks", "smblks", "hblks", "hblkhd",
            "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost",
        )
    ]


def _windows_memory_status():
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64)
            for name in (
                "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual",
            )
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(status)
    return status if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else None


def total_ram_bytes() -> int | None:
    """Physical RAM, or None if the platform won't say."""
    try:
        if sys.platform == "win32":
            status = _windows_memory_status()
            return (status.ullTotalPhys or None) if status else None
        total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        return total if total > 0 else None
    except (AttributeError, OSError, ValueError):
        return None


def parse_meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo as {field: bytes}, skipping lines that don't parse."""
    info: dict[str, int] = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        fields = value.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1] == "kB":
            info[name] = int(fields[0]) * 1024
    return info


def usable_ram(meminfo: dict[str, int]) -> int | None:
    """MemAvailable less the kernel's "reclaimable" memory, in bytes.

    MemAvailable counts nearly all of that as free for the taking, but it
    isn't when something still holds the objects: a leak during playback
    grew slab to 4.7GB, MemAvailable went on reporting 3.4GB, and tvdinner
    was OOM-killed with its cache limit never lowered."""
    available = meminfo.get("MemAvailable")
    if available is None:
        return None
    reclaimable = meminfo.get("KReclaimable", meminfo.get("SReclaimable", 0))
    return max(available - reclaimable, 0)


def _read_meminfo() -> dict[str, int]:
    try:
        return parse_meminfo(Path("/proc/meminfo").read_text())
    except (OSError, UnicodeDecodeError):
        return {}


def available_ram_bytes() -> int | None:
    """RAM that can be used right now without swapping, or None if the
    platform won't say."""
    try:
        if sys.platform == "win32":
            status = _windows_memory_status()
            return status.ullAvailPhys if status else None
        return usable_ram(_read_meminfo())
    except (AttributeError, OSError, ValueError):
        return None


def system_stats() -> dict[str, int]:
    """Machine-wide figures: usable RAM and the kernel's slab memory, which
    no per-process figure includes. Empty off Linux."""
    info = _read_meminfo()
    stats = {"usable": usable_ram(info), "slab": info.get("Slab")}
    return {name: value for name, value in stats.items() if value is not None}


class SlabGrowthTracker:
    """Notices kernel slab memory climbing over a session. update() returns
    the growth since the session's low point each time slab has risen by
    another `step` bytes, else None."""

    def __init__(self, step: int = 512 * _MB) -> None:
        self._step = step
        self._low: int | None = None
        self._reported = 0

    def update(self, slab: int | None) -> int | None:
        if slab is None:
            return None
        if self._low is None or slab < self._low:
            self._low = self._reported = slab
        # Memory given back can be warned about again if it regrows.
        self._reported = min(self._reported, slab)
        if slab - self._reported < self._step:
            return None
        self._reported = slab
        return slab - self._low


def parse_proc_status(text: str) -> dict[str, int]:
    """The memory and thread fields of /proc/<pid>/status (sizes in bytes)."""
    wanted = {"VmRSS": "rss", "RssAnon": "anon", "VmSwap": "swap", "Threads": "threads"}
    stats: dict[str, int] = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        fields = value.split()
        if name in wanted and fields and fields[0].isdigit():
            stats[wanted[name]] = int(fields[0]) * (1024 if fields[1:] == ["kB"] else 1)
    return stats


def process_stats() -> dict[str, int]:
    """rss/anon/swap/threads for this process; empty off Linux."""
    try:
        return parse_proc_status(Path("/proc/self/status").read_text())
    except (OSError, UnicodeDecodeError):
        return {}


def heap_stats() -> dict[str, int]:
    """The C heap across all arenas; empty without glibc 2.33+. `used`
    includes mmapped blocks; `free` is freed memory the allocator kept."""
    if not sys.platform.startswith("linux"):
        return {}
    try:
        mallinfo2 = ctypes.CDLL(None).mallinfo2
    except (AttributeError, OSError):
        return {}
    mallinfo2.restype = _Mallinfo2
    info = mallinfo2()
    return {"used": info.uordblks + info.hblkhd, "free": info.fordblks}


# mallopt's parameter number for the arena limit (glibc malloc.h).
_M_ARENA_MAX = -8
# Two arenas, not one: the main thread keeps its own, so the UI never waits
# on a lock held by mpv's demuxer threads, which share the other.
_MALLOC_ARENAS = 2


def _glibc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
        libc.mallopt, libc.malloc_trim  # noqa: B018 -- probe for glibc
    except (AttributeError, OSError):
        return None
    return libc


def limit_malloc_arenas(count: int = _MALLOC_ARENAS) -> bool:
    """Cap glibc's malloc arenas so memory one thread frees is reused by
    the next instead of stranded (see the module docstring). Call before
    mpv starts its threads: arenas that already exist are kept. False
    where there is no glibc or it refused."""
    libc = _glibc()
    return bool(libc and libc.mallopt(_M_ARENA_MAX, count) == 1)


def release_free_heap() -> bool:
    """Hand freed heap pages in every arena back to the OS (malloc_trim).
    Cheap enough to run once a minute. False without glibc."""
    libc = _glibc()
    if libc is None:
        return False
    libc.malloc_trim(0)
    return True


def format_memory_line(
    process: dict[str, int], heap: dict[str, int], cache: dict[str, int], system: dict[str, int] | None = None
) -> str:
    parts = []
    for prefix, stats in (("", process), ("heap ", heap), ("cache ", cache), ("system ", system or {})):
        for name, value in stats.items():
            text = str(value) if name in ("threads", "ranges") else f"{value / _MB:.0f}MB"
            parts.append(f"{prefix}{name}={text}")
    parts.append(f"py blocks={sys.getallocatedblocks()}")
    return ", ".join(parts)
