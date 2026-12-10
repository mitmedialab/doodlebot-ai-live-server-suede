"""Front-end pages built by doodlebot-ai-live-client-suede: phone UI, admin,
gallery, robots, viewer.

The built pages ship with the server: CLIENT_DIR is a git subrepo of the
client's `release` branch, so each server commit pins the front-end it serves.
To pick up a new front-end build, run
`git subrepo pull release/doodlebot-ai-live-client-suede` and redeploy.
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter()

CLIENT_DIR = Path(__file__).parent / "doodlebot-ai-live-client-suede"
"""The client's built pages. Resolved from this file, not the working directory."""


def _serve(filename: str) -> FileResponse:
    return FileResponse(CLIENT_DIR / filename)


@router.get("/")
async def draw_page() -> FileResponse:
    return _serve("index.html")


@router.get("/gallery")
async def gallery_page() -> FileResponse:
    return _serve("gallery.html")


@router.get("/robots")
async def robots_page() -> FileResponse:
    return _serve("robots.html")


@router.get("/viewer")
async def viewer_page() -> FileResponse:
    return _serve("viewer.html")


@router.get("/admin")
async def admin_page() -> FileResponse:
    return _serve("admin.html")


@router.get("/full.png")
async def full_image() -> FileResponse:
    return _serve("full.png")


@router.get("/elements.png")
async def elements_image() -> FileResponse:
    return _serve("elements.png")
