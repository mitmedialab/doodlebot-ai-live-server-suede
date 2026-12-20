"""Checks for ``POST /api/robots/progress``, the robot's report of which command it
is on, and for the per-command geometry that report is drawn with.

Run with ``python tests/test_draw_progress.py`` or under pytest.
"""

from __future__ import annotations

import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

os.environ.setdefault("ADMIN_TOKEN", "test")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from release import canvas, robots  # noqa: E402
from release.commands import ArcCommand, LineCommand, SpinCommand  # noqa: E402
from release.coordinator import coordinator  # noqa: E402

ADMIN = {"X-Admin-Token": os.environ["ADMIN_TOKEN"]}
BOT = "progress-bot"


def _handed_out_job(client: TestClient, commands: list[dict]) -> tuple[str, list]:
    """Queue ``commands`` on a fresh canvas and have the robot collect them."""
    region = {"id": "r", "x": 0, "y": 0, "width": 2000, "height": 2000, "robot": BOT}
    client.delete("/api/robots/jobs", headers=ADMIN)
    client.post(
        "/api/robots/canvases",
        json={
            "id": "progress-test",
            "width": 2000,
            "height": 2000,
            "regions": [region],
        },
        headers=ADMIN,
    )
    client.post("/api/robots/jobs", json={"commands": commands}, headers=ADMIN)
    reply = client.post(
        "/api/robots/checkin",
        json={"name": BOT, "status": "ready", "pose": {"x": 0, "y": 0}},
    ).json()
    assert reply["action"] == "draw", reply
    return reply["jobId"], reply["commands"]


def test_segments_line_up_with_commands() -> None:
    commands = [
        LineCommand(distance=10, penDown=True),
        SpinCommand(degrees=90),
        LineCommand(distance=5, penDown=False),
        LineCommand(distance=10, penDown=True),
        ArcCommand(radius=10, degrees=-90),
    ]
    segments = canvas.commands_to_segments(commands)
    assert [len(s) > 1 for s in segments] == [True, False, False, True, True]
    # Same ink as the strokes used for placement, only split per command.
    joined = [p for s in segments for p in s]
    for stroke in canvas.commands_to_strokes(commands):
        for x, y in stroke:
            assert any(abs(x - a) < 1e-6 and abs(y - b) < 1e-6 for a, b in joined)


def test_progress_reports() -> None:
    app = FastAPI()
    app.include_router(robots.router)
    client = TestClient(app)
    lead_in = {"kind": "line", "distance": 20, "penDown": False}
    ink = {"kind": "line", "distance": 100, "penDown": True}
    job_id, commands = _handed_out_job(
        client, [lead_in, ink, {"kind": "spin", "degrees": 90}, ink]
    )

    heard = []
    listener = lambda p, first: heard.append((p.completed, first))  # noqa: E731
    coordinator.progress_listeners.append(listener)

    def report(index: int, name: str = BOT, job: str = job_id) -> int:
        return client.post(
            "/api/robots/progress",
            json={"name": name, "jobId": job, "commandIndex": index},
        ).status_code

    try:
        assert coordinator.drawing_progress(job_id) is None, "nothing reported yet"
        assert report(0) == 204
        assert report(2) == 204  # skipping is fine: the robot sends only the newest
        assert report(1) == 204  # late, so ignored
        assert report(2) == 204  # repeated, so ignored
        assert report(99) == 204  # clamped to the end
        assert heard == [(0, True), (2, False), (3, False)]

        assert report(0, name="someone-else") == 404
        assert report(0, job="no-such-job") == 404
        assert report(-1) == 422
        assert len(heard) == 3
    finally:
        coordinator.progress_listeners.remove(listener)

    # The robot's indexes count the commands it was sent, lead-in already removed.
    progress = coordinator.drawing_progress(job_id)
    assert progress is not None
    assert len(progress.segments) == len(commands) == 3


if __name__ == "__main__":
    test_segments_line_up_with_commands()
    test_progress_reports()
    print("draw progress checks passed")
