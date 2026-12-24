import sys

import pytest

from tvdinner import memstats
from tvdinner.memstats import (
    SlabGrowthTracker,
    format_memory_line,
    heap_stats,
    limit_malloc_arenas,
    parse_meminfo,
    parse_proc_status,
    process_stats,
    release_free_heap,
    system_stats,
    total_ram_bytes,
    usable_ram,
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


def test_format_memory_line_includes_system_figures():
    assert "cache total=5MB, system slab=3MB, py blocks=" in format_memory_line({}, {}, {"total": 5 * MB}, {"slab": 3 * MB})


def test_parse_meminfo_skips_lines_that_do_not_parse():
    text = "MemAvailable:    2048 kB\nSlab:\nHugePages_Total:       0\nnonsense\n"
    assert parse_meminfo(text) == {"MemAvailable": 2 * MB}


def test_usable_ram_leaves_out_reclaimable_kernel_memory():
    assert usable_ram({"MemAvailable": 10 * MB, "KReclaimable": 4 * MB, "SReclaimable": 3 * MB}) == 6 * MB
    assert usable_ram({"MemAvailable": 10 * MB, "SReclaimable": 3 * MB}) == 7 * MB
    assert usable_ram({"MemAvailable": 2 * MB, "KReclaimable": 4 * MB}) == 0
    assert usable_ram({"MemAvailable": 2 * MB}) == 2 * MB
    assert usable_ram({}) is None


def test_slab_growth_is_reported_once_per_step():
    tracker = SlabGrowthTracker(step=100)
    readings = [500, 450, 540, 550, 600, 650, 655]
    assert [tracker.update(r) for r in readings] == [None, None, None, 100, None, 200, None]


def test_slab_growth_can_be_reported_again_after_memory_is_released():
    tracker = SlabGrowthTracker(step=100)
    assert [tracker.update(r) for r in (500, 600, 510, 610, None)] == [None, 100, None, 110, None]


def test_total_ram_is_plausible():
    total = total_ram_bytes()
    assert total is None or total > 64 * MB


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux-only figures")
def test_live_figures_on_linux():
    assert process_stats()["rss"] > 0
    assert system_stats()["slab"] > 0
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
