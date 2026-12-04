"""Storage-level tests: block semantics and overlapping move semantics."""

import pytest

from app.storage import (
    BLOCK_SIZE,
    DestinationOccupiedError,
    InvalidBlockSizeError,
    OutOfRangeError,
    VolumeStorage,
)


def blk(seed: int) -> bytes:
    return bytes([seed & 0xFF]) * BLOCK_SIZE


@pytest.fixture()
def store(tmp_path):
    s = VolumeStorage(str(tmp_path / "v.db"), volume_blocks=32)
    yield s
    s.close()


def test_write_read_allocated_and_hole(store):
    assert store.read_block(0) is None
    assert store.is_allocated(0) is False
    store.write_block(0, blk(1))
    assert store.read_block(0) == blk(1)
    assert store.is_allocated(0) is True


def test_all_zero_block_is_allocated_not_hole(store):
    store.write_block(3, b"\x00" * BLOCK_SIZE)
    assert store.is_allocated(3) is True
    info = store.range_info(0, 5)
    assert info["allocated_blocks"] == [3]
    assert info["hole_blocks"] == [0, 1, 2, 4]
    assert info["allocated_extents"] == [{"start": 3, "end": 3}]


def test_wrong_payload_size_rejected(store):
    with pytest.raises(InvalidBlockSizeError):
        store.write_block(0, b"\x00" * (BLOCK_SIZE - 1))
    assert store.read_block(0) is None  # nothing written


def test_free_block_turns_into_hole(store):
    store.write_block(2, blk(9))
    assert store.free_block(2) is True
    assert store.free_block(2) is False
    assert store.read_block(2) is None


def test_range_extents(store):
    for lba in (1, 2, 3, 7):
        store.write_block(lba, blk(lba))
    info = store.range_info(0, 10)
    assert info["allocated_extents"] == [
        {"start": 1, "end": 3},
        {"start": 7, "end": 7},
    ]
    assert info["hole_extents"] == [
        {"start": 0, "end": 0},
        {"start": 4, "end": 6},
        {"start": 8, "end": 9},
    ]


def test_out_of_range_validation(store):
    with pytest.raises(OutOfRangeError):
        store.read_block(32)
    with pytest.raises(OutOfRangeError):
        store.move_blocks(30, 0, 4)
    with pytest.raises(OutOfRangeError):
        store.range_info(-1, 2)


# ------------------------------------------------------------------ moves
def test_move_non_overlapping_destination_holes(store):
    # source pattern: data, hole, data
    store.write_block(0, blk(10))
    store.write_block(2, blk(12))
    result = store.move_blocks(0, 8, 3)
    assert result.moved_blocks == 3
    # disjoint ranges -> every block is relocated by mapping, no payload rewrite
    assert result.rewritten_blocks == 0
    assert store.read_block(8) == blk(10)
    assert store.read_block(9) is None       # hole preserved
    assert store.read_block(10) == blk(12)
    # source range outside destination is fully vacated
    assert all(store.read_block(l) is None for l in range(0, 3))


def test_move_destination_occupied_outside_source_rejected(store):
    store.write_block(0, blk(1))
    store.write_block(9, blk(99))  # destination-only LBA occupied
    with pytest.raises(DestinationOccupiedError) as exc:
        store.move_blocks(0, 8, 3)
    assert exc.value.detail["occupied_lbas"] == [9]
    # failure leaves content and allocation state untouched
    assert store.read_block(0) == blk(1)
    assert store.read_block(9) == blk(99)
    assert store.read_block(8) is None
    assert store.read_block(10) is None


def test_move_overlap_forward(store):
    # 4 source blocks with a hole at offset 2, move +2 over [2..5]
    for lba, seed in ((0, 1), (1, 2), (3, 4)):
        store.write_block(lba, blk(seed))
    result = store.move_blocks(0, 2, 4)
    # overlap LBAs are 2 and 3, but LBA 2 was a hole in the snapshot, so only
    # the s=1->d=3 payload is physically rewritten
    assert result.rewritten_blocks == 1
    # destination keeps pre-move source content and holes
    assert store.read_block(2) == blk(1)
    assert store.read_block(3) == blk(2)
    assert store.read_block(4) is None   # hole traveled
    assert store.read_block(5) == blk(4)
    # source-only LBAs vacated
    assert store.read_block(0) is None
    assert store.read_block(1) is None


def test_move_overlap_backward(store):
    # blocks at 4,5,(hole at 6),7 -> move to 2
    for lba, seed in ((4, 40), (5, 50), (7, 70)):
        store.write_block(lba, blk(seed))
    result = store.move_blocks(4, 2, 4)
    # only s=7->d=5 lands on an LBA that held a row in the snapshot
    assert result.rewritten_blocks == 1
    assert store.read_block(2) == blk(40)
    assert store.read_block(3) == blk(50)
    assert store.read_block(4) is None
    assert store.read_block(5) == blk(70)
    # source-only LBAs 6,7 vacated (6 was already a hole)
    assert store.read_block(6) is None
    assert store.read_block(7) is None


def test_move_identical_ranges_is_noop(store):
    for lba, seed in ((2, 2), (3, 3)):
        store.write_block(lba, blk(seed))
    result = store.move_blocks(2, 2, 3)
    # the two data blocks are payload-written back to their own rows;
    # the hole needs no body write
    assert result.rewritten_blocks == 2
    assert store.read_block(2) == blk(2)
    assert store.read_block(3) == blk(3)
    assert store.read_block(4) is None


def test_move_with_relocation_chain_into_hole(store):
    # src [0..2] -> dst [2..4]; LBA 2 occupied, 3,4 holes; source hole at 1
    store.write_block(0, blk(10))
    store.write_block(2, blk(12))
    result = store.move_blocks(0, 2, 3)
    assert result.rewritten_blocks == 1  # only LBA 2 overlap had a row
    assert store.read_block(2) == blk(10)
    assert store.read_block(3) is None   # source hole at 1 -> destination hole
    assert store.read_block(4) == blk(12)
    assert all(store.read_block(l) is None for l in (0, 1))


def test_move_occupied_inside_overlap_is_allowed(store):
    # overlap occupancy is legal; only destination *outside* source is rejected
    store.write_block(0, blk(1))
    store.write_block(1, blk(99))  # inside overlap when moving 0..1 -> 1..2
    result = store.move_blocks(0, 1, 2)
    # s=0 -> d=1 lands on an existing row (rewrite); s=1 -> d=2 relocates
    assert result.rewritten_blocks == 1
    assert store.read_block(1) == blk(1)
    assert store.read_block(2) == blk(99)
    assert store.read_block(0) is None


def test_failed_move_is_atomic(store):
    store.write_block(0, blk(1))
    store.write_block(1, blk(2))
    store.write_block(8, blk(88))  # will block the move (destination-only)
    before = {lba: store.read_block(lba) for lba in range(10)}
    with pytest.raises(DestinationOccupiedError):
        store.move_blocks(0, 6, 4)
    after = {lba: store.read_block(lba) for lba in range(10)}
    assert before == after


def test_snapshot_consistency_within_move(store):
    # every final destination LBA matches the pre-move source LBA exactly
    pattern = {lba: blk(100 + lba) for lba in range(4, 9, 2)}  # 4,6,8 data; 5,7 holes
    for lba, data in pattern.items():
        store.write_block(lba, data)
    store.move_blocks(4, 6, 5)
    for i in range(5):
        assert store.read_block(6 + i) == pattern.get(4 + i)
    # source-only LBAs 4,5 are holes
    assert store.read_block(4) is None
    assert store.read_block(5) is None


def test_stats(store):
    store.write_block(0, b"\x00" * BLOCK_SIZE)
    stats = store.stats()
    assert stats["block_size"] == BLOCK_SIZE
    assert stats["allocated_blocks"] == 1
    assert stats["hole_blocks"] == 31
