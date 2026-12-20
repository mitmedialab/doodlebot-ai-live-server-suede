"""End-to-end tests for the sketch flow's admin-approval workflow.

Exercises the whole *local* pipeline with only the OpenAI combine call stubbed:

  submit -> (admin approves sketch) -> group into a trio -> combine (stub) ->
  real vectorize -> (admin approves / simplifies / rejects vectorization) ->
  real robot dispatch -> complete.

Everything that isn't the OpenAI network hop runs for real: the FastAPI routes
(driven over HTTP via TestClient, including the admin SSE feed), the manager's
state machine + on-disk persistence, the arc/line vectorizer, and the robot
coordinator's placement + assignment.

The properties under test:

  * a submitted sketch reveals *nothing* to its client (not even a status) until
    an admin rules on it, and the admin is notified it's waiting;
  * an admin verdict flows to the client as the ``status`` field — "approved"
    moves it into grouping, "innapropriate"/"complex" is terminal;
  * a combined trio's vectorization is likewise withheld from every client until
    an admin approves it, and the admin sees the raw commands;
  * the admin may approve as-is, approve a simplified command set (which becomes
    the served SVG + the dispatched drawing), or reject (regenerating a fresh
    candidate);
  * only after vectorization approval does the drawing reach the robot pool and
    the clients advance to "complete".

Run with ``python tests/test_sketch_flow.py`` or under pytest.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import sys
import time

# --- environment + storage stub (must be set BEFORE importing release.sketches) ---
#
# release.sketches builds its module-level ``manager`` (and release.storage its S3
# client) at import time, and Manager.__init__ enumerates S3. So we configure
# the env and swap in an in-memory storage before the first import of release.sketches.

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_SCRATCH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "output", "sketch_flow"
)
os.environ.setdefault("S3_BUCKET", "test-bucket")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["DATA_DIR"] = _SCRATCH
# Assign fast so a mis-armed robot fails the test quickly instead of hanging.
os.environ["ROBOT_ASSIGN_TIMEOUT"] = "4"
os.environ["ROBOT_POLL_INTERVAL"] = "0.05"

# Start from a clean slate so persisted sketch metas from a prior run don't
# dedup-suppress this run's submissions (store_sketch is idempotent by content).
shutil.rmtree(_SCRATCH, ignore_errors=True)

_EXT_BY_CT = {"image/png": ".png", "image/svg+xml": ".svg", "image/jpeg": ".jpg"}


class FakeStorage:
    """In-memory stand-in for release.storage.S3Storage — same surface the sketch-flow
    Manager touches, but blobs live in a dict instead of S3."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.combined: dict[str, bytes] = {}

    @staticmethod
    def resource_key(resource_id: str, content_type: str) -> str:
        return f"resources/{resource_id}{_EXT_BY_CT.get(content_type, '.bin')}"

    def put_resource(self, body: bytes, content_type: str) -> str:
        resource_id = hashlib.sha256(body).hexdigest()
        self.blobs[self.resource_key(resource_id, content_type)] = body
        return resource_id

    def put_resource_at(self, resource_id: str, body: bytes, content_type: str) -> None:
        self.blobs[self.resource_key(resource_id, content_type)] = body

    def put_combined_debug(self, png_bytes: bytes, name: str) -> None:
        self.combined[name] = png_bytes

    def read(self, key: str) -> bytes:
        return self.blobs[key]

    def presigned_url(self, key: str, expires: int = 3600) -> str:
        return f"https://fake-s3.local/{key}?exp={expires}"

    def list_resources(self) -> dict:
        return {}


import release.storage as storage_mod  # noqa: E402

_FAKE_STORAGE = FakeStorage()
storage_mod.storage = _FAKE_STORAGE

import release.sketches as sketches  # noqa: E402

# Tunables are bound by name into the module that uses them (`from .config
# import X`), so a test that changes one must change it on that module, not on
# release.config.
import release.config as config  # noqa: E402
import release.drawing as drawing  # noqa: E402
import release.manager as manager_mod  # noqa: E402
import release.pipeline as pipeline  # noqa: E402
import release.resources as resources  # noqa: E402
import release.retry as retry  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from release.robot_models import CanvasConfig, CheckIn, PlacementSettings, RegionConfig  # noqa: E402
from release.commands import Pose  # noqa: E402
from release.coordinator import coordinator  # noqa: E402

# release.storage.storage was swapped for the fake above, before release.sketches
# was imported, so every sketch-flow module's `storage` handle already points at the stub.
assert resources.storage is _FAKE_STORAGE and pipeline.storage is _FAKE_STORAGE
# Shorten the SSE heartbeat so admin-feed reads never stall for the full 15s.
sketches.HEARTBEAT = 0.5

TOKEN = os.environ["ADMIN_TOKEN"]

# All sketch submissions in these tests ride this session; activate it up front so
# the session gate accepts them (the gate is exercised directly in its own tests).
SESSION = "test-session-abc"
sketches.manager.set_active_sessions([SESSION])


# --- OpenAI combine stub ---------------------------------------------------


def _combined_png_b64(variant: int) -> str:
    """A deterministic 'combined' drawing the real vectorizer can bite into. Two
    visibly different variants so the two combine runs yield distinct options."""
    img = Image.new("RGB", (512, 512), "white")
    draw = ImageDraw.Draw(img)
    if variant == 0:
        draw.line([(60, 60), (440, 120)], fill="black", width=4)
        draw.arc([90, 150, 400, 430], start=20, end=210, fill="black", width=4)
        draw.rectangle([180, 300, 360, 460], outline="black", width=4)
    else:
        draw.ellipse([80, 80, 420, 420], outline="black", width=4)
        draw.line([(120, 400), (400, 120)], fill="black", width=4)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


_STUB_VARIANTS = [_combined_png_b64(0), _combined_png_b64(1)]

# GPT Image 1 is non-deterministic, so the two combine runs per trio return
# different drawings. Emulate that: hand out alternating variants, serialized so
# the two concurrent calls of a trio always pick *different* variants. The stub
# also records call count (to assert two combines ran per trio) and tracks peak
# concurrency (to assert the in-flight gate bounds it) — it sleeps briefly so
# concurrent calls genuinely overlap for that measurement.
_COMBINE_LOCK = __import__("threading").Lock()
_COMBINE_CALLS: list[int] = []
_INFLIGHT = 0
_PEAK_INFLIGHT = 0
_STUB_SLEEP = 0.1


def _fake_openai_s3(model_id, images, prompt):  # noqa: ANN001
    global _INFLIGHT, _PEAK_INFLIGHT
    assert 2 <= len(images) <= 4, "combine should receive the trio's bytes"
    with _COMBINE_LOCK:
        index = len(_COMBINE_CALLS)
        _COMBINE_CALLS.append(index)
        _INFLIGHT += 1
        _PEAK_INFLIGHT = max(_PEAK_INFLIGHT, _INFLIGHT)
    try:
        time.sleep(_STUB_SLEEP)
        return _STUB_VARIANTS[index % len(_STUB_VARIANTS)]
    finally:
        with _COMBINE_LOCK:
            _INFLIGHT -= 1


pipeline.Combine.openai_s3 = staticmethod(_fake_openai_s3)


# --- helpers ---------------------------------------------------------------


def _sketch_data_url(seed: int) -> str:
    """A distinct PNG per seed (distinct bytes -> distinct sha256 sketch id)."""
    img = Image.new("RGB", (128, 128), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([10 + seed, 10, 60 + seed, 60], outline="black", width=3)
    draw.line([(0, seed % 100), (127, 127)], fill="black", width=2)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _wait_until(predicate, timeout: float = 20.0, interval: float = 0.05):
    """Poll ``predicate`` (which the loop-thread background tasks make true).

    Generous default: the combine path runs the real (CPU-bound) vectorizer, and
    its first invocation in a fresh process pays a cold-start cost — a successful
    wait still returns the instant the predicate holds, so only genuine failures
    pay the full timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


def _events(sketch_id: str) -> list[dict]:
    return [
        e.model_dump(exclude_none=True)
        for e in sketches.manager.sketches[sketch_id].events
    ]


def _has_field(sketch_id: str, field: str) -> bool:
    return any(field in e for e in _events(sketch_id))


def _drain_admin_backlog() -> list[dict]:
    """Snapshot what a freshly-connecting admin would be replayed on the SSE feed.

    Exercises Manager.subscribe_admin (the exact backlog the /admin/events route
    pre-loads) and drains it synchronously. We read the SSE *content* this way
    rather than over HTTP because this Starlette/httpx TestClient build deadlocks
    on reading a streaming StreamingResponse; the route's auth + wiring is covered
    separately (see the 401 checks). Call at a quiescent point so no concurrent
    background _notify_admin races the drain (asyncio.Queue isn't thread-safe)."""
    import asyncio

    queue = sketches.manager.subscribe_admin()
    out: list[dict] = []
    try:
        while True:
            try:
                out.append(json.loads(queue.get_nowait()))
            except asyncio.QueueEmpty:
                break
    finally:
        sketches.manager.unsubscribe_admin(queue)
    return out


def _drain_all_feed() -> list[dict]:
    """Snapshot what a freshly-connecting gallery client is replayed on /events/all.

    Exercises Manager.subscribe_all (the exact history the /events/all route
    pre-loads) and drains it synchronously — same rationale as _drain_admin_backlog:
    this TestClient build deadlocks reading a streaming StreamingResponse, so we
    read the SSE *content* off the queue instead. Call at a quiescent point so no
    background _emit races the drain (asyncio.Queue isn't thread-safe)."""
    import asyncio

    queue = sketches.manager.subscribe_all()
    out: list[dict] = []
    try:
        while True:
            try:
                out.append(json.loads(queue.get_nowait()))
            except asyncio.QueueEmpty:
                break
    finally:
        sketches.manager.unsubscribe_all(queue)
    return out


def _drain_queue(queue) -> list[dict]:  # noqa: ANN001
    """Drain whatever a live subscriber's queue holds right now, decoded."""
    import asyncio

    out: list[dict] = []
    while True:
        try:
            out.append(json.loads(queue.get_nowait()))
        except asyncio.QueueEmpty:
            break
    return out


def _arm_robot(name: str, color: str) -> None:
    """Give ``name`` sole ownership of a big empty region and check it in ready,
    so the next enqueued drawing stages onto it immediately."""
    coordinator.set_canvas(
        CanvasConfig(
            id="main",
            width=2000.0,
            height=2000.0,
            regions=[
                RegionConfig(
                    id="r",
                    x=0.0,
                    y=0.0,
                    width=2000.0,
                    height=2000.0,
                    robot=name,
                    color=color,
                )
            ],
            placement=PlacementSettings(strategy="origin", targetFootprintMm=200.0),
            drawings=[],
        )
    )
    coordinator.check_in(
        CheckIn.Request(name=name, status="ready", pose=Pose(x=0.0, y=0.0))
    )


def _new_client(client: TestClient) -> str:
    resp = client.get("/client")
    assert resp.status_code == 200
    return resp.json()["client"]


def _submit(
    client: TestClient, client_id: str, seed: int, session: str = SESSION
) -> str:
    resp = client.post(
        "/sketch",
        json={
            "client": client_id,
            "session": session,
            "sketch": _sketch_data_url(seed),
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body.get("status") is None, f"unexpected rejection: {body}"
    return body["sketch"]


def _resolve_sketch(client: TestClient, sketch_id: str, status: str) -> None:
    resp = client.post(
        "/admin/sketch",
        params={"token": TOKEN},
        json={"sketch_id": sketch_id, "status": status},
    )
    assert resp.status_code == 200, resp.text


def _approve_sketch(client: TestClient, sketch_id: str) -> None:
    _resolve_sketch(client, sketch_id, "approved")


def _make_trio(client: TestClient, seeds: list[int]) -> list[str]:
    """Submit + admin-approve three sketches (distinct clients) so they group."""
    ids = [_submit(client, _new_client(client), seed) for seed in seeds]
    for sid in ids:
        _approve_sketch(client, sid)
    return ids


def _pending_vec_for(trio_ids: list[str]):
    trio_set = set(trio_ids)
    for pending in list(sketches.manager.pending_vectorizations.values()):
        if set(pending.trio_ids) == trio_set:
            return pending
    return None


# --- scenarios -------------------------------------------------------------


def test_sketch_gated_until_admin_and_rejection(client: TestClient) -> None:
    client_id = _new_client(client)
    sketch_id = _submit(client, client_id, seed=1)

    # Nothing has flowed to the client but the creation event — no status yet —
    # and it carries the session the sketch was submitted under.
    sketch = sketches.manager.sketches[sketch_id]
    assert sketch.state == "approval-pending"
    assert sketch.session == SESSION
    assert _events(sketch_id) == [{"sketch": sketch_id, "session": SESSION}]
    assert not _has_field(sketch_id, "status")
    assert sketch_id in sketches.manager.pending_sketches

    # A connecting admin is told this sketch is waiting, with the submitter's
    # stats — a first-time submitter: one pending (this sketch), nothing else.
    backlog = _drain_admin_backlog()
    event = next(
        e for e in backlog if e.get("type") == "sketch" and e["sketch_id"] == sketch_id
    )
    assert event["submitter"] == {
        "submitted": 1,
        "pending": 1,
        "approved": 0,
        "rejected_complex": 0,
        "rejected_innapropriate": 0,
    }

    # Both admin endpoints are gated.
    assert client.get("/admin/events").status_code == 401
    unauth = client.post(
        "/admin/sketch", json={"sketch_id": sketch_id, "status": "approved"}
    )
    assert unauth.status_code == 401

    # Reject it as inappropriate -> terminal, and the client learns why.
    resp = client.post(
        "/admin/sketch",
        params={"token": TOKEN},
        json={"sketch_id": sketch_id, "status": "innapropriate"},
    )
    assert resp.status_code == 200, resp.text
    assert sketch_id not in sketches.manager.pending_sketches
    assert _events(sketch_id)[-1] == {
        "sketch": sketch_id,
        "session": SESSION,
        "status": "innapropriate",
    }
    assert (
        sketches.manager.sketches[sketch_id].state == "approval-pending"
    )  # never grouped

    # A second admin resolving the already-resolved sketch (even with a different
    # verdict) is an idempotent no-op: 200, and the first verdict/state stands.
    events_before = _events(sketch_id)
    again = client.post(
        "/admin/sketch",
        params={"token": TOKEN},
        json={"sketch_id": sketch_id, "status": "approved"},
    )
    assert again.status_code == 200, again.text
    assert (
        sketches.manager.sketches[sketch_id].verdict == "innapropriate"
    )  # first write wins
    assert sketches.manager.sketches[sketch_id].state == "approval-pending"
    assert _events(sketch_id) == events_before  # no new status emitted

    # A genuinely unknown sketch id still 404s (catches typos/bugs).
    unknown = client.post(
        "/admin/sketch",
        params={"token": TOKEN},
        json={"sketch_id": "deadbeef" * 8, "status": "approved"},
    )
    assert unknown.status_code == 404


def test_two_options_offered_then_chosen_to_robot(client: TestClient) -> None:
    calls_before = len(_COMBINE_CALLS)
    trio = _make_trio(client, seeds=[11, 12, 13])

    # Each got its "approved" status; the trio is combining once full — but NO
    # vectorization has reached any client yet (it's gated on the admin's choice).
    for sid in trio:
        assert any(e.get("status") == "approved" for e in _events(sid))
    assert _wait_until(
        lambda: all(sketches.manager.sketches[s].state == "combining" for s in trio)
    )

    pending = _wait_until(lambda: _pending_vec_for(trio))
    assert pending is not None, "combine never produced vectorization options"
    # Exactly two combines ran for this trio, yielding two distinct option sets.
    assert len(_COMBINE_CALLS) - calls_before == 2, "should combine twice per trio"
    assert len(pending.command_options) == 2
    assert all(opt for opt in pending.command_options), "both options non-empty"
    dumped = [[c.model_dump() for c in opt] for opt in pending.command_options]
    assert dumped[0] != dumped[1], "the two options should differ"
    for sid in trio:
        assert not _has_field(sid, "vectorization"), "leaked vectorization pre-choice"

    # A fresh admin connection replays the pending vectorization with the source
    # trio and both command options.
    backlog = _drain_admin_backlog()
    vec = next(
        e
        for e in backlog
        if e.get("type") == "vectorization" and e["vectorization_id"] == pending.id
    )
    assert list(vec["source_trio"]) == trio, "admin must see the source sketch ids"
    assert len(vec["command_options"]) == 2
    assert all(vec["command_options"]), "both option command lists ride along"

    # The admin picks option 0 verbatim; a robot is armed to claim the drawing.
    chosen = vec["command_options"][0]
    _arm_robot("bot-choose", "#112233")
    resp = client.post(
        "/admin/vectorization",
        params={"token": TOKEN},
        json={"vectorization_id": pending.id, "commands": chosen},
    )
    assert resp.status_code == 200, resp.text

    # Every member reveals the vectorization, then completes on the real bot.
    assert _wait_until(
        lambda: all(sketches.manager.sketches[s].state == "complete" for s in trio)
    )
    for sid in trio:
        events = _events(sid)
        assert any(e.get("vectorization") == pending.id for e in events)
        robot_event = next(e for e in events if "robot" in e)
        assert robot_event["robot"] == "bot-choose"
        assert robot_event.get("color") == "#112233"
        # The session sticks with the sketch across every event of its lifecycle.
        assert all(e.get("session") == SESSION for e in events)

    # The served SVG (registered under the stable locator id) is a render of the
    # chosen option.
    assert sketches.manager.catalogue.has(pending.id)
    redirect = client.get(f"/resource/{pending.id}", follow_redirects=False)
    assert redirect.status_code == 307
    stored = _FAKE_STORAGE.blobs[FakeStorage.resource_key(pending.id, "image/svg+xml")]
    from release.commands import parse_commands  # local import: typed models

    assert stored.decode("utf-8") == drawing._render_commands_svg(
        parse_commands(chosen)
    )


def test_owners_watch_the_robot_draw(client: TestClient) -> None:
    trio = _make_trio(client, seeds=[14, 15, 16])
    pending = _wait_until(lambda: _pending_vec_for(trio))
    assert pending is not None
    _arm_robot("bot-live", "#336699")
    client.post(
        "/admin/vectorization",
        params={"token": TOKEN},
        json={
            "vectorization_id": pending.id,
            "commands": [c.model_dump() for c in pending.command_options[0]],
        },
    )
    manager = sketches.manager
    assert _wait_until(
        lambda: all(manager.sketches[s].state == "complete" for s in trio)
    )
    job = coordinator.check_in(
        CheckIn.Request(name="bot-live", status="ready", pose=Pose(x=0.0, y=0.0))
    )
    assert job.action == "draw"

    owner = manager.sketches[trio[0]].client_id
    queue = manager.subscribe(owner)
    assert not any("drawing" in e for e in _drain_queue(queue)), "robot hasn't begun"
    logged = {s: len(_events(s)) for s in trio}
    gallery = len(manager.all_feed.history)

    assert coordinator.report_progress("bot-live", job.jobId, 0)
    assert coordinator.report_progress("bot-live", job.jobId, 1)
    frames = [e for e in _drain_queue(queue) if e["sketch"] == trio[0]]
    assert [e["drawing"]["completed"] for e in frames] == [0, 1]
    assert all(e["drawing"]["color"] == "#336699" for e in frames)
    # The geometry comes once, with an entry for every command the robot was sent.
    assert len(frames[0]["drawing"]["segments"]) == len(job.commands)
    assert "segments" not in frames[1]["drawing"]

    # Opening the page part-way through gets the geometry and the current position.
    late = manager.subscribe(owner)
    replayed = [
        e for e in _drain_queue(late) if e["sketch"] == trio[0] and "drawing" in e
    ]
    assert [e["drawing"]["completed"] for e in replayed] == [1]
    assert len(replayed[0]["drawing"]["segments"]) == len(job.commands)

    # None of it was logged or shown in the gallery.
    assert {s: len(_events(s)) for s in trio} == logged
    assert len(manager.all_feed.history) == gallery
    manager.unsubscribe(owner, queue)
    manager.unsubscribe(owner, late)


def test_admin_trims_chosen_option(client: TestClient) -> None:
    trio = _make_trio(client, seeds=[21, 22, 23])
    pending = _wait_until(lambda: _pending_vec_for(trio))
    assert pending is not None

    # The admin picks an option but trims it (a filtered/edited command list). The
    # edited list — not either raw option — becomes the served SVG + the drawing.
    trimmed = [
        {"kind": "line", "distance": 120.0, "penDown": True},
        {"kind": "spin", "degrees": 90.0},
        {"kind": "line", "distance": 120.0, "penDown": True},
        {"kind": "spin", "degrees": 90.0},
        {"kind": "line", "distance": 120.0, "penDown": True},
        {"kind": "spin", "degrees": 90.0},
        {"kind": "line", "distance": 120.0, "penDown": True},
    ]

    _arm_robot("bot-trim", "#445566")
    resp = client.post(
        "/admin/vectorization",
        params={"token": TOKEN},
        json={"vectorization_id": pending.id, "commands": trimmed},
    )
    assert resp.status_code == 200, resp.text

    assert _wait_until(
        lambda: all(sketches.manager.sketches[s].state == "complete" for s in trio)
    )

    # The stored SVG matches the admin's trimmed list, not either offered option.
    stored = _FAKE_STORAGE.blobs[FakeStorage.resource_key(pending.id, "image/svg+xml")]
    from release.commands import parse_commands  # local import: typed models

    assert stored.decode("utf-8") == drawing._render_commands_svg(
        parse_commands(trimmed)
    )
    for option in pending.command_options:
        assert stored.decode("utf-8") != drawing._render_commands_svg(option)

    # A second admin resolving the same vectorization — even with different
    # commands — is an idempotent no-op: 200, and the first choice's SVG stands.
    other_commands = [{"kind": "arc", "radius": 50.0, "degrees": 180.0}]
    again = client.post(
        "/admin/vectorization",
        params={"token": TOKEN},
        json={"vectorization_id": pending.id, "commands": other_commands},
    )
    assert again.status_code == 200, again.text
    still = _FAKE_STORAGE.blobs[FakeStorage.resource_key(pending.id, "image/svg+xml")]
    assert still == stored, "second resolve must not overwrite the first choice"

    # A genuinely unknown vectorization id still 404s.
    unknown = client.post(
        "/admin/vectorization",
        params={"token": TOKEN},
        json={"vectorization_id": "deadbeef" * 8, "commands": other_commands},
    )
    assert unknown.status_code == 404


def test_combine_concurrency_is_bounded(client: TestClient) -> None:
    global _PEAK_INFLIGHT

    # Rebuild the gate with a limit of 1 so even a single trio's two option-
    # combines (launched together via asyncio.gather) must run one at a time.
    pipeline.MAX_CONCURRENT_COMBINES = 1
    pipeline._gate_sem = None
    pipeline._gate_loop = None
    _PEAK_INFLIGHT = 0

    trio = _make_trio(client, seeds=[41, 42, 43])
    pending = _wait_until(lambda: _pending_vec_for(trio), timeout=10.0)
    assert pending is not None
    assert len(pending.command_options) == 2  # both combines still ran

    # Without the gate the two concurrent combine calls would overlap (peak 2);
    # the gate of 1 serializes them.
    assert _PEAK_INFLIGHT == 1, f"gate breached: {_PEAK_INFLIGHT} combines in flight"

    # Restore the default for any later work in this process.
    pipeline.MAX_CONCURRENT_COMBINES = 5
    pipeline._gate_sem = None
    pipeline._gate_loop = None


class _FakeRateLimit(Exception):
    """Stand-in for openai.RateLimitError — _is_retryable keys off status_code."""

    status_code = 429


def test_combine_retries_on_rate_limit(client: TestClient) -> None:
    # Wrap the combine stub so the first call 429s once, then delegates normally.
    base_stub = pipeline.Combine.openai_s3
    budget = {"raises": 1}
    lock = __import__("threading").Lock()

    def flaky(model_id, images, prompt):  # noqa: ANN001
        with lock:
            if budget["raises"] > 0:
                budget["raises"] -= 1
                raise _FakeRateLimit("rate limited")
        return base_stub(model_id, images, prompt)

    pipeline.Combine.openai_s3 = staticmethod(flaky)
    retry.COMBINE_BACKOFF_BASE, retry.COMBINE_BACKOFF_MAX = (
        0.01,
        0.02,
    )  # keep the test fast
    try:
        trio = _make_trio(client, seeds=[61, 62, 63])
        pending = _wait_until(lambda: _pending_vec_for(trio), timeout=10.0)
        # The 429 was consumed (fired), and the retry recovered — both options
        # still arrived, so the rate limit didn't lose the trio.
        assert budget["raises"] == 0, "the injected 429 never fired"
        assert pending is not None, "retry-with-backoff failed to recover the combine"
        assert len(pending.command_options) == 2
    finally:
        pipeline.Combine.openai_s3 = staticmethod(base_stub)
        retry.COMBINE_BACKOFF_BASE, retry.COMBINE_BACKOFF_MAX = 1.0, 30.0


def test_sketch_payload_carries_submitter_stats(client: TestClient) -> None:
    # One client with a mixed history: 1 approved, 1 complex-reject, 1
    # innapropriate-reject, then 2 still pending.
    heavy = _new_client(client)
    approved = _submit(client, heavy, seed=71)
    _resolve_sketch(client, approved, "approved")
    too_complex = _submit(client, heavy, seed=72)
    _resolve_sketch(client, too_complex, "complex")
    unsafe = _submit(client, heavy, seed=73)
    _resolve_sketch(client, unsafe, "innapropriate")
    pending_d = _submit(client, heavy, seed=74)
    pending_e = _submit(client, heavy, seed=75)

    # A different, first-time client with a single pending sketch.
    newcomer = _new_client(client)
    first = _submit(client, newcomer, seed=76)

    events = {
        e["sketch_id"]: e for e in _drain_admin_backlog() if e.get("type") == "sketch"
    }

    # Both of the heavy client's pending sketches carry the same full snapshot,
    # baked in at send time: 5 submitted, 2 pending, and one of each resolved kind.
    expected_heavy = {
        "submitted": 5,
        "pending": 2,
        "approved": 1,
        "rejected_complex": 1,
        "rejected_innapropriate": 1,
    }
    assert events[pending_d]["submitter"] == expected_heavy
    assert events[pending_e]["submitter"] == expected_heavy

    # The newcomer reads as an honest first attempt: prioritize this one.
    assert events[first]["submitter"] == {
        "submitted": 1,
        "pending": 1,
        "approved": 0,
        "rejected_complex": 0,
        "rejected_innapropriate": 0,
    }


def test_inactive_session_rejected(client: TestClient) -> None:
    client_id = _new_client(client)
    data_url = _sketch_data_url(seed=91)

    for bad in ("not-a-real-session", ""):
        resp = client.post(
            "/sketch", json={"client": client_id, "session": bad, "sketch": data_url}
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "inactive session", body
        # It still echoes the content id, but nothing was created server-side...
        rejected_id = body["sketch"]
        assert rejected_id not in sketches.manager.sketches
        assert client_id not in sketches.manager.clients  # no client record either
        assert rejected_id not in sketches.manager.pending_sketches
        # ...and no blob was uploaded for it.
        assert (
            FakeStorage.resource_key(rejected_id, "image/png")
            not in _FAKE_STORAGE.blobs
        )

    # The admin queue never heard about the rejected submissions.
    assert not [e for e in _drain_admin_backlog() if e.get("sketch_id") == rejected_id]

    # The same content under the active session sails through into the pipeline.
    accepted = _submit(client, client_id, seed=91)  # SESSION is active
    assert accepted in sketches.manager.sketches
    assert accepted in sketches.manager.pending_sketches


def test_admin_configures_sessions(client: TestClient) -> None:
    # The endpoints are admin-gated.
    assert client.get("/admin/sessions").status_code == 401
    assert client.post("/admin/sessions", json={"sessions": ["x"]}).status_code == 401

    # GET reflects the currently-active set (the bootstrap session).
    current = client.get("/admin/sessions", params={"token": TOKEN})
    assert current.status_code == 200
    assert SESSION in current.json()["sessions"]

    try:
        # POST replaces the set wholesale (and drops blanks); GET confirms it.
        replace = client.post(
            "/admin/sessions",
            params={"token": TOKEN},
            json={"sessions": ["room-1", "room-2", ""]},
        )
        assert replace.status_code == 200, replace.text
        assert replace.json()["sessions"] == [
            "room-1",
            "room-2",
        ]  # sorted, blank dropped
        assert client.get("/admin/sessions", params={"token": TOKEN}).json()[
            "sessions"
        ] == [
            "room-1",
            "room-2",
        ]

        # A newly-active session is accepted; the old bootstrap one now rejects.
        who = _new_client(client)
        good = client.post(
            "/sketch",
            json={"client": who, "session": "room-1", "sketch": _sketch_data_url(92)},
        )
        assert good.json().get("status") is None
        assert good.json()["sketch"] in sketches.manager.sketches

        stale = client.post(
            "/sketch",
            json={"client": who, "session": SESSION, "sketch": _sketch_data_url(93)},
        )
        assert stale.json()["status"] == "inactive session"

        # Config is durable: a freshly-constructed manager reloads it from disk.
        assert manager_mod.Manager().get_active_sessions() == ["room-1", "room-2"]
    finally:
        # Restore the shared bootstrap session for any other scenario.
        sketches.manager.set_active_sessions([SESSION])


def test_gallery_feed_mirrors_all_clients(client: TestClient) -> None:
    # Two sketches from two distinct clients; reject one so a status event is
    # emitted too. The public feed carries every one of these payloads.
    a = _new_client(client)
    sid_a = _submit(client, a, seed=201)
    b = _new_client(client)
    sid_b = _submit(client, b, seed=202)
    _resolve_sketch(client, sid_b, "innapropriate")  # terminal: no grouping/pipeline

    # A fresh /events/all connection is replayed the full history. For each sketch,
    # the payloads on the public feed are exactly its own events (same encoding as
    # the per-client feed) — no client identity is added, whatever's on
    # ClientSSEPayload is enough. Filtering by sketch id is robust to events from
    # other clients (and earlier scenarios) sharing the one global feed.
    feed = _drain_all_feed()
    for sid in (sid_a, sid_b):
        mine = [e for e in feed if e["sketch"] == sid]
        assert mine == _events(sid), sid
    assert {"sketch": sid_a, "session": SESSION} in feed
    assert {"sketch": sid_b, "session": SESSION, "status": "innapropriate"} in feed

    # Live fan-out: a subscriber connected *before* an emit receives it. Drain the
    # replayed backlog first, then a new submission's creation event should arrive.
    live = sketches.manager.subscribe_all()
    try:
        _drain_queue(live)  # discard the history snapshot
        sid_c = _submit(client, _new_client(client), seed=203)
        assert {"sketch": sid_c, "session": SESSION} in _drain_queue(live)
    finally:
        sketches.manager.unsubscribe_all(live)


def test_gallery_history_clear_is_admin_gated_and_durable(client: TestClient) -> None:
    sid_pre = _submit(client, _new_client(client), seed=211)  # history before the clear
    assert len(_drain_all_feed()) > 0

    # The clear endpoint is admin-gated.
    assert client.get("/events/all/clear").status_code == 401
    assert client.post("/events/all/clear").status_code == 401

    # A live subscriber connected before the clear keeps streaming afterwards —
    # only the replay handed to *future* connections is emptied.
    live = sketches.manager.subscribe_all()
    sid_post = None
    try:
        _drain_queue(live)

        # Clearing over GET works (browser-navigable) and reports what it dropped.
        resp = client.get("/events/all/clear", params={"token": TOKEN})
        assert resp.status_code == 200, resp.text
        assert "Cleared" in resp.text

        # A fresh connection now replays nothing...
        assert _drain_all_feed() == []
        # ...but the still-connected subscriber receives new live events.
        sid_post = _submit(client, _new_client(client), seed=212)
        assert {"sketch": sid_post, "session": SESSION} in _drain_queue(live)
    finally:
        sketches.manager.unsubscribe_all(live)

    # Durable: a freshly-constructed manager honors the cutoff. The pre-clear
    # sketch is suppressed from the gallery backlog; the post-clear one re-seeds.
    # Both per-sketch metas stay on disk (so per-client replay is unaffected) —
    # only the gallery history respects the cutoff.
    reloaded = manager_mod.Manager()
    replayed_ids = {json.loads(frame)["sketch"] for frame in reloaded.all_feed.history}
    assert sid_pre not in replayed_ids
    assert sid_post in replayed_ids
    assert sid_pre in reloaded.sketches and sid_post in reloaded.sketches


def test_admin_test_draw_pins_shape_to_named_robot(client: TestClient) -> None:
    coordinator.clear_queue()  # isolate from any jobs earlier scenarios left queued

    # Admin-gated like the other admin routes.
    assert client.post("/admin/test-draw", json={"shape": "square"}).status_code == 401

    # A named bot that isn't ready (never checked in) fails fast — nothing is
    # enqueued, and crucially it is NOT rerouted to some other ready bot.
    _arm_robot("bystander", "#0f0")  # a ready bot that must NOT receive the job
    resp = client.post(
        "/admin/test-draw",
        params={"token": TOKEN},
        json={"shape": "line", "robot": "ghost-bot"},
    )
    assert resp.status_code == 409, resp.text
    assert coordinator.snapshot().queuedJobs == 0  # nothing left waiting either

    # Every shape draws end-to-end on exactly the bot it's pinned to. Each shape
    # gets its own bot (arming re-owns the canvas), drawn while that bot owns it.
    for i, shape in enumerate(("line", "square", "triangle", "sine_wave")):
        bot = f"probe-{i}"
        _arm_robot(bot, "#0af")
        resp = client.post(
            "/admin/test-draw",
            params={"token": TOKEN},
            json={"shape": shape, "robot": bot},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["shape"] == shape
        assert body["robot"] == bot, body
        # The coordinator staged the job on that same bot, nowhere else.
        assert coordinator.assigned_robot(body["job_id"]) == bot

    # A bot that's already staged a drawing is no longer "ready": a further pinned
    # request 409s rather than queuing behind the in-flight job or hijacking a peer.
    assert (
        client.post(
            "/admin/test-draw",
            params={"token": TOKEN},
            json={"shape": "line", "robot": "probe-3"},
        ).status_code
        == 409
    )


def test_admin_test_draw_without_robot_uses_normal_selection(
    client: TestClient,
) -> None:
    coordinator.clear_queue()
    # Only one bot has a region on the (re-owned) canvas, so normal selection must
    # land the shape on it — no robot pinned in the request.
    _arm_robot("solo-bot", "#f50")
    resp = client.post(
        "/admin/test-draw", params={"token": TOKEN}, json={"shape": "triangle"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["robot"] == "solo-bot"
    assert coordinator.assigned_robot(body["job_id"]) == "solo-bot"


def _with_sessions(*extra: str):
    """Activate ``extra`` sessions alongside the shared bootstrap one."""
    sketches.manager.set_active_sessions([SESSION, *extra])


def test_stale_pair_topped_up_from_same_session(client: TestClient) -> None:
    room = "fill-room"
    _with_sessions(room)
    saved = manager_mod.TRIO_FILL_AFTER
    manager_mod.TRIO_FILL_AFTER = 0.5
    try:
        # An earlier trio in this session supplies the sketches that may be borrowed.
        earlier = [
            _submit(client, _new_client(client), s, session=room) for s in (31, 32, 33)
        ]
        for sid in earlier:
            _approve_sketch(client, sid)
        assert _wait_until(lambda: _pending_vec_for(earlier))
        earlier_events = {sid: len(_events(sid)) for sid in earlier}
        earlier_states = {sid: sketches.manager.sketches[sid].state for sid in earlier}

        # A new pair forms, then nobody else turns up.
        pair = [_submit(client, _new_client(client), s, session=room) for s in (34, 35)]
        for sid in pair:
            _approve_sketch(client, sid)
        assert all(sketches.manager.sketches[s].state == "approved" for s in pair)

        # After TRIO_FILL_AFTER the pair is topped up with one earlier sketch from
        # *this* session (the bootstrap session has approved sketches too — none
        # may be borrowed) and starts combining.
        assert _wait_until(
            lambda: all(sketches.manager.sketches[s].state == "combining" for s in pair)
        )
        companions = [
            next(e["companions"] for e in reversed(_events(s)) if "companions" in e)
            for s in pair
        ]
        filler = (set(companions[0]) - set(pair)).pop()
        assert filler in earlier, "filler must come from the same session"
        assert set(companions[0]) == {pair[1], filler}
        assert set(companions[1]) == {pair[0], filler}

        pending = _wait_until(lambda: _pending_vec_for(pair + [filler]))
        assert pending is not None
        assert pending.member_ids == pair

        # The admin sees all three source sketches; only the pair is advanced.
        vec = next(
            e
            for e in _drain_admin_backlog()
            if e.get("type") == "vectorization" and e["vectorization_id"] == pending.id
        )
        assert set(vec["source_trio"]) == set(pair) | {filler}
        _arm_robot("bot-fill", "#445566")
        resp = client.post(
            "/admin/vectorization",
            params={"token": TOKEN},
            json={
                "vectorization_id": pending.id,
                "commands": vec["command_options"][0],
            },
        )
        assert resp.status_code == 200, resp.text
        assert _wait_until(
            lambda: all(sketches.manager.sketches[s].state == "complete" for s in pair)
        )

        # The borrowed sketch's owner never heard a thing.
        assert {sid: len(_events(sid)) for sid in earlier} == earlier_events
        assert {
            sid: sketches.manager.sketches[sid].state for sid in earlier
        } == earlier_states
    finally:
        manager_mod.TRIO_FILL_AFTER = saved
        sketches.manager.set_active_sessions([SESSION])


def test_stale_pair_waits_when_session_has_nothing_to_borrow(
    client: TestClient,
) -> None:
    room = "empty-room"
    _with_sessions(room)
    saved = manager_mod.TRIO_FILL_AFTER
    manager_mod.TRIO_FILL_AFTER = 0.2
    try:
        pair = [_submit(client, _new_client(client), s, session=room) for s in (51, 52)]
        for sid in pair:
            _approve_sketch(client, sid)
        time.sleep(1.0)
        assert all(sketches.manager.sketches[s].state == "approved" for s in pair)
        assert _pending_vec_for(pair) is None

        # A real third approval still completes the trio as usual.
        third = _submit(client, _new_client(client), 53, session=room)
        _approve_sketch(client, third)
        assert _wait_until(lambda: _pending_vec_for(pair + [third]))
    finally:
        manager_mod.TRIO_FILL_AFTER = saved
        sketches.manager.set_active_sessions([SESSION])


def test_auto_session_runs_without_curator(client: TestClient) -> None:
    room = f"{config.AUTO_SESSION_PREFIX}-room"
    _with_sessions(room)
    try:
        _arm_robot("bot-auto", "#778899")
        trio = [
            _submit(client, _new_client(client), s, session=room) for s in (81, 82, 83)
        ]

        # Approved on submission: no admin verdict needed, nothing on the admin feed.
        for sid in trio:
            assert sid not in sketches.manager.pending_sketches
            assert any(e.get("status") == "approved" for e in _events(sid))
        assert not [e for e in _drain_admin_backlog() if e.get("sketch_id") in trio]

        # The vectorization is chosen automatically and the drawing dispatched.
        assert _wait_until(
            lambda: all(sketches.manager.sketches[s].state == "complete" for s in trio)
        )
        assert _pending_vec_for(trio) is None
        vec_id = next(
            e["vectorization"] for e in _events(trio[0]) if "vectorization" in e
        )
        for sid in trio:
            assert _events(sid)[-1].get("robot") == "bot-auto"

        # It's the option with the fewest commands (the stub alternates between two
        # drawings, so the two options are the vectorizations of those).
        options = [
            drawing._vectorize_for_robot(base64.b64decode(v)) for v in _STUB_VARIANTS
        ]
        assert len(options[0]) != len(options[1]), "stub variants should differ in size"
        stored = _FAKE_STORAGE.blobs[FakeStorage.resource_key(vec_id, "image/svg+xml")]
        assert stored.decode("utf-8") == drawing._render_commands_svg(
            min(options, key=len)
        )
    finally:
        sketches.manager.set_active_sessions([SESSION])


# --- pytest fixture / standalone runner ------------------------------------

try:
    import pytest

    @pytest.fixture()
    def client():
        app = FastAPI()
        app.include_router(sketches.router)
        with TestClient(app) as test_client:
            yield test_client

except ImportError:  # pragma: no cover - pytest always present in CI
    pytest = None


def _run_standalone() -> int:
    app = FastAPI()
    app.include_router(sketches.router)
    scenarios = [
        test_sketch_gated_until_admin_and_rejection,
        test_two_options_offered_then_chosen_to_robot,
        test_owners_watch_the_robot_draw,
        test_admin_trims_chosen_option,
        test_combine_concurrency_is_bounded,
        test_combine_retries_on_rate_limit,
        test_sketch_payload_carries_submitter_stats,
        test_inactive_session_rejected,
        test_admin_configures_sessions,
        test_gallery_feed_mirrors_all_clients,
        test_gallery_history_clear_is_admin_gated_and_durable,
        test_admin_test_draw_pins_shape_to_named_robot,
        test_admin_test_draw_without_robot_uses_normal_selection,
        test_stale_pair_topped_up_from_same_session,
        test_stale_pair_waits_when_session_has_nothing_to_borrow,
        test_auto_session_runs_without_curator,
    ]
    failures = 0
    with TestClient(app) as test_client:
        for scenario in scenarios:
            try:
                scenario(test_client)
                print(f"PASS  {scenario.__name__}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                import traceback

                print(f"FAIL  {scenario.__name__}: {exc}")
                traceback.print_exc()
    print(f"\n{len(scenarios) - failures}/{len(scenarios)} scenarios passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_run_standalone())
