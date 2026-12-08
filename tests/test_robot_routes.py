"""HTTP-level checks for the robot admin routes in ``release/robots.py``.

* ``GET /api/robots/canvases`` round-trips what ``POST /api/robots/canvases``
  accepted (placement settings, buffer, markers, regions), and
* a drawing a robot is handed through ``POST /api/robots/checkin`` shows up in
  that canvas's ``drawings`` and lowers its region's free fraction.

Only the robot router is mounted, so no S3 or OpenAI credentials are needed.

Run with ``python tests/test_robot_routes.py`` or under pytest.
"""

from __future__ import annotations

import glob
import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault("ADMIN_TOKEN", "test")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from release import robots  # noqa: E402

VEC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectorizations")
ADMIN = {"X-Admin-Token": os.environ["ADMIN_TOKEN"]}
CANVAS_ID = "routes-test"
BOT = "routes-bot"


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(robots.router)
    return TestClient(app)


def _a_vectorization() -> list[dict]:
    files = sorted(glob.glob(os.path.join(VEC_DIR, "*.json")))
    assert files, f"no vectorizations in {VEC_DIR}"
    with open(files[0]) as fh:
        return json.load(fh)


def _canvas_body() -> dict:
    return {
        "id": CANVAS_ID,
        "width": 2000.0,
        "height": 2000.0,
        "general_buffer": 12.0,
        "markers": [{"id": 7, "position": {"x": 0.0, "y": 0.0}, "sizeMm": 80.0}],
        "regions": [
            {
                "id": "r",
                "x": 0.0,
                "y": 0.0,
                "width": 2000.0,
                "height": 2000.0,
                "robot": BOT,
                "color": "#123456",
            }
        ],
        "placement": {
            "cellMm": 4.0,
            "penMm": 3.0,
            "clearanceMm": 6.0,
            "searchStepCells": 3,
            "angleStepDeg": 30.0,
            "strategy": "origin",
            "targetFootprintMm": 180.0,
            "minFootprintScale": 0.5,
        },
        "drawings": [],
    }


def _get_canvas(client: TestClient) -> dict:
    resp = client.get("/api/robots/canvases", headers=ADMIN)
    assert resp.status_code == 200, resp.text
    matches = [c for c in resp.json()["canvases"] if c["id"] == CANVAS_ID]
    assert len(matches) == 1, f"canvas {CANVAS_ID!r} missing from GET"
    return matches[0]


def test_canvas_config_round_trips() -> None:
    client = _client()
    body = _canvas_body()
    assert (
        client.post("/api/robots/canvases", json=body, headers=ADMIN).status_code == 200
    )

    got = _get_canvas(client)
    assert got["placement"] == body["placement"]
    assert got["general_buffer"] == body["general_buffer"]
    assert [(m["id"], m["position"], m["sizeMm"]) for m in got["markers"]] == [
        (7, {"x": 0.0, "y": 0.0}, 80.0)
    ]
    assert [(r["id"], r["robot"], r["color"]) for r in got["regions"]] == [
        ("r", BOT, "#123456")
    ]
    assert got["drawings"] == []
    assert got["freeFractionByRegion"] == {"r": 1.0}


def test_handed_out_drawing_appears_on_canvas() -> None:
    client = _client()
    assert (
        client.post(
            "/api/robots/canvases", json=_canvas_body(), headers=ADMIN
        ).status_code
        == 200
    )
    client.delete("/api/robots/jobs", headers=ADMIN)  # start from an empty queue

    job = client.post(
        "/api/robots/jobs", json={"commands": _a_vectorization()}, headers=ADMIN
    )
    assert job.status_code == 200, job.text
    job_id = job.json()["jobId"]

    resp = client.post(
        "/api/robots/checkin",
        json={"name": BOT, "status": "ready", "pose": {"x": 0.0, "y": 0.0}},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["action"] == "draw", resp.json()
    assert resp.json()["jobId"] == job_id

    got = _get_canvas(client)
    assert [d["job_id"] for d in got["drawings"]] == [job_id]
    assert got["drawings"][0]["robot_name"] == BOT
    assert 0.0 < got["freeFractionByRegion"]["r"] < 1.0

    # Clearing the canvas empties the record the GET reads from.
    cleared = client.delete(f"/api/robots/canvases/{CANVAS_ID}/drawings", headers=ADMIN)
    assert cleared.json() == {"cleared": 1}
    assert _get_canvas(client)["drawings"] == []


def test_canvases_requires_admin() -> None:
    assert _client().get("/api/robots/canvases").status_code == 401


if __name__ == "__main__":
    test_canvas_config_round_trips()
    test_handed_out_drawing_appears_on_canvas()
    test_canvases_requires_admin()
    print("robot route checks passed")
