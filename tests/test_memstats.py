import sys

import pytest

from tvdinner import memstats
from tvdinner.memstats import (
    format_memory_line,
    heap_stats,
    limit_malloc_arenas,
    parse_mem_available,
    parse_proc_status,
    process_stats,
    release_free_heap,
    total_ram_bytes,
)

MB = 1024 * 1024


def test_parse_proc_status_converts_kb_and_skips_other_fields():
    text = "Name:\ttvdinner\nVmRSS:\t  2048 kB\nRssAnon:\t 1024 kB\nVmSwap:\t 0 kB\nThreads:\t31\nVmPeak:\t 9 kB\n"
    assert parse_proc_status(text) == {"rss": 2 * MB, "anon": MB, "swap": 0, "threads": 31}


def test_parse_proc_status_tolerates_garbage():
    assert parse_proc_status("VmRSS:\nThreads: x\nnonsense") == {}


def test_format_memory_line_labels_each_source_and_leaves_counts_bare():
    line = format_memory_line({"rss": 2 * MB, "threads": 31}, {"free": MB}, {"total": 5 * MB, "ranges": 2})
    assert line.startswith("rss=2MB, threads=31, heap free=1MB, cache total=5MB, cache ranges=2, py blocks=")


def test_format_memory_line_with_nothing_available():
    assert format_memory_line({}, {}, {}).startswith("py blocks=")


def test_parse_mem_available():
    assert parse_mem_available("MemTotal: 9 kB\nMemAvailable:    2048 kB\n") == 2 * MB
    assert parse_mem_available("MemTotal: 9 kB\nMemAvailable:\n") is None


def test_total_ram_is_plausible():
    total = total_ram_bytes()
    assert total is None or total > 64 * MB


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only figures")
def test_live_figures_on_linux():
    assert process_stats()["rss"] > 0
    heap = heap_stats()  # empty on a non-glibc libc
    assert not heap or heap["used"] > 0


def test_malloc_tuning_is_a_no_op_off_linux(monkeypatch):
    monkeypatch.setattr(memstats.sys, "platform", "win32")
    assert limit_malloc_arenas() is False
    assert release_free_heap() is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="glibc only")
def test_malloc_tuning_works_on_glibc():
    if memstats._glibc() is None:
        pytest.skip("not glibc")
    assert limit_malloc_arenas() is True
    assert release_free_heap() is True
