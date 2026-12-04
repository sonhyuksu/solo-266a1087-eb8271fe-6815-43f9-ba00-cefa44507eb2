"""FastAPI single-volume block API.

Blocks are 4 KiB each. Allocated blocks are rows in the SQLite ``blocks``
table; a missing row is a hole. Writing an all-zero block allocates the LBA.
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .storage import (
    BLOCK_SIZE,
    DEFAULT_VOLUME_BLOCKS,
    DestinationOccupiedError,
    VolumeError,
    VolumeStorage,
)

DB_PATH = os.environ.get("VOLUME_DB_PATH", "/data/volume.db")
VOLUME_BLOCKS = int(os.environ.get("VOLUME_BLOCKS", str(DEFAULT_VOLUME_BLOCKS)))


class MoveRequest(BaseModel):
    source: int = Field(..., ge=0, description="source start LBA")
    destination: int = Field(..., ge=0, description="destination start LBA")
    count: int = Field(..., gt=0, description="number of 4 KiB blocks to move")


storage: VolumeStorage | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global storage
    storage = VolumeStorage(DB_PATH, VOLUME_BLOCKS)
    try:
        yield
    finally:
        storage.close()
        storage = None


app = FastAPI(
    title="Single-Volume Block Move API",
    version="1.0.0",
    description=(
        "Manage one virtual volume as 4 KiB blocks in SQLite. "
        "Query holes/allocated blocks and move overlapping block ranges."
    ),
    lifespan=lifespan,
)


@app.exception_handler(VolumeError)
async def volume_error_handler(request: Request, exc: VolumeError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message, "detail": exc.detail},
    )


def get_storage() -> VolumeStorage:
    assert storage is not None, "storage is not initialized"
    return storage


@app.get("/health", tags=["volume"])
def health() -> dict:
    return {"status": "ok"}


@app.get("/volume/stats", tags=["volume"])
def volume_stats() -> dict:
    return get_storage().stats()


@app.get("/blocks/{lba}", tags=["blocks"], responses={404: {"description": "hole"}})
def read_block(lba: int) -> Response:
    data = get_storage().read_block(lba)
    if data is None:
        return Response(status_code=404, content=b"", media_type="application/octet-stream")
    return Response(content=data, media_type="application/octet-stream")


@app.put(
    "/blocks/{lba}",
    tags=["blocks"],
    responses={422: {"description": "payload is not exactly 4 KiB"}},
)
async def write_block(lba: int, request: Request) -> dict:
    payload = await request.body()
    get_storage().write_block(lba, payload)
    return {"lba": lba, "written_bytes": len(payload), "allocated": True}


@app.delete("/blocks/{lba}", tags=["blocks"])
def free_block(lba: int) -> dict:
    was_allocated = get_storage().free_block(lba)
    return {"lba": lba, "freed": was_allocated, "allocated": False}


@app.get("/ranges", tags=["ranges"])
def query_range(start: int, count: int) -> dict:
    return get_storage().range_info(start, count)


@app.post("/blocks/move", tags=["move"])
def move_blocks(body: MoveRequest) -> dict:
    result = get_storage().move_blocks(
        body.source, body.destination, body.count
    )
    return {
        "source": result.source,
        "destination": result.destination,
        "moved_blocks": result.moved_blocks,
        "rewritten_blocks": result.rewritten_blocks,
    }
