"""The v2 Manager: the single owner of all live v2 state."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import random
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Coroutine

from fastapi import HTTPException
from pydantic import BaseModel

from ..combine import Combine
from ..robots import DrawingCommand, coordinator, enqueue_drawing
from ..storage import StoredResource, storage
from .config import (
    COMBINE_MAX_RETRIES,
    COMBINE_MODEL,
    COMBINE_PROMPT,
    HISTORY_CLEARED_FILE,
    MAX_CONCURRENT_COMBINES,
    PIPELINE_ATTEMPTS,
    PRESIGN_REFRESH_MARGIN,
    PRESIGN_TTL,
    ROBOT_ASSIGN_TIMEOUT,
    ROBOT_POLL_INTERVAL,
    SESSIONS_FILE,
    SKETCH_META_DIR,
    TRIO_FILL_AFTER,
    TRIO_SIZE,
    VECTORIZATION_OPTIONS,
)
from .drawing import _render_commands_svg, _vectorize_for_robot
from .helpers import (
    _decode_data_url,
    _encode_admin,
    _is_auto_session,
    _now,
    _vectorization_payload,
)
from .models import (
    _LOADABLE_STATES,
    Admin,
    Client,
    ClientSSEPayload,
    Sketch,
    SketchResponse,
    SketchStatus,
    _Group,
    _PendingVectorization,
)
from .retry import _combine_backoff, _is_retryable


class Manager:
    """Single source of truth for clients, their sketches, servable resources,
    and the cross-client grouping of approved sketches into trios.

    DESIGN NOTE (durability): sketch metadata and event logs persist to local
    disk; served image blobs persist to S3 (storage.py). So ``/resource`` and the
    reconnect replay survive a restart. What does NOT survive a restart is
    *in-flight pipeline execution* — a sketch caught mid-combine won't resume on
    its own. Restarts should be rare; a durable job queue (or moving the pipeline
    onto a worker + DB) is the recommended next step.
    """

    def __init__(self) -> None:
        self.clients: dict[str, Client] = {}
        self.sketches: dict[str, Sketch] = {}
        self.resources: dict[str, StoredResource] = {}
        # Cache of minted presigned URLs: resource_id -> (url, created_monotonic).
        # See resource_redirect() for the refresh/expiry policy.
        self._presigned: dict[str, tuple[str, float]] = {}
        # The trio currently being assembled for each session (sketches from
        # different sessions never mix). A new one is started as soon as the
        # previous one fills. See _forming_group.
        self._forming: dict[str, _Group] = {}
        # Keep strong references to background tasks so they aren't GC'd.
        self._tasks: set[asyncio.Task[None]] = set()
        # Process-wide gate bounding concurrent OpenAI combine calls. Built lazily
        # in the running loop (see _combine_gate).
        self._combine_gate_sem: "asyncio.Semaphore | None" = None
        self._combine_gate_loop: "asyncio.AbstractEventLoop | None" = None
        # Live subscribers to the public "all clients" feed (see subscribe_all).
        # Every ClientSSEPayload emitted for any client is fanned out here too, so
        # a gallery can watch the whole system. Unauthenticated: anyone may listen.
        self._all_subscribers: set["asyncio.Queue[str]"] = set()
        # Append-only log of every ClientSSEPayload ever emitted, already encoded,
        # replayed to each new "all" subscriber. Reuses the encode _emit already
        # does (zero steady-state cost) and is seeded from disk at load, so a fresh
        # gallery connection is backfilled without re-serializing per connection.
        self._all_history: list[str] = []
        # Durable cutoff for the gallery feed: an admin "clear" stamps this with the
        # current time, and only sketches created after it re-seed _all_history on
        # load. Empty ⇒ never cleared, replay everything. Loaded in _load_from_disk.
        self._history_cleared_at: str = ""
        # -- admin approval state --------------------------------------------
        # Live admin SSE subscribers (see subscribe_admin). A fresh connection is
        # replayed the current backlog below, then fed live notifications.
        self._admin_subscribers: set["asyncio.Queue[str]"] = set()
        # Sketches parked in "approval-pending", keyed by id, awaiting a verdict.
        self.pending_sketches: dict[str, Sketch] = {}
        # Combined vectorizations awaiting a verdict, keyed by their locator id.
        self.pending_vectorizations: dict[str, _PendingVectorization] = {}
        # Locator ids of vectorizations already resolved, so a duplicate/second-
        # admin resolve is an idempotent no-op rather than a 404. Ids are short
        # hex strings and trios are infrequent, so this set stays tiny.
        self.resolved_vectorizations: set[str] = set()
        # Admin-configured active session tokens. A sketch is accepted only if its
        # submission's session is in here. Loaded from disk below.
        self.active_sessions: set[str] = set()
        self._load_from_disk()

    # -- startup recovery ---------------------------------------------------

    def _load_from_disk(self) -> None:
        """Rebuild the served resources and each client's sketch history so
        reconnecting clients can be replayed after a restart.

        The resource catalogue is enumerated from S3 (blocking, but this runs at
        construction time before the event loop is serving)."""
        self.resources = storage.list_resources()
        self._load_sessions()
        self._load_history_cutoff()

        metas: list[Sketch] = []
        for path in sorted(SKETCH_META_DIR.glob("*.json")):
            try:
                metas.append(Sketch.from_meta(json.loads(path.read_text())))
            except Exception as exc:  # noqa: BLE001
                print(f"[v2] skipping unreadable sketch meta {path.name}: {exc}")
        # Oldest first so each client's sketch_ids stay in submission order.
        for sketch in sorted(metas, key=lambda s: s.created):
            if sketch.state not in _LOADABLE_STATES:
                continue
            self.sketches[sketch.id] = sketch
            self.ensure_client(sketch.client_id).sketch_ids.append(sketch.id)
            # Seed the public feed's replay log in the same sketch-by-sketch order
            # the per-client replay uses, so a gallery is backfilled after a
            # restart just as a reconnecting client is. Sketches from before the
            # last admin "clear" are skipped so a clear survives a restart.
            if not self._history_cleared_at or sketch.created > self._history_cleared_at:
                for payload in sketch.events:
                    self._all_history.append(payload.encode())

    # -- sessions -----------------------------------------------------------

    def _load_sessions(self) -> None:
        """Restore the admin's active session tokens from disk (empty if none)."""
        if not SESSIONS_FILE.exists():
            return
        try:
            data = json.loads(SESSIONS_FILE.read_text())
            self.active_sessions = set(data.get("sessions", []))
        except Exception as exc:  # noqa: BLE001
            print(f"[v2] could not load sessions from {SESSIONS_FILE.name}: {exc}")

    def _persist_sessions(self) -> None:
        SESSIONS_FILE.write_text(
            json.dumps({"sessions": sorted(self.active_sessions)})
        )

    # -- gallery history cutoff --------------------------------------------

    def _load_history_cutoff(self) -> None:
        """Restore the last gallery-clear timestamp from disk (empty if never)."""
        if not HISTORY_CLEARED_FILE.exists():
            return
        try:
            data = json.loads(HISTORY_CLEARED_FILE.read_text())
            self._history_cleared_at = data.get("cleared_at", "")
        except Exception as exc:  # noqa: BLE001
            print(f"[v2] could not load history cutoff from {HISTORY_CLEARED_FILE.name}: {exc}")

    def clear_all_history(self) -> int:
        """Clear the public gallery feed's replay backlog and persist a durable
        cutoff so the clear survives a restart. Returns how many frames were
        dropped. Live subscribers already connected keep streaming; only the
        history replayed to *future* connections is emptied.

        The per-sketch event logs are left intact (per-client replay still needs
        them) — the cutoff is what keeps those pre-clear events out of the gallery
        feed on the next load."""
        dropped = len(self._all_history)
        self._history_cleared_at = _now()
        HISTORY_CLEARED_FILE.write_text(
            json.dumps({"cleared_at": self._history_cleared_at})
        )
        self._all_history.clear()
        return dropped

    def is_active_session(self, session: str) -> bool:
        """Whether a submission's session token is currently active. An empty or
        unknown token is never active (so a sketch without a valid session link is
        rejected rather than erroring)."""
        return bool(session) and session in self.active_sessions

    def get_active_sessions(self) -> list[str]:
        return sorted(self.active_sessions)

    def set_active_sessions(self, sessions: list[str]) -> None:
        """Replace the active session set wholesale (the admin sends the complete
        desired list) and persist it. Blank tokens are dropped. Only gates *new*
        submissions — sketches already in the pipeline are unaffected."""
        self.active_sessions = {s for s in sessions if s}
        self._persist_sessions()

    # -- clients ------------------------------------------------------------

    def ensure_client(self, client_id: str) -> Client:
        client = self.clients.get(client_id)
        if client is None:
            client = Client(id=client_id)
            self.clients[client_id] = client
        return client

    def subscribe(self, client_id: str) -> "asyncio.Queue[str]":
        """Register a live SSE subscriber and pre-load it with the client's
        replayed history. Synchronous (no awaits) so the snapshot + registration
        is atomic against concurrently-emitted live events."""
        client = self.ensure_client(client_id)
        queue: "asyncio.Queue[str]" = asyncio.Queue()
        client.subscribers.add(queue)
        for sketch_id in client.sketch_ids:
            for payload in self.sketches[sketch_id].events:
                queue.put_nowait(payload.encode())
        return queue

    def unsubscribe(self, client_id: str, queue: "asyncio.Queue[str]") -> None:
        client = self.clients.get(client_id)
        if client is not None:
            client.subscribers.discard(queue)

    # -- public "all clients" feed ------------------------------------------

    def subscribe_all(self) -> "asyncio.Queue[str]":
        """Register a live subscriber to the public feed of every client's events,
        pre-loaded with the full replayed history. Synchronous (no awaits) so the
        history snapshot + registration is atomic against concurrently-emitted live
        events — no frame is dropped or double-delivered across the handoff.

        The feed is public (no client scoping, no auth) and carries the same
        ClientSSEPayloads as the per-client feeds — nothing about *which* client
        they belong to. Replay frames are pre-encoded, so a connect (or an
        EventSource auto-reconnect) copies them straight in without re-serializing.
        """
        queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._all_subscribers.add(queue)
        for data in self._all_history:
            queue.put_nowait(data)
        return queue

    def unsubscribe_all(self, queue: "asyncio.Queue[str]") -> None:
        self._all_subscribers.discard(queue)

    # -- admin feed ---------------------------------------------------------

    def subscribe_admin(self) -> "asyncio.Queue[str]":
        """Register a live admin SSE subscriber, pre-loaded with everything that
        currently needs a verdict. Synchronous (no awaits) so the backlog snapshot
        + registration is atomic against concurrently-emitted pending items.

        Replay is a snapshot of the *outstanding* work — pending sketches then
        pending vectorizations — not a full history: once an item is resolved it
        no longer concerns the admin, so a reconnecting admin only sees what's
        still open."""
        queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._admin_subscribers.add(queue)
        for sketch in self.pending_sketches.values():
            queue.put_nowait(_encode_admin(self._sketch_payload(sketch)))
        for pending in self.pending_vectorizations.values():
            queue.put_nowait(_encode_admin(_vectorization_payload(pending)))
        return queue

    def unsubscribe_admin(self, queue: "asyncio.Queue[str]") -> None:
        self._admin_subscribers.discard(queue)

    def _notify_admin(self, payload: BaseModel) -> None:
        """Fan an admin payload out to every live admin feed."""
        data = _encode_admin(payload)
        for queue in self._admin_subscribers:
            queue.put_nowait(data)

    # -- resources ----------------------------------------------------------

    def get_resource(self, resource_id: str) -> StoredResource | None:
        return self.resources.get(resource_id)

    def resource_redirect(self, resource_id: str) -> tuple[str, int] | None:
        """Resolve a resource to a presigned S3 URL to redirect to, plus the
        max-age (seconds) the redirect itself may be cached for.

        Returns ``None`` for an unknown resource. A URL is reused from the cache
        until it's within PRESIGN_REFRESH_MARGIN of expiry, so repeated requests
        for the same blob point a browser at the same S3 URL (cache-friendly);
        the returned max-age always leaves at least PRESIGN_REFRESH_MARGIN of the
        URL's life, so a cached redirect never resolves to a dead URL.

        generate_presigned_url is a local computation (no network), so this is
        safe to call straight from the event loop."""
        stored = self.resources.get(resource_id)
        if stored is None:
            return None
        now = time.monotonic()
        cached = self._presigned.get(resource_id)
        if cached is None or now - cached[1] >= PRESIGN_TTL - PRESIGN_REFRESH_MARGIN:
            url = storage.presigned_url(stored.key, expires=PRESIGN_TTL)
            self._presigned[resource_id] = (url, now)
            age = 0.0
        else:
            url, created = cached
            age = now - created
        max_age = int(PRESIGN_TTL - PRESIGN_REFRESH_MARGIN - age)
        return url, max(max_age, 0)

    def _store_resource(self, body: bytes, content_type: str) -> str:
        """Content-address ``body``, upload it to S3, and register it as
        servable. Returns the resource id (sha256 hex). Idempotent.

        Blocking (S3 PUT) — call it via ``asyncio.to_thread`` from async code."""
        resource_id = storage.put_resource(body, content_type)
        if resource_id not in self.resources:
            self.resources[resource_id] = StoredResource(
                key=storage.resource_key(resource_id, content_type),
                content_type=content_type,
            )
        return resource_id

    def _register_resource_at(
        self, resource_id: str, body: bytes, content_type: str
    ) -> None:
        """Upload ``body`` under a caller-chosen ``resource_id`` and register it as
        servable. Unlike ``_store_resource`` the id is *not* the content hash — it's
        a stable locator handed out ahead of the bytes (an admin-approved
        vectorization; see _request_vectorization_approval).

        Blocking (S3 PUT) — call it via ``asyncio.to_thread`` from async code."""
        storage.put_resource_at(resource_id, body, content_type)
        self.resources[resource_id] = StoredResource(
            key=storage.resource_key(resource_id, content_type),
            content_type=content_type,
        )

    # -- sketches -----------------------------------------------------------

    async def store_sketch(
        self, client_id: str, session: str, data_url: str
    ) -> SketchResponse:
        """Validate the submission's session, then (if active) persist the sketch
        and kick off its pipeline. Returns the sha256 content id, plus a
        ``status`` of "inactive session" when the session gate rejected it.

        The session check comes first and, on failure, short-circuits before any
        state is created or any blob is uploaded — an inactive session never
        touches storage, the admin queue, or the submitter stats. Idempotent for a
        re-submitted identical sketch."""
        content_type, body = _decode_data_url(data_url)
        sketch_id = hashlib.sha256(body).hexdigest()

        if not self.is_active_session(session):
            # Rejected up front — no client/sketch/resource state is created, so a
            # bad-session flood can't fill storage or the admin queue.
            return SketchResponse(sketch=sketch_id, status="inactive session")

        client = self.ensure_client(client_id)

        if sketch_id in self.sketches:
            # Same content submitted again — hand back the existing id untouched.
            return SketchResponse(sketch=sketch_id)

        # Reserve the sketch synchronously (before any await) so two concurrent
        # identical submissions dedup to one pipeline rather than racing.
        sketch = Sketch(
            id=sketch_id, client_id=client_id, created=_now(), session=session
        )
        self.sketches[sketch_id] = sketch
        client.sketch_ids.append(sketch_id)

        # The sketch PNG is itself a servable resource, addressed by its hash.
        # Upload off the event loop (S3 PUT is blocking). The POST only returns
        # after this completes, so by the time the client has the id and requests
        # /resource, the blob is registered and live.
        await asyncio.to_thread(self._store_resource, body, content_type)

        # The creation event materialises the pipeline on the client. (A live
        # submission already created it eagerly and treats this as a no-op; a
        # reconnecting client needs it to rebuild the model.)
        self._emit(sketch, ClientSSEPayload(sketch=sketch_id))
        if _is_auto_session(session):
            # No curator for this session: approve on the spot. Never reaches the
            # admin feed.
            self._apply_verdict(sketch, "approved")
        else:
            self._request_sketch_approval(sketch)
        return SketchResponse(sketch=sketch_id)

    def _persist(self, sketch: Sketch) -> None:
        """Write the sketch's current state + event log to disk. Small JSON, so
        a synchronous write on the event loop is fine."""
        (SKETCH_META_DIR / f"{sketch.id}.json").write_text(json.dumps(sketch.to_meta()))

    # -- event emission -----------------------------------------------------

    def _emit(self, sketch: Sketch, payload: ClientSSEPayload) -> None:
        """Append to the sketch's log, persist, and fan out to live feeds."""
        # Stamp the sketch's session onto every payload here — the single emit
        # choke point — so the session rides along on every client event without
        # each call site having to thread it through.
        payload.session = sketch.session
        sketch.events.append(payload)
        self._persist(sketch)
        data = payload.encode()
        owner = self.clients.get(sketch.client_id)
        if owner is not None:
            for queue in owner.subscribers:
                queue.put_nowait(data)
        # Mirror onto the public "all clients" feed and its replay log. Same
        # encoded payload; no client identity is added — whatever is on
        # ClientSSEPayload is enough.
        self._all_history.append(data)
        for queue in self._all_subscribers:
            queue.put_nowait(data)

    # -- sketch approval (admin) -------------------------------------------

    def _request_sketch_approval(self, sketch: Sketch) -> None:
        """Park a freshly-submitted sketch for an admin verdict and notify the
        admin feed. The sketch sits in "approval-pending" (its default state, out
        of the grouping pool) and its owner sees only the creation event until the
        admin decides — so nothing about it reaches the client, not even a status,
        before a human has looked at it.

        DESIGN NOTE (durability): the parked sketch is *not* re-queued to the admin
        after a server restart. The blob and event log persist, but resuming the
        approval hand-off is in-flight pipeline state, which — consistent with the
        combine/robot stages — is not resumed. See the Manager durability note."""
        self.pending_sketches[sketch.id] = sketch
        self._notify_admin(self._sketch_payload(sketch))

    def _sketch_payload(self, sketch: Sketch) -> "Admin.Sketch.SSEPayload":
        """Build the admin SSE payload for a pending sketch, with a fresh snapshot
        of its submitter's stats. Shared by the live notify and the on-connect
        backlog replay so both carry stats and never drift."""
        return Admin.Sketch.SSEPayload(
            type="sketch",
            sketch_id=sketch.id,
            submitter=self._submitter_stats(sketch.client_id),
        )

    def _submitter_stats(self, client_id: str) -> "Admin.Sketch.SubmitterStats":
        """Count a client's sketches by verdict, right now. Cheap (a client has
        few sketches) and computed at send time, so the numbers are a point-in-time
        snapshot rather than a live-updating figure."""
        client = self.clients.get(client_id)
        sketch_ids = client.sketch_ids if client is not None else []
        pending = approved = complex_ = innapropriate = 0
        for sketch_id in sketch_ids:
            sketch = self.sketches.get(sketch_id)
            verdict = sketch.verdict if sketch is not None else None
            if verdict is None:
                pending += 1
            elif verdict == "approved":
                approved += 1
            elif verdict == "complex":
                complex_ += 1
            elif verdict == "innapropriate":
                innapropriate += 1
        return Admin.Sketch.SubmitterStats(
            submitted=len(sketch_ids),
            pending=pending,
            approved=approved,
            rejected_complex=complex_,
            rejected_innapropriate=innapropriate,
        )

    def resolve_sketch(self, sketch_id: str, status: SketchStatus) -> None:
        """Apply an admin's verdict on a pending sketch. Synchronous (no awaits)
        so admit-to-trio is atomic against other approvals on the event loop.

        The verdict becomes the client's ``status``: "approved" moves the sketch
        into the grouping pool exactly as the old auto-classifier did; the
        "innapropriate"/"complex" verdicts are terminal — the client learns why
        and the sketch never groups."""
        sketch = self.sketches.get(sketch_id)
        if sketch is None:
            raise HTTPException(status_code=404, detail="unknown sketch")
        if self.pending_sketches.pop(sketch_id, None) is None:
            # Already resolved — by another admin, or a duplicate of this request.
            # First write wins: this is an idempotent no-op, not an error, and it
            # leaves the existing verdict/state untouched. (No await runs before
            # the pop above, so concurrent resolves can't both pass it.)
            return
        self._apply_verdict(sketch, status)

    def _apply_verdict(self, sketch: Sketch, status: SketchStatus) -> None:
        """Record a verdict (from the admin, or automatic for an auto session) and
        act on it. Synchronous so admit-to-trio stays atomic on the event loop."""
        # Record the verdict (drives the submitter stats) before anything else.
        sketch.verdict = status

        if status != "approved":
            # Terminal. Keep it in "approval-pending" (out of the pool); the client
            # learns the verdict via the status field.
            self._emit(sketch, ClientSSEPayload(sketch=sketch.id, status=status))
            return

        sketch.state = "approved"
        self._emit(sketch, ClientSSEPayload(sketch=sketch.id, status="approved"))

        # DESIGN NOTE (incremental grouping): admit the newly-approved sketch to
        # its session's forming trio right now. Everyone already waiting learns
        # about it immediately, and it learns about them — this is the "pair the
        # moment there's more than one" behaviour the test server flagged as a TODO.
        group = self._forming_group(sketch.session)
        if group.admit(sketch):
            self._launch(group)
        elif len(group.members) >= 2:
            # A pair is now waiting: arm the top-up timer (a no-op if the trio
            # fills naturally first).
            self._spawn(self._fill_when_stale(group))

    # -- trio formation -----------------------------------------------------

    def _forming_group(self, session: str) -> _Group:
        group = self._forming.get(session)
        if group is None:
            group = self._forming[session] = _Group(self, session)
        return group

    def _launch(self, group: _Group) -> None:
        """Retire a full group from formation and start combining it."""
        if self._forming.get(group.session) is group:
            del self._forming[group.session]
        self._spawn(self._combine(group))

    async def _fill_when_stale(self, group: _Group) -> None:
        """Wait until the group's first member has waited TRIO_FILL_AFTER, then
        try to top it up."""
        assert group.started is not None
        delay = group.started + TRIO_FILL_AFTER - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._fill_stale_group(group)

    def _fill_stale_group(self, group: _Group) -> None:
        """Complete a still-forming group with randomly-chosen sketches already
        approved in the same session (e.g. members of earlier trios), so its
        members stop waiting on fresh submissions. If the session has nothing to
        borrow yet, leave the group alone — the next approval will complete it.

        Synchronous, so the staleness check and the fill are atomic against a
        concurrent approval joining the same group."""
        if self._forming.get(group.session) is not group or group.full:
            return  # already filled naturally (and launched), or superseded
        in_trio = set(group.trio_ids)
        candidates = [
            s.id
            for s in self.sketches.values()
            if s.session == group.session
            and s.verdict == "approved"
            and s.id not in in_trio
            and s.id in self.resources
        ]
        if not candidates:
            return
        needed = TRIO_SIZE - len(group.trio_ids)
        borrowed = random.sample(candidates, min(needed, len(candidates)))
        print(f"[v2] topping up stale trio {group.members} with {borrowed}")
        if group.fill(borrowed):
            self._launch(group)

    # -- pipeline orchestration --------------------------------------------

    async def _combine(self, group: _Group) -> None:
        """Combine a full trio into VECTORIZATION_OPTIONS independent drawings and
        vectorize each. In a curated session both options go to the admin to
        choose from, and the trio's clients stay in "combining" until the admin
        picks; in an auto session the option with the fewest commands is chosen
        and finalized straight away."""
        trio_ids = list(group.trio_ids)
        trio_resources = [self.resources[sid] for sid in trio_ids]

        try:
            # Two independent combine+vectorize runs (the image model is
            # non-deterministic, so the same trio yields two distinct options).
            # Run them concurrently; both must succeed to offer a real choice.
            options = await asyncio.gather(
                *(
                    self._combine_and_vectorize(trio_resources)
                    for _ in range(VECTORIZATION_OPTIONS)
                )
            )
        except Exception as exc:  # noqa: BLE001
            # DESIGN NOTE (failure surface): the wire protocol has no "failed"
            # status, so a hard failure here currently leaves the trio stuck in
            # "combining" on the client. We log loudly; adding an error status
            # (a client-side change) is the recommended fix.
            print(f"[v2] combine pipeline failed for {trio_ids}: {exc}")
            return

        # The locator is a fresh, non-content-addressed id: the served SVG doesn't
        # exist yet (the commands are still to be chosen), so the id is minted up
        # front and the blob is filled in under it once chosen.
        pending = _PendingVectorization(
            id=uuid.uuid4().hex,
            trio_ids=trio_ids,
            member_ids=list(group.members),
            command_options=list(options),
        )
        if _is_auto_session(group.session):
            await self._finalize_vectorization(
                pending, min(pending.command_options, key=len)
            )
        else:
            self._request_vectorization_approval(pending)

    # -- vectorization choice (admin) --------------------------------------

    def _request_vectorization_approval(self, pending: _PendingVectorization) -> None:
        """Park a combined trio's vectorization options for the admin's choice and
        notify the admin feed with both option sets plus the source trio. The trio
        stays in "combining" — no ``vectorization`` reaches any client until the
        admin chooses."""
        self.pending_vectorizations[pending.id] = pending
        self._notify_admin(_vectorization_payload(pending))

    def resolve_vectorization(self, req: "Admin.Vectorization.Request") -> None:
        """Record the admin's chosen (and possibly trimmed) command list for a
        pending vectorization. Synchronous and fast: the actual finalize (render +
        store + robot dispatch, which can block for a robot assignment) runs as a
        background task so the admin's HTTP call returns immediately.

        Every response is a drawable vectorization — there is no reject path.

        Idempotent under concurrent admins: the first resolve wins and the rest are
        no-ops. No await runs before the pop, so two concurrent resolves can't both
        take the pending entry; a later one finds it already resolved and returns
        without re-finalizing (so the drawing isn't dispatched twice)."""
        pending = self.pending_vectorizations.pop(req.vectorization_id, None)
        if pending is None:
            if req.vectorization_id in self.resolved_vectorizations:
                # Already resolved — first write wins, this is a no-op.
                return
            raise HTTPException(
                status_code=404, detail="unknown vectorization"
            )
        self.resolved_vectorizations.add(req.vectorization_id)
        self._spawn(self._finalize_vectorization(pending, req.commands))

    async def _finalize_vectorization(
        self, pending: _PendingVectorization, commands: list[DrawingCommand]
    ) -> None:
        """Render the chosen commands to the served SVG, store it under the
        vectorization's locator id, reveal it to every trio member (not to the
        owners of borrowed fillers), and dispatch the drawing to a robot."""
        trio = [self.sketches[sid] for sid in pending.member_ids]

        svg = _render_commands_svg(commands)
        await asyncio.to_thread(
            self._register_resource_at, pending.id, svg.encode("utf-8"), "image/svg+xml"
        )

        for sketch in trio:
            sketch.state = "robot-selection"
            self._emit(
                sketch,
                ClientSSEPayload(sketch=sketch.id, vectorization=pending.id),
            )

        # Dispatch the vectorized drawing to the robot pool and wait for a real
        # Doodlebot to claim it before advancing every member to "complete".
        await self._dispatch_to_robot(trio, commands, source=pending.id)

    async def _dispatch_to_robot(
        self, trio: list[Sketch], commands: list[DrawingCommand], source: str
    ) -> None:
        """Enqueue the drawing for placement on a ready bot, then poll the
        coordinator until a bot claims it (bounded by ROBOT_ASSIGN_TIMEOUT).

        DESIGN NOTE (robots): this replaces the test server's hard-coded
        "doughnut" with real dispatch through release/robots.py. The low-geometry
        commands are the same ones the bot's renderer consumes; the coordinator
        owns placement (region, rotation, scale) and hands the job to the
        next-best ready bot on its ~1s check-in. RobotKind is currently a single
        "doughnut", so that's what we report; when the pool grows, map the
        assigned bot to its kind here."""
        job = await asyncio.to_thread(enqueue_drawing, commands, None, source)

        # Poll for a real assignment. The job remains queued in the coordinator
        # even past the timeout, so a bot that comes online later still draws it;
        # the timeout only bounds how long the client's screen waits.
        waited = 0.0
        assigned: str | None = None
        while True:
            assigned = coordinator.assigned_robot(job.jobId)
            if assigned is not None:
                break
            if ROBOT_ASSIGN_TIMEOUT and waited >= ROBOT_ASSIGN_TIMEOUT:
                print(
                    f"[v2] {job.jobId} still unassigned after {waited:.0f}s; "
                    "completing client while it stays queued for the next bot"
                )
                break
            await asyncio.sleep(ROBOT_POLL_INTERVAL)
            waited += ROBOT_POLL_INTERVAL

        if assigned is not None:
            print(f"[v2] {job.jobId} claimed by robot '{assigned}'")
            for sketch in trio:
                sketch.state = "complete"
                color = coordinator.color_for_robot(assigned)
                self._emit(
                    sketch,
                    ClientSSEPayload(sketch=sketch.id, robot=assigned, color=color),
                )
        else:
            for sketch in trio:
                sketch.state = "complete"
                self._emit(
                    sketch,
                    ClientSSEPayload(sketch=sketch.id, robot="<invalid>"),
                )

    async def _combine_and_vectorize(
        self, resources: list[StoredResource]
    ) -> list[DrawingCommand]:
        """Run the combine model over the trio and vectorize the result into the
        low-geometry drawing commands (for admin review + robot dispatch). Retries
        the whole (network + CPU) chain a couple of times before giving up.

        No SVG is stored here: the servable image is only rendered once the admin
        has approved (and possibly simplified) these commands — see
        _finalize_vectorization."""
        last_exc: Exception | None = None
        for attempt in range(1, PIPELINE_ATTEMPTS + 1):
            try:
                # 1) Pull the trio's PNG bytes from S3, then combine them into a
                #    single PNG (reuses combine.py's bytes-based entrypoint).
                images = await asyncio.to_thread(
                    lambda: [storage.read(r.key) for r in resources]
                )
                image_b64 = await self._combine_call(images)
                combined_png = base64.b64decode(image_b64)

                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
                await asyncio.to_thread(
                    storage.put_combined_debug, combined_png, f"combined_{ts}.png"
                )

                # 2) Vectorize the combined drawing into the low-geometry robot
                #    strokes. These are what the admin reviews and what ultimately
                #    drives the robot.
                commands = await asyncio.to_thread(_vectorize_for_robot, combined_png)
                return commands
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                print(f"[v2] combine/vectorize attempt {attempt} failed: {exc}")
        assert last_exc is not None
        raise last_exc

    def _combine_gate(self) -> "asyncio.Semaphore":
        """The process-wide semaphore bounding concurrent OpenAI combine calls.

        Created lazily inside the running loop (and rebuilt if the loop changes,
        e.g. between tests) so the semaphore is never awaited from a loop other
        than the one it was created on."""
        loop = asyncio.get_running_loop()
        if self._combine_gate_sem is None or self._combine_gate_loop is not loop:
            self._combine_gate_sem = asyncio.Semaphore(MAX_CONCURRENT_COMBINES)
            self._combine_gate_loop = loop
        return self._combine_gate_sem

    async def _combine_call(self, images: list[bytes]) -> str:
        """Run one COMBINE_MODEL combine, gated for concurrency and retried with
        backoff on rate-limit / transient errors. Returns the combined PNG as
        base64.

        The gate is acquired *per attempt* and released while backing off, so a
        rate-limited call frees its slot for others instead of holding it idle
        through the wait."""
        attempt = 0
        while True:
            attempt += 1
            try:
                # Gate only the OpenAI call — the rate-limited resource — so no
                # more than MAX_CONCURRENT_COMBINES are ever in flight at once,
                # however many trios are combining. S3 reads + vectorization
                # aren't gated.
                async with self._combine_gate():
                    return await asyncio.to_thread(
                        Combine.openai_s3, COMBINE_MODEL, images, COMBINE_PROMPT
                    )
            except Exception as exc:  # noqa: BLE001
                if attempt > COMBINE_MAX_RETRIES or not _is_retryable(exc):
                    raise
                delay = _combine_backoff(attempt, exc)
                print(
                    f"[v2] combine call hit {type(exc).__name__} "
                    f"(attempt {attempt}/{COMBINE_MAX_RETRIES}); "
                    f"retrying in {delay:.1f}s"
                )
                await asyncio.sleep(delay)

    # -- task bookkeeping ---------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
