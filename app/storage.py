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


class InvalidBlockSizeError(VolumeError):
    status_code = 422


@dataclass(frozen=True)
class MoveResult:
    moved_blocks: int
    rewritten_blocks: int
    source: int
    destination: int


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


class VolumeStorage:
    """Thread-safe SQLite implementation of the single-volume block store."""

    def __init__(self, db_path: str, volume_blocks: int = DEFAULT_VOLUME_BLOCKS) -> None:
        if volume_blocks <= 0:
            raise ValueError("volume_blocks must be positive")
        self.db_path = db_path
        self.volume_blocks = volume_blocks
        # Writers are serialized so each move/write takes one coherent
        # snapshot of the volume. WAL lets readers run concurrently with that.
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
        row = self._conn.execute(
            "SELECT 1 FROM blocks WHERE lba = ? LIMIT 1", (lba,)
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------ inspection
    def range_info(self, start: int, count: int) -> dict:
        self._check_range(start, count)
        end_exclusive = start + count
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
