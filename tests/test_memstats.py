import sys

import pytest

from tvdinner.memstats import format_memory_line, heap_stats, parse_proc_status, process_stats, total_ram_bytes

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


def test_total_ram_is_plausible():
    total = total_ram_bytes()
    assert total is None or total > 64 * MB


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only figures")
def test_live_figures_on_linux():
    assert process_stats()["rss"] > 0
    heap = heap_stats()  # empty on a non-glibc libc
    assert not heap or heap["used"] > 0
