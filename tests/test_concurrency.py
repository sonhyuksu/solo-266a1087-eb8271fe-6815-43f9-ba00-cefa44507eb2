"""Concurrency / snapshot-consistency tests for the storage layer.

While many moves run in parallel, every read must observe only a complete
pre-move or post-move state, and the two range queries (holes vs allocated)
must always partition the queried interval exactly once each.
"""

import random
import threading

import pytest

from app.storage import BLOCK_SIZE, DestinationOccupiedError, VolumeStorage


def blk(seed: int) -> bytes:
    return bytes([seed & 0xFF]) * BLOCK_SIZE


@pytest.fixture()
def store(tmp_path):
    s = VolumeStorage(str(tmp_path / "c.db"), volume_blocks=64)
    yield s
    s.close()


def test_concurrent_moves_keep_allocation_total_and_readable_payloads(store):
    n = 64
    # Every block starts allocated with a distinct payload.
    for lba in range(n):
        store.write_block(lba, blk(lba + 1))

    initial_total = n
    errors: list[Exception] = []
    stop = threading.Event()

    def writer(seed: int) -> None:
        rng = random.Random(seed)
        done = 0
        while done < 80 and not stop.is_set():
            src = rng.randrange(0, n - 8)
            count = rng.randrange(1, 8)
            shift = rng.randrange(-4, 5)
            dst = src + shift
            if dst < 0 or dst + count > n:
                continue
            try:
                store.move_blocks(src, dst, count)
            except DestinationOccupiedError:
                pass  # legitimate rejection, state must be untouched
            except Exception as exc:  # pragma: no cover - fails the test
                errors.append(exc)
                stop.set()
                return
            done += 1

    def reader(seed: int) -> None:
        rng = random.Random(seed + 999)
        checks = 0
        while checks < 300 and not stop.is_set():
            start = rng.randrange(0, n - 4)
            count = rng.randrange(1, n - start + 1)
            info = store.range_info(start, count)
            # holes and allocated blocks partition the interval exactly once
            # within this single coherent call
            partition = sorted(info["allocated_blocks"] + info["hole_blocks"])
            assert partition == list(range(start, start + count))
            # the extents must agree with the LBA lists
            rebuilt: list[int] = []
            for ext in info["allocated_extents"]:
                rebuilt.extend(range(ext["start"], ext["end"] + 1))
            assert rebuilt == info["allocated_blocks"]
            checks += 1

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    threads += [threading.Thread(target=reader, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert all(not t.is_alive() for t in threads), "a worker thread hung"

    # A move only relocates existing blocks (or maps their holes); it never
    # creates or destroys an allocation, so the global total is invariant.
    assert store.stats()["allocated_blocks"] == initial_total
    # Final state is fully consistent: no LBA is both hole and allocated.
    info = store.range_info(0, n)
    assert len(info["allocated_blocks"]) + len(info["hole_blocks"]) == n
    # On the quiescent snapshot every allocated block has a full 4 KiB row.
    for lba in info["allocated_blocks"]:
        data = store.read_block(lba)
        assert data is not None and len(data) == BLOCK_SIZE
    for lba in info["hole_blocks"]:
        assert store.read_block(lba) is None
