"""Single-volume block storage backed by SQLite.

The virtual volume is a flat array of fixed-size blocks (4 KiB) addressed by a
logical block address (LBA, zero based).  A block is *allocated* when a row for
its LBA exists in the ``blocks`` table; a missing row is a *hole*.  An
explicitly written all-zero block keeps its row and therefore counts as
allocated, not as a hole.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from dataclasses import dataclass

BLOCK_SIZE = 4096
DEFAULT_VOLUME_BLOCKS = 1024


class VolumeError(Exception):
    """Base class for storage level errors."""

    status_code = 400

    def __init__(self, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class OutOfRangeError(VolumeError):
    status_code = 422


class DestinationOccupiedError(VolumeError):
    status_code = 409


class NoSpaceError(VolumeError):
    """The batch cannot be placed under the current committed volume state."""

    status_code = 409


class InvalidBlockSizeError(VolumeError):
    status_code = 422


MAX_BATCH_SEGMENTS = 3


@dataclass(frozen=True)
class MoveResult:
    moved_blocks: int
    rewritten_blocks: int
    source: int
    destination: int


@dataclass(frozen=True)
class AllocationRequest:
    """One segment of a batch allocation request.

    ``range_start`` / ``range_end`` delimit the *inclusive-start,
    exclusive-end* address window the segment is allowed to occupy.
    ``alignment`` is the alignment unit measured in blocks: the chosen start
    LBA must be an integer multiple of it.
    """

    count: int
    range_start: int
    range_end: int
    alignment: int


@dataclass(frozen=True)
class AllocationResult:
    segments: tuple[dict[str, int], ...]
    allocated_blocks: int
    longest_hole: int


def _extents(lbas: list[int]) -> list[dict[str, int]]:
    """Compress a sorted list of LBAs into inclusive ``[start, end]`` extents."""
    out: list[dict[str, int]] = []
    if not lbas:
        return out
    start = prev = lbas[0]
    for lba in lbas[1:]:
        if lba == prev + 1:
            prev = lba
            continue
        out.append({"start": start, "end": prev})
        start = prev = lba
    out.append({"start": start, "end": prev})
    return out


def _hole_extents(
    occupied: set[int], volume_blocks: int
) -> list[tuple[int, int]]:
    """Inclusive ``[start, end]`` extents of every hole in the volume."""
    out: list[tuple[int, int]] = []
    start = 0
    while start < volume_blocks:
        if start in occupied:
            start += 1
            continue
        end = start
        while end + 1 < volume_blocks and end + 1 not in occupied:
            end += 1
        out.append((start, end))
        start = end + 1
    return out


def _candidate_starts(
    seg: AllocationRequest,
    holes: list[tuple[int, int]],
    reserved: list[tuple[int, int]],
) -> list[int]:
    """All aligned start LBAs where ``seg`` fits without touching occupancy.

    A candidate is feasible when its whole ``[start, start + count)`` run lies
    inside one original hole extent and does not intersect any segment already
    placed by the current search branch.
    """
    starts: list[int] = []
    first_aligned = (
        (seg.range_start + seg.alignment - 1) // seg.alignment
    ) * seg.alignment
    for hole_start, hole_end in holes:
        # Intersect the hole with the segment's allowed address window.
        lo = max(hole_start, seg.range_start)
        hi = min(hole_end, seg.range_end - 1)
        # The whole run [start, start + count) must stay inside the window.
        run_hi = hi - seg.count + 1
        if lo > run_hi:
            continue
        # First aligned start at or after the window's lower boundary.
        run_lo = max(lo, first_aligned)
        if run_lo > run_hi:
            continue
        # run_lo may come from an unaligned hole boundary; round it up so the
        # stepped values stay multiples of the alignment unit.
        run_lo = ((run_lo + seg.alignment - 1) // seg.alignment) * seg.alignment
        for start in range(run_lo, run_hi + 1, seg.alignment):
            run_end = start + seg.count - 1
            if any(
                start <= r_end and run_end >= r_start
                for r_start, r_end in reserved
            ):
                continue
            starts.append(start)
    return starts


def _plan_batch(
    segments: list[AllocationRequest],
    occupied: set[int],
    volume_blocks: int,
) -> list[tuple[int, int]] | None:
    """Search for a non-overlapping placement of every segment.

    The search is exhaustive backtracking, so a layout that a one-by-one
    greedy ("first fit per segment in request order") would miss is still
    found. At each depth the segment with the fewest feasible starts (MRV) is
    placed first, which prunes hopeless branches early.
    """
    holes = _hole_extents(occupied, volume_blocks)

    # Cheap global capacity prune: no placement can exist when the segments
    # ask for more blocks than all holes combined. This also makes the worst
    # shaped no-solution batch (whole-volume windows, demand barely over
    # capacity) terminate immediately instead of exploring every placement.
    total_hole_blocks = sum(end - start + 1 for start, end in holes)
    if sum(seg.count for seg in segments) > total_hole_blocks:
        return None

    remaining = set(range(len(segments)))
    chosen: dict[int, tuple[int, int]] = {}

    def search(reserved: list[tuple[int, int]]) -> bool:
        if not remaining:
            return True
        # Residual capacity prune: blocks still needed must fit into the hole
        # space not consumed by segments already placed on this branch.
        reserved_blocks = sum(
            end - start + 1 for start, end in reserved
        )
        remaining_demand = sum(segments[i].count for i in remaining)
        if remaining_demand > total_hole_blocks - reserved_blocks:
            return False
        # MRV: expand the most constrained remaining segment first.
        options: list[tuple[int, list[int], int]] = []
        for idx in remaining:
            starts = _candidate_starts(segments[idx], holes, reserved)
            if not starts:
                return False
            options.append((len(starts), starts, idx))
        options.sort(key=lambda item: (item[0], item[2]))
        _, starts, idx = options[0]
        remaining.remove(idx)
        seg = segments[idx]
        for start in starts:
            placement = (start, start + seg.count - 1)
            chosen[idx] = placement
            reserved.append(placement)
            if search(reserved):
                return True
            reserved.pop()
        del chosen[idx]
        remaining.add(idx)
        return False

    if search([]):
        return [(chosen[i][0], segments[i].count) for i in range(len(segments))]
    return None


class VolumeStorage:
    """Thread-safe SQLite implementation of the single-volume block store."""

    def __init__(self, db_path: str, volume_blocks: int = DEFAULT_VOLUME_BLOCKS) -> None:
        if volume_blocks <= 0:
            raise ValueError("volume_blocks must be positive")
        self.db_path = db_path
        self.volume_blocks = volume_blocks
        # One connection is shared across threads, so every use of it — reads
        # included — takes this lock. Writers hold it for the whole
        # transaction, which both serializes mutations and guarantees that a
        # reader observes a complete pre- or post-operation committed state.
        self._lock = threading.RLock()
        directory = os.path.dirname(os.path.abspath(db_path))
        os.makedirs(directory, exist_ok=True)
        self._conn = sqlite3.connect(
            db_path,
            check_same_thread=False,
            isolation_level=None,  # explicit transaction control
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS blocks (
                lba  INTEGER PRIMARY KEY,
                data BLOB NOT NULL
            )
            """
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ helpers
    def _check_lba(self, lba: int) -> None:
        if not isinstance(lba, int) or lba < 0 or lba >= self.volume_blocks:
            raise OutOfRangeError(
                f"lba {lba!r} is outside the volume",
                {"lba": lba, "volume_blocks": self.volume_blocks},
            )

    def _check_range(self, start: int, count: int) -> None:
        if not isinstance(start, int) or not isinstance(count, int):
            raise OutOfRangeError("start and count must be integers")
        if start < 0 or count <= 0:
            raise OutOfRangeError(
                "start must be >= 0 and count must be > 0",
                {"start": start, "count": count},
            )
        if start + count > self.volume_blocks:
            raise OutOfRangeError(
                "range extends beyond the volume",
                {
                    "start": start,
                    "count": count,
                    "end_exclusive": start + count,
                    "volume_blocks": self.volume_blocks,
                },
            )

    # ------------------------------------------------------------------ block I/O
    def write_block(self, lba: int, data: bytes) -> None:
        self._check_lba(lba)
        if not isinstance(data, (bytes, bytearray)) or len(data) != BLOCK_SIZE:
            raise InvalidBlockSizeError(
                f"block payload must be exactly {BLOCK_SIZE} bytes",
                {"received_bytes": len(data) if data is not None else None,
                 "expected_bytes": BLOCK_SIZE},
            )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO blocks(lba, data) VALUES (?, ?)
                ON CONFLICT(lba) DO UPDATE SET data = excluded.data
                """,
                (lba, bytes(data)),
            )

    def read_block(self, lba: int) -> bytes | None:
        self._check_lba(lba)
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM blocks WHERE lba = ?", (lba,)
            ).fetchone()
        return None if row is None else bytes(row["data"])

    def free_block(self, lba: int) -> bool:
        self._check_lba(lba)
        with self._lock:
            cur = self._conn.execute("DELETE FROM blocks WHERE lba = ?", (lba,))
            return cur.rowcount > 0

    def is_allocated(self, lba: int) -> bool:
        self._check_lba(lba)
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM blocks WHERE lba = ? LIMIT 1", (lba,)
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------ inspection
    def range_info(self, start: int, count: int) -> dict:
        self._check_range(start, count)
        end_exclusive = start + count
        with self._lock:
            rows = self._conn.execute(
                "SELECT lba FROM blocks WHERE lba >= ? AND lba < ? ORDER BY lba",
                (start, end_exclusive),
            ).fetchall()
        allocated = [row["lba"] for row in rows]
        allocated_set = set(allocated)
        holes = [lba for lba in range(start, end_exclusive) if lba not in allocated_set]
        return {
            "start": start,
            "count": count,
            "end_exclusive": end_exclusive,
            "allocated_blocks": allocated,
            "hole_blocks": holes,
            "allocated_extents": _extents(allocated),
            "hole_extents": _extents(holes),
        }

    def stats(self) -> dict:
        with self._lock:
            allocated = self._conn.execute(
                "SELECT COUNT(*) AS n FROM blocks"
            ).fetchone()["n"]
        return {
            "block_size": BLOCK_SIZE,
            "volume_blocks": self.volume_blocks,
            "capacity_bytes": self.volume_blocks * BLOCK_SIZE,
            "allocated_blocks": allocated,
            "hole_blocks": self.volume_blocks - allocated,
        }

    # ------------------------------------------------------------------ allocation
    def _validate_allocation(self, segments: list[AllocationRequest]) -> None:
        if not 1 <= len(segments) <= MAX_BATCH_SEGMENTS:
            raise OutOfRangeError(
                f"a batch must contain 1..{MAX_BATCH_SEGMENTS} segments",
                {"received": len(segments), "max_segments": MAX_BATCH_SEGMENTS},
            )
        for index, seg in enumerate(segments):
            if (
                not isinstance(seg.count, int)
                or not isinstance(seg.range_start, int)
                or not isinstance(seg.range_end, int)
                or not isinstance(seg.alignment, int)
            ):
                raise OutOfRangeError(
                    "count, range_start, range_end and alignment must be integers",
                    {"segment_index": index},
                )
            if seg.count <= 0 or seg.alignment <= 0:
                raise OutOfRangeError(
                    "count and alignment must be positive",
                    {"segment_index": index, "count": seg.count,
                     "alignment": seg.alignment},
                )
            if (
                seg.range_start < 0
                or seg.range_end > self.volume_blocks
                or seg.range_start >= seg.range_end
            ):
                raise OutOfRangeError(
                    "range must be inside the volume: 0 <= range_start < range_end"
                    " <= volume_blocks",
                    {"segment_index": index, "range_start": seg.range_start,
                     "range_end": seg.range_end,
                     "volume_blocks": self.volume_blocks},
                )
            # A correctly aligned run cannot even start inside the window.
            first_aligned = (
                (seg.range_start + seg.alignment - 1) // seg.alignment
            ) * seg.alignment
            if (
                first_aligned >= seg.range_end
                or first_aligned + seg.count > seg.range_end
            ):
                raise OutOfRangeError(
                    "no aligned run of the requested length fits in the range",
                    {"segment_index": index, "range_start": seg.range_start,
                     "range_end": seg.range_end, "count": seg.count,
                     "alignment": seg.alignment},
                )

    def _longest_free_run(
        self,
        holes: list[tuple[int, int]],
        reserved: list[tuple[int, int]],
    ) -> int:
        """Longest contiguous hole after subtracting the placed segments.

        ``holes`` and ``reserved`` are both lists of inclusive
        ``[start, end]`` extents; reserved extents are guaranteed to lie inside
        the holes (they were placed on hole LBAs only).
        """
        if not reserved:
            return max((end - start + 1 for start, end in holes), default=0)
        reserved_sorted = sorted(reserved)
        best = 0
        for h_start, h_end in holes:
            cursor = h_start
            for r_start, r_end in reserved_sorted:
                if r_end < h_start:
                    continue
                if r_start > h_end:
                    break
                if r_start > cursor:
                    best = max(best, r_start - cursor)
                cursor = max(cursor, r_end + 1)
            if cursor <= h_end:
                best = max(best, h_end - cursor + 1)
        return best

    def _insert_zero_blocks(
        self,
        conn: sqlite3.Connection,
        plan: list[tuple[int, int]],
        zero_block: bytes,
    ) -> None:
        """Insert the planned blocks as all-zero rows.

        Kept as a separate method so tests can simulate a mid-batch write
        failure; any exception propagates into the caller's transaction and
        triggers a full rollback.
        """
        for start, count in plan:
            conn.executemany(
                "INSERT INTO blocks(lba, data) VALUES (?, ?)",
                ((lba, zero_block) for lba in range(start, start + count)),
            )

    def allocate_batch(
        self, segments: list[AllocationRequest]
    ) -> AllocationResult:
        """Place up to :data:`MAX_BATCH_SEGMENTS` contiguous segments atomically.

        Planning (which holes to use) and the actual occupancy share one
        committed volume state: a single ``BEGIN IMMEDIATE`` transaction reads
        every existing row, the backtracking search runs against that snapshot
        and only on success are the chosen blocks inserted as all-zero blocks.
        Any failure — no feasible placement or a write error — rolls the whole
        transaction back, so a batch either occupies all its segments or none.
        """
        self._validate_allocation(segments)

        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                # One coherent snapshot of the committed volume: every LBA with
                # a row (including all-zero blocks) counts as occupied.
                occupied = {
                    row["lba"]
                    for row in conn.execute("SELECT lba FROM blocks").fetchall()
                }

                plan = _plan_batch(segments, occupied, self.volume_blocks)
                if plan is None:
                    raise NoSpaceError(
                        "the batch cannot be placed in the current free holes",
                        {
                            "segments": [
                                {
                                    "index": i,
                                    "count": s.count,
                                    "range_start": s.range_start,
                                    "range_end": s.range_end,
                                    "alignment": s.alignment,
                                }
                                for i, s in enumerate(segments)
                            ]
                        },
                    )

                zero_block = b"\x00" * BLOCK_SIZE
                # Plain INSERT (not UPSERT): the planner proved every target is
                # a hole in this snapshot, so a conflict means a broken plan and
                # must abort the batch rather than overwrite existing data.
                self._insert_zero_blocks(conn, plan, zero_block)

                # Recompute the longest remaining contiguous hole from the same
                # snapshot plus the rows this batch is about to commit.
                holes = _hole_extents(occupied, self.volume_blocks)
                reserved = [(start, start + count - 1) for start, count in plan]
                longest_hole = self._longest_free_run(holes, reserved)

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return AllocationResult(
            segments=tuple(
                {
                    "index": i,
                    "start": start,
                    "count": count,
                    "range_start": segments[i].range_start,
                    "range_end": segments[i].range_end,
                    "alignment": segments[i].alignment,
                }
                for i, (start, count) in enumerate(plan)
            ),
            allocated_blocks=sum(s.count for s in segments),
            longest_hole=longest_hole,
        )

    # ------------------------------------------------------------------ the move
    def move_blocks(self, source: int, destination: int, count: int) -> MoveResult:
        """Move ``count`` blocks from ``source`` to ``destination``.

        The two ranges may overlap. Every destination LBA that is not part of
        the source range must currently be a hole, otherwise the move is
        rejected and nothing changes. On success the destination range holds
        the pre-move source contents (including holes) and the part of the
        source range outside the destination range becomes holes.

        ``rewritten_blocks`` counts payloads that had to be physically written
        to an already allocated destination LBA (possible only inside the
        overlap). Blocks relocated purely by changing their address mapping
        (row key) are not counted.
        """
        self._check_range(source, count)
        self._check_range(destination, count)

        src_end = source + count
        dst_end = destination + count
        src_lbas = set(range(source, src_end))
        dst_lbas = set(range(destination, dst_end))
        source_only = sorted(src_lbas - dst_lbas)

        with self._lock:
            conn = self._conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                # One coherent snapshot of every LBA the operation can touch.
                lo = min(source, destination)
                hi = max(src_end, dst_end)
                snapshot = {
                    row["lba"]: bytes(row["data"])
                    for row in conn.execute(
                        "SELECT lba, data FROM blocks WHERE lba >= ? AND lba < ?",
                        (lo, hi),
                    ).fetchall()
                }

                # Precondition: destination outside source must be holes.
                occupied_outside = sorted(
                    lba for lba in dst_lbas - src_lbas if lba in snapshot
                )
                if occupied_outside:
                    raise DestinationOccupiedError(
                        "destination range is occupied outside the source range",
                        {
                            "occupied_lbas": occupied_outside,
                            "allocated_extents": _extents(occupied_outside),
                        },
                    )

                # Classify every source LBA against the snapshot.
                relocations: list[tuple[int, int]] = []
                rewrites: list[tuple[int, int]] = []
                hole_targets: list[int] = []
                for i in range(count):
                    s = source + i
                    d = destination + i
                    if s not in snapshot:
                        hole_targets.append(d)          # hole travels with the data
                    elif d not in snapshot:
                        relocations.append((s, d))      # mapping change only
                    else:
                        rewrites.append((s, d))         # payload must be copied

                # Phase 1: pure address-map relocations. Proven disjoint, so no
                # PRIMARY KEY collision can occur.
                for s, d in relocations:
                    conn.execute(
                        "UPDATE blocks SET lba = ? WHERE lba = ?", (d, s)
                    )

                # Phase 2: overlap blocks whose destination already held data
                # get the source payload physically written.
                for s, d in rewrites:
                    conn.execute(
                        """
                        INSERT INTO blocks(lba, data) VALUES (?, ?)
                        ON CONFLICT(lba) DO UPDATE SET data = excluded.data
                        """,
                        (d, snapshot[s]),
                    )

                # Phase 3: destinations that correspond to source holes must
                # end up as holes (they can hold rows after phase 1 chains).
                for d in hole_targets:
                    conn.execute("DELETE FROM blocks WHERE lba = ?", (d,))

                # Phase 4: release the part of the source range not covered by
                # the destination range.
                for lba in source_only:
                    conn.execute("DELETE FROM blocks WHERE lba = ?", (lba,))

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return MoveResult(
            moved_blocks=count,
            rewritten_blocks=len(rewrites),
            source=source,
            destination=destination,
        )
