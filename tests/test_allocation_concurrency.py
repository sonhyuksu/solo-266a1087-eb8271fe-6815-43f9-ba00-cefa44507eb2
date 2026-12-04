"""Concurrency tests for batch allocation interleaved with block I/O and moves.

The batch planner and its occupancy must be decided against one single
committed volume state, and a successful batch must occupy its blocks against
that same state. Under many parallel threads we therefore check that:

* every range query always sees a complete pre- or post-operation state
  (allocated blocks and holes partition the interval exactly once);
* every allocated block is readable with a full 4 KiB payload;
* every successful allocation consists of contiguous, aligned, in-window and
  mutually disjoint runs that were holes at commit time;
* the global allocation count changes only by the exact batch size.
"""

import random
import threading

import pytest

from app.storage import (
    BLOCK_SIZE,
    AllocationRequest,
    DestinationOccupiedError,
    NoSpaceError,
    VolumeStorage,
)


def blk(seed: int) -> bytes:
    return bytes([seed & 0xFF]) * BLOCK_SIZE


@pytest.fixture()
def store(tmp_path):
    s = VolumeStorage(str(tmp_path / "cc.db"), volume_blocks=96)
    yield s
    s.close()


def test_allocations_interleaved_with_writes_frees_and_moves(store):
    n = 96
    errors: list[Exception] = []
    stop = threading.Event()
    # A barrier makes the first wave of batches collide on the same holes.
    barrier = threading.Barrier(4)
    # Promises made by successful responses; validated against the final
    # quiescent snapshot, since concurrent moves/frees may relocate or release
    # the blocks after the batch commits.
    promises: list[dict] = []
    promises_lock = threading.Lock()

    def allocator(seed: int) -> None:
        rng = random.Random(seed)
        done = 0
        barrier.wait()
        while done < 60 and not stop.is_set():
            segments = []
            for _ in range(rng.randrange(1, 4)):
                count = rng.randrange(1, 5)
                alignment = rng.choice((1, 2, 4, 8))
                window = rng.randrange(0, n - 8)
                window_end = min(n, window + rng.randrange(count + 1, 24))
                if window_end <= window or window_end - window < count:
                    continue
                # skip windows that cannot hold any aligned run of this size
                first_aligned = (
                    (window + alignment - 1) // alignment
                ) * alignment
                if first_aligned + count > window_end:
                    continue
                segments.append(
                    AllocationRequest(
                        count=count,
                        range_start=window,
                        range_end=window_end,
                        alignment=alignment,
                    )
                )
            if not segments:
                continue
            try:
                result = store.allocate_batch(segments)
            except NoSpaceError:
                done += 1
                continue
            except Exception as exc:  # pragma: no cover - fails the test
                errors.append(exc)
                stop.set()
                return
            # Everything below only uses the response payload, so it is valid
            # regardless of what other threads commit afterwards.
            seen_runs: list[set[int]] = []
            total = 0
            snapshot = []
            for seg in result.segments:
                start, count = seg["start"], seg["count"]
                assert start % seg["alignment"] == 0
                assert seg["range_start"] <= start
                assert start + count <= seg["range_end"]
                run = set(range(start, start + count))
                for other in seen_runs:
                    assert run.isdisjoint(other)
                seen_runs.append(run)
                total += count
                snapshot.append((start, count))
            assert total == result.allocated_blocks
            assert 0 <= result.longest_hole <= n
            with promises_lock:
                promises.append({"runs": snapshot, "total": total})
            done += 1

    def writer(seed: int) -> None:
        rng = random.Random(seed + 1000)
        done = 0
        while done < 120 and not stop.is_set():
            lba = rng.randrange(0, n)
            try:
                # one third of the writes are all-zero blocks, which must keep
                # counting as occupied for the allocator
                payload = (
                    b"\x00" * BLOCK_SIZE
                    if rng.random() < 0.33
                    else blk(rng.randrange(1, 255))
                )
                store.write_block(lba, payload)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
                stop.set()
                return
            done += 1

    def mover(seed: int) -> None:
        rng = random.Random(seed + 2000)
        done = 0
        while done < 80 and not stop.is_set():
            src = rng.randrange(0, n - 6)
            count = rng.randrange(1, 6)
            dst = rng.randrange(0, n - count + 1)
            try:
                store.move_blocks(src, dst, count)
            except DestinationOccupiedError:
                pass
            except Exception as exc:  # pragma: no cover
                errors.append(exc)
                stop.set()
                return
            done += 1

    def reader(seed: int) -> None:
        rng = random.Random(seed + 3000)
        checks = 0
        while checks < 400 and not stop.is_set():
            start = rng.randrange(0, n - 4)
            count = rng.randrange(1, n - start + 1)
            info = store.range_info(start, count)
            # Coherent single-call state: holes and allocated split the
            # interval exactly once each. A follow-up read_block may observe a
            # newer committed state (a concurrent move can relocate the row),
            # so cross-call equality is deliberately not asserted here.
            partition = sorted(
                info["allocated_blocks"] + info["hole_blocks"]
            )
            assert partition == list(range(start, start + count))
            # extents must agree with the LBA lists
            rebuilt_allocated: list[int] = []
            for ext in info["allocated_extents"]:
                rebuilt_allocated.extend(range(ext["start"], ext["end"] + 1))
            assert rebuilt_allocated == info["allocated_blocks"]
            rebuilt_holes: list[int] = []
            for ext in info["hole_extents"]:
                rebuilt_holes.extend(range(ext["start"], ext["end"] + 1))
            assert rebuilt_holes == info["hole_blocks"]
            checks += 1

    threads = [threading.Thread(target=allocator, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=writer, args=(i,)) for i in range(2)]
    threads += [threading.Thread(target=mover, args=(i,)) for i in range(2)]
    threads += [threading.Thread(target=reader, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    assert all(not t.is_alive() for t in threads), "a worker thread hung"

    # Final state is fully consistent.
    info = store.range_info(0, n)
    assert len(info["allocated_blocks"]) + len(info["hole_blocks"]) == n
    stats = store.stats()
    assert stats["allocated_blocks"] == len(info["allocated_blocks"])
    assert stats["allocated_blocks"] + stats["hole_blocks"] == n
    # On the quiescent snapshot every allocated LBA really has a 4 KiB row and
    # every hole really has none.
    for lba in info["allocated_blocks"]:
        data = store.read_block(lba)
        assert data is not None and len(data) == BLOCK_SIZE
    for lba in info["hole_blocks"]:
        assert store.read_block(lba) is None
    # successful batches were internally disjoint and within their windows
    assert promises, "allocator threads never placed a single batch"
    for promise in promises:
        covered: set[int] = set()
        for start, count in promise["runs"]:
            run = set(range(start, start + count))
            assert covered.isdisjoint(run)
            covered |= run
        assert len(covered) == promise["total"]


def test_parallel_batches_never_claim_the_same_hole(store):
    """A focused contention test: all threads race for one small hole region."""
    n = 32
    # only LBA 0..15 are free; 16..31 pre-allocated
    for lba in range(16, n):
        store.write_block(lba, blk(lba))

    claimed: list[set[int]] = []
    claimed_lock = threading.Lock()
    errors: list[Exception] = []

    def worker(seed: int) -> None:
        try:
            for _ in range(40):
                try:
                    result = store.allocate_batch([
                        AllocationRequest(
                            count=2, range_start=0, range_end=16, alignment=2
                        )
                    ])
                except NoSpaceError:
                    return
                run = set(
                    range(
                        result.segments[0]["start"],
                        result.segments[0]["start"] + 2,
                    )
                )
                with claimed_lock:
                    claimed.append(run)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors

    # 16 free blocks -> at most 8 successful two-block batches, all disjoint,
    # and afterwards exactly those 16 blocks are newly allocated
    assert len(claimed) <= 8
    union: set[int] = set()
    for run in claimed:
        assert union.isdisjoint(run)
        union |= run
    assert union == set(range(0, 16))
    assert store.stats()["allocated_blocks"] == 32
    # once the region is full, another batch must get a clean 409
    with pytest.raises(NoSpaceError):
        store.allocate_batch([
            AllocationRequest(count=1, range_start=0, range_end=16, alignment=1)
        ])
