"""DoodleBot AI-Live server — v2 routes.

A production implementation of the backend modelled on the hand-written test
server (the one that exercised the re-worked SvelteKit client). It contributes
the same four routes and speaks the same wire protocol, but replaces the test
server's fakery with the real pipeline:

  * sketch/vectorization image blobs are persisted to S3 (storage.py) and served
    via presigned-URL redirects; only per-sketch meta JSON stays on local disk;
  * every submitted sketch is held for a **human admin** to approve before it can
    group — this is the moderation gate that keeps inappropriate drawings out;
  * approved sketches are grouped into per-session trios *incrementally* — a
    submitter is told about each companion the moment it appears, rather than
    waiting for the whole trio to complete; a pair left waiting longer than
    TRIO_FILL_AFTER is topped up with a random earlier sketch from its session;
  * a completed trio is combined into a single drawing by COMBINE_MODEL and that
    result is vectorized into robot-drawable strokes; that vectorization is then
    held for the **admin** to approve (and optionally simplify) before it is
    served back to every member of the trio and dispatched to a robot;
  * sessions named with AUTO_SESSION_PREFIX skip the admin entirely: sketches
    are approved on submission and the vectorization with the fewest commands
    is chosen automatically.

Routes (the client-facing four match the test server), exported on ``router`` and
mounted by release/app.py alongside the existing v1 routes:

  GET  /client                 -> { "client": "<uuid>" }
  POST /sketch                 -> { "sketch": "<sha256>" }   (body: client + data URL)
  GET  /resource/{resource_id} -> the sketch PNG or the vectorization SVG
  GET  /events?client=<id>     -> text/event-stream of SSEPayload objects
  GET  /events/all             -> public text/event-stream of every SSEPayload
  GET  /events/all/clear        -> clear the gallery feed's replay backlog (admin)

Admin routes (gated by ``require_admin``; a separate admin front-end drives them):

  GET  /admin/events           -> text/event-stream of items awaiting approval
  POST /admin/sketch           -> record an admin's verdict on a sketch
  POST /admin/vectorization    -> choose a vectorization's final commands
  GET  /admin/sessions         -> the active session tokens
  POST /admin/sessions         -> replace the active session tokens
  POST /admin/test-draw        -> make a robot draw a canned calibration shape

DESIGN NOTE (admin as resource locators): like ``ClientSSEPayload``'s ids, the
``sketch_id`` and ``vectorization_id`` the admin stream hands out are opaque
locators. The admin echoes one back on its response endpoint and the server
resolves it to the exact pending entity — no session state on the admin side.

Design decisions worth revisiting are collected in DESIGN NOTE comments
throughout.
"""

# Package layout: config (tunables) -> models (wire + domain types) ->
# retry / drawing / helpers (pure functions) -> manager (all live state)
# -> routes (HTTP surface + the process-wide Manager instance).

from .routes import manager, router

__all__ = ["manager", "router"]
