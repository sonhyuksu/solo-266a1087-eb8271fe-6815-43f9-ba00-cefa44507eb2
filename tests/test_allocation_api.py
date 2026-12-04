"""API-level tests for POST /blocks/allocate."""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLUME_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("VOLUME_BLOCKS", "32")
    import importlib

    import app.main as main

    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def block(seed: int) -> bytes:
    return bytes([seed]) * 4096


def test_allocate_happy_path_returns_starts_and_longest_hole(client):
    r = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 2, "range_start": 0, "range_end": 16,
                 "alignment": 4},
                {"count": 3, "range_start": 16, "range_end": 32,
                 "alignment": 8},
            ]
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["allocated_blocks"] == 5
    assert body["longest_hole_blocks"] == 14  # LBA 2..15
    starts = [s["start"] for s in body["segments"]]
    assert starts == [0, 16]
    # chosen blocks are now allocated and hold all-zero payloads
    for lba in (0, 1, 16, 17, 18):
        assert client.get(f"/blocks/{lba}").content == b"\x00" * 4096
    # range query sees the complete post-allocation state
    info = client.get("/ranges", params={"start": 0, "count": 32}).json()
    assert info["allocated_blocks"] == [0, 1, 16, 17, 18]


def test_allocate_three_segments_are_disjoint_and_aligned(client):
    r = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 1, "range_start": 0, "range_end": 32,
                 "alignment": 8},
                {"count": 1, "range_start": 0, "range_end": 32,
                 "alignment": 8},
                {"count": 1, "range_start": 0, "range_end": 32,
                 "alignment": 8},
            ]
        },
    )
    assert r.status_code == 200
    runs = [
        set(range(s["start"], s["start"] + s["count"]))
        for s in r.json()["segments"]
    ]
    assert runs[0].isdisjoint(runs[1])
    assert runs[1].isdisjoint(runs[2])
    assert all(s["start"] % 8 == 0 for s in r.json()["segments"])


def test_allocate_respects_existing_allocated_zero_blocks(client):
    # an all-zero written block is occupied and must not be reused
    assert client.put("/blocks/4", content=b"\x00" * 4096).status_code == 200
    r = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 4, "range_start": 0, "range_end": 8,
                 "alignment": 4}
            ]
        },
    )
    # start 0 fits (0..3); the zero block at 4 is untouched
    assert r.status_code == 200
    assert r.json()["segments"][0]["start"] == 0
    info = client.get("/ranges", params={"start": 0, "count": 8}).json()
    assert info["allocated_blocks"] == [0, 1, 2, 3, 4]


def test_allocate_no_solution_returns_409_and_allocates_nothing(client):
    # fill half the volume, then ask for more contiguous blocks than any hole
    for lba in range(0, 16):
        client.put(f"/blocks/{lba}", content=block(1))
    r = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 20, "range_start": 0, "range_end": 32,
                 "alignment": 1}
            ]
        },
    )
    assert r.status_code == 409
    body = r.json()
    assert "cannot be placed" in body["error"]
    assert body["detail"]["segments"][0]["count"] == 20
    # nothing was allocated by the failed batch
    stats = client.get("/volume/stats").json()
    assert stats["allocated_blocks"] == 16


def test_allocate_greedy_miss_layout_succeeds(client):
    # greedy first-fit would place segment 0 at LBA 0 and starve segment 1;
    # the backtracking planner must instead pick 4 for segment 0
    r = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 2, "range_start": 0, "range_end": 8,
                 "alignment": 4},
                {"count": 4, "range_start": 0, "range_end": 5,
                 "alignment": 4},
            ]
        },
    )
    assert r.status_code == 200
    starts = {s["index"]: s["start"] for s in r.json()["segments"]}
    assert starts == {0: 4, 1: 0}


def test_allocate_validation_errors(client):
    # more than three segments
    too_many = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 1, "range_start": 0, "range_end": 32,
                 "alignment": 1}
                for _ in range(4)
            ]
        },
    )
    assert too_many.status_code == 422

    # empty segment list
    assert client.post("/blocks/allocate", json={"segments": []}).status_code == 422

    # non-positive count / alignment rejected by pydantic
    bad_fields = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 0, "range_start": 0, "range_end": 4,
                 "alignment": 1}
            ]
        },
    )
    assert bad_fields.status_code == 422

    # window outside the volume -> storage-level 422
    out_of_volume = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 1, "range_start": 0, "range_end": 33,
                 "alignment": 1}
            ]
        },
    )
    assert out_of_volume.status_code == 422
    assert "volume" in out_of_volume.json()["error"]

    # no aligned run fits inside the window -> 422, nothing allocated
    no_aligned = client.post(
        "/blocks/allocate",
        json={
            "segments": [
                {"count": 3, "range_start": 0, "range_end": 2,
                 "alignment": 4}
            ]
        },
    )
    assert no_aligned.status_code == 422
    assert client.get("/volume/stats").json()["allocated_blocks"] == 0
