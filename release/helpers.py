"""Small stateless helpers: admin-feed encoding, timestamps, session and data-URL parsing."""

from __future__ import annotations

import base64
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import BaseModel

from .config import AUTO_SESSION_PREFIX
from .sketch_models import Admin, _PendingVectorization

# --- admin feed encoding ---------------------------------------------------


def _encode_admin(payload: BaseModel) -> str:
    """Serialize an admin SSE payload. Both payload types carry a ``type``
    discriminator ("sketch"/"vectorization") so the single admin feed can
    interleave them and the front-end can tell them apart."""
    return payload.model_dump_json()


def _vectorization_payload(
    pending: "_PendingVectorization",
) -> "Admin.Vectorization.SSEPayload":
    """Build the admin SSE payload for a pending vectorization: the source trio's
    sketch ids plus both command options. Shared by the live notify and the
    on-connect backlog replay so the two never drift."""
    trio = pending.trio_ids
    options = pending.command_options
    return Admin.Vectorization.SSEPayload(
        type="vectorization",
        vectorization_id=pending.id,
        source_trio=(trio[0], trio[1], trio[2]),
        command_options=(options[0], options[1]),
    )


# --- misc helpers ----------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_auto_session(session: str) -> bool:
    """Whether ``session`` runs without a curator (see AUTO_SESSION_PREFIX)."""
    return bool(AUTO_SESSION_PREFIX) and session.startswith(AUTO_SESSION_PREFIX)


def _decode_data_url(data_url: str) -> tuple[str, bytes]:
    """Split a ``data:<mime>;base64,<payload>`` URL into (mime, bytes)."""
    if not data_url.startswith("data:"):
        raise HTTPException(status_code=400, detail="sketch must be a data URL")
    header, _, encoded = data_url.partition(",")
    if not encoded:
        raise HTTPException(status_code=400, detail="malformed data URL")
    mime = header[len("data:") :].split(";")[0] or "application/octet-stream"
    try:
        body = base64.b64decode(encoded)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid base64 payload") from exc
    return mime, body
