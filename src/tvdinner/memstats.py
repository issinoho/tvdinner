"""Memory figures for the periodic "Memory:" log line (see
player.Player.cache_stats and cli.py's _memory_log_loop).

Exists to tell three kinds of growth apart after the fact: mpv's stream
cache (cache total), memory that was freed but that the C allocator hasn't
handed back to the OS (heap free), and a genuine leak (heap used, or RSS
the heap doesn't account for, with the cache flat). Added after a six-hour
live session grew to 2.9GB and was OOM-killed with nothing in the log to
say which it was.

Everything here is best-effort: a figure the platform can't supply is left
out rather than raising."""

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


def total_ram_bytes() -> int | None:
    """Physical RAM, or None if the platform won't say."""
    try:
        if sys.platform == "win32":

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
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return status.ullTotalPhys or None
        total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        return total if total > 0 else None
    except (AttributeError, OSError, ValueError):
        return None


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


def format_memory_line(process: dict[str, int], heap: dict[str, int], cache: dict[str, int]) -> str:
    parts = []
    for prefix, stats in (("", process), ("heap ", heap), ("cache ", cache)):
        for name, value in stats.items():
            text = str(value) if name in ("threads", "ranges") else f"{value / _MB:.0f}MB"
            parts.append(f"{prefix}{name}={text}")
    parts.append(f"py blocks={sys.getallocatedblocks()}")
    return ", ".join(parts)
