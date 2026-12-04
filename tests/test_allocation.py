"""Storage-level tests for the batch allocation API.

Covers:
* contiguous, aligned, range-bounded placement and all-zero block semantics;
* a layout where per-segment first-fit (greedy in request order) fails but a
  global backtracking search still finds the unique solution;
* no-solution batches, including fragmentation that defeats single segments;
* atomic rollback when the insert phase fails midway;
* the longest remaining contiguous hole reported for the next batch.
"""

import pytest

from app.storage import (
    BLOCK_SIZE,
    AllocationRequest,
    NoSpaceError,
    OutOfRangeError,
    VolumeStorage,
)


def blk(seed: int) -> bytes:
    return bytes([seed & 0xFF]) * BLOCK_SIZE


@pytest.fixture()
def store(tmp_path):
    s = VolumeStorage(str(tmp_path / "a.db"), volume_blocks=40)
    yield s
    s.close()


def occupied_set(s: VolumeStorage, n: int = 40) -> set[int]:
    return set(s.range_info(0, n)["allocated_blocks"])


# ------------------------------------------------------------------ happy paths
def test_single_segment_basic_alignment_and_zero_blocks(store):
    result = store.allocate_batch(
        [AllocationRequest(count=3, range_start=0, range_end=20, alignment=4)]
    )
    assert result.allocated_blocks == 3
    seg = result.segments[0]
    assert seg["start"] == 0 and seg["count"] == 3
    assert seg["start"] % seg["alignment"] == 0
    # every chosen LBA is allocated and holds an all-zero block (still occupied)
    for lba in range(0, 3):
        assert store.read_block(lba) == b"\x00" * BLOCK_SIZE
        assert store.is_allocated(lba)
    # the other 37 blocks stay holes; longest hole is 37 (LBA 3..39)
    assert result.longest_hole == 37
    assert store.stats()["allocated_blocks"] == 3


def test_alignment_skips_to_next_multiple(store):
    # window starts at 1, alignment 8 -> earliest legal start is 8
    result = store.allocate_batch(
        [AllocationRequest(count=2, range_start=1, range_end=20, alignment=8)]
    )
    assert result.segments[0]["start"] == 8
    assert result.longest_hole == 30  # hole LBA 10..39


def test_range_window_is_respected(store):
    result = store.allocate_batch(
        [AllocationRequest(count=2, range_start=20, range_end=24, alignment=2)]
    )
    start = result.segments[0]["start"]
    assert 20 <= start and start + 2 <= 24
    assert start % 2 == 0


def test_allocated_zero_blocks_count_as_occupied(store):
    # explicitly written all-zero block must block allocation
    store.write_block(4, b"\x00" * BLOCK_SIZE)
    result = store.allocate_batch(
        [AllocationRequest(count=4, range_start=0, range_end=8, alignment=4)]
    )
    # only aligned starts are 0 (run 0..3 fits, skips the zero block at 4)
    assert result.segments[0]["start"] == 0
    with pytest.raises(NoSpaceError):
        # count 5 aligned 4 in [0,8): start 0 would hit LBA 4
        store.allocate_batch(
            [AllocationRequest(count=5, range_start=0, range_end=8, alignment=4)]
        )


def test_three_segments_are_contiguous_aligned_and_disjoint(store):
    # pre-occupy LBA 10 so placement has to navigate around it
    store.write_block(10, blk(7))
    result = store.allocate_batch([
        AllocationRequest(count=2, range_start=0, range_end=40, alignment=4),
        AllocationRequest(count=3, range_start=0, range_end=40, alignment=8),
        AllocationRequest(count=1, range_start=0, range_end=40, alignment=2),
    ])
    assert len(result.segments) == 3
    runs = []
    for seg in result.segments:
        start, count, alignment = seg["start"], seg["count"], seg["alignment"]
        assert start % alignment == 0
        run = set(range(start, start + count))
        assert 10 not in run  # the pre-occupied block is never reused
        runs.append(run)
    assert runs[0].isdisjoint(runs[1])
    assert runs[0].isdisjoint(runs[2])
    assert runs[1].isdisjoint(runs[2])
    # commit visible afterwards
    after = occupied_set(store)
    for run in runs:
        assert run <= after
    assert 10 in after
    assert store.stats()["allocated_blocks"] == 1 + 2 + 3 + 1


def test_longest_hole_reflects_fragmentation(store):
    # occupy LBA 5: allocating [0,2) splits nothing, but a block at 3 does
    store.write_block(3, blk(1))
    result = store.allocate_batch(
        [AllocationRequest(count=1, range_start=0, range_end=3, alignment=1)]
    )
    # start 0 taken by batch, LBA 1..2 hole (2), LBA 4..39 hole (36)
    assert result.longest_hole == 36


def test_longest_hole_zero_when_volume_fills(store):
    small = VolumeStorage(store.db_path + ".small.db", volume_blocks=4)
    try:
        result = small.allocate_batch(
            [AllocationRequest(count=4, range_start=0, range_end=4, alignment=1)]
        )
        assert result.longest_hole == 0
    finally:
        small.close()


# ------------------------------------------------------------------ greedy-miss
def test_greedy_first_fit_misses_but_backtracking_finds_solution(store):
    """Layout that defeats one-by-one first-fit in request order.

    Volume of 40 blocks, all free.
      Segment A: count=2, window [0, 8), alignment=4 -> starts {0, 4}
      Segment B: count=4, window [0, 5), alignment=4 -> only start 0 fits
                 (start 4 would make the run 4..7 spill out of the window)
    A greedy pass that places A at its earliest start (0) leaves B without any
    feasible start and wrongly reports "no space". The unique global solution
    is A@4 (LBA 4..5) together with B@0 (LBA 0..3).
    """
    result = store.allocate_batch([
        AllocationRequest(count=2, range_start=0, range_end=8, alignment=4),
        AllocationRequest(count=4, range_start=0, range_end=5, alignment=4),
    ])
    starts = {seg["index"]: seg["start"] for seg in result.segments}
    assert starts == {0: 4, 1: 0}
    assert occupied_set(store) == {0, 1, 2, 3, 4, 5}
    # longest remaining hole is LBA 6..39 = 34 blocks
    assert result.longest_hole == 34


def test_greedy_miss_with_existing_occupancy(store):
    """A second greedy-miss layout with holes fragmented by occupied blocks.

    Free hole extents: [0..3] and [8..11] (LBA 4..7 occupied).
      Segment A: count=1, window [0, 12), alignment=4 -> starts {0, 8}
      Segment B: count=4, window [0, 4),  alignment=1 -> only start 0 fits
    Greedy A@0 steals B's sole slot; backtracking must move A to 8.
    """
    for lba in range(4, 8):
        store.write_block(lba, blk(lba))
    result = store.allocate_batch([
        AllocationRequest(count=1, range_start=0, range_end=12, alignment=4),
        AllocationRequest(count=4, range_start=0, range_end=4, alignment=1),
    ])
    starts = {seg["index"]: seg["start"] for seg in result.segments}
    assert starts == {0: 8, 1: 0}


# ------------------------------------------------------------------ no solution
def test_no_solution_when_holes_too_fragmented(store):
    # occupy every other LBA so no two contiguous holes exist anywhere
    for lba in range(0, 40, 2):
        store.write_block(lba, blk(lba))
    before = occupied_set(store)
    with pytest.raises(NoSpaceError):
        store.allocate_batch(
            [AllocationRequest(count=2, range_start=0, range_end=40, alignment=1)]
        )
    # failure allocates nothing
    assert occupied_set(store) == before
    assert store.stats()["allocated_blocks"] == 20


def test_no_solution_for_batch_due_to_segment_conflict(store):
    # both segments need 4 aligned-4 blocks but the shared window [0, 6) only
    # offers one feasible start (0); two of them cannot be placed disjointly
    with pytest.raises(NoSpaceError):
        store.allocate_batch([
            AllocationRequest(count=4, range_start=0, range_end=6, alignment=4),
            AllocationRequest(count=4, range_start=0, range_end=6, alignment=4),
        ])
    assert store.stats()["allocated_blocks"] == 0


def test_no_solution_leaves_state_untouched(store):
    store.write_block(5, blk(5))
    before = {lba: store.read_block(lba) for lba in range(40)}
    with pytest.raises(NoSpaceError):
        store.allocate_batch([
            AllocationRequest(count=30, range_start=0, range_end=40, alignment=1),
            AllocationRequest(count=20, range_start=0, range_end=40, alignment=1),
        ])
    after = {lba: store.read_block(lba) for lba in range(40)}
    assert before == after


# ------------------------------------------------------------------ validation
def test_validation_errors(store):
    with pytest.raises(OutOfRangeError):
        store.allocate_batch([])  # empty batch
    with pytest.raises(OutOfRangeError):
        store.allocate_batch(
            [AllocationRequest(1, 0, 40, 1) for _ in range(4)]
        )  # too many segments
    with pytest.raises(OutOfRangeError):
        store.allocate_batch(
            [AllocationRequest(0, 0, 40, 1)]
        )  # count must be positive
    with pytest.raises(OutOfRangeError):
        store.allocate_batch(
            [AllocationRequest(1, 0, 40, 0)]
        )  # alignment must be positive
    with pytest.raises(OutOfRangeError):
        store.allocate_batch(
            [AllocationRequest(1, 40, 40, 1)]
        )  # empty window: range_start == range_end
    with pytest.raises(OutOfRangeError):
        store.allocate_batch(
            [AllocationRequest(1, 0, 41, 1)]
        )  # ...and beyond the volume
    with pytest.raises(OutOfRangeError):
        # aligned run of 3 blocks cannot fit in a 2-block window
        store.allocate_batch(
            [AllocationRequest(3, 0, 2, 4)]
        )
    assert store.stats()["allocated_blocks"] == 0


# ------------------------------------------------------------------ atomicity
class _FlakyStorage(VolumeStorage):
    """Storage whose second segment insert fails midway through the batch."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.insert_calls = 0

    def _insert_zero_blocks(self, conn, plan, zero_block):
        for start, count in plan:
            self.insert_calls += 1
            if self.insert_calls == 2:
                raise RuntimeError("injected write failure")
            conn.executemany(
                "INSERT INTO blocks(lba, data) VALUES (?, ?)",
                (
                    (lba, zero_block)
                    for lba in range(start, start + count)
                ),
            )


def test_mid_write_failure_rolls_back_the_whole_batch(tmp_path):
    flaky = _FlakyStorage(str(tmp_path / "flaky.db"), volume_blocks=40)
    try:
        with pytest.raises(RuntimeError, match="injected write failure"):
            flaky.allocate_batch([
                AllocationRequest(count=2, range_start=0, range_end=20,
                                  alignment=4),
                AllocationRequest(count=2, range_start=20, range_end=40,
                                  alignment=4),
            ])
        # transaction rolled back: not a single block of the batch remains
        assert flaky.stats()["allocated_blocks"] == 0
        assert flaky.range_info(0, 40)["hole_blocks"] == list(range(40))
        # storage stays usable after the rolled-back batch
        ok = flaky.allocate_batch(
            [AllocationRequest(count=2, range_start=0, range_end=20,
                               alignment=4)]
        )
        assert ok.segments[0]["start"] == 0
        assert flaky.stats()["allocated_blocks"] == 2
    finally:
        flaky.close()


# ------------------------------------------------------------------ performance
def test_worst_shaped_no_solution_is_pruned_quickly():
    import time

    from app.storage import _plan_batch

    # Whole-volume windows whose demand barely exceeds capacity: without the
    # capacity prunes the exhaustive search explores billions of branches.
    segs = [
        AllocationRequest(count=342, range_start=0, range_end=1024, alignment=1)
        for _ in range(3)
    ]
    started = time.perf_counter()
    assert _plan_batch(segs, set(), 1024) is None
    assert time.perf_counter() - started < 1.0
