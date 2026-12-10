"""Front-end pages built from the client in this repo: phone UI, admin,
gallery, robots, viewer.

The built pages ship with the server: CLIENT_DIR holds what `client/build.sh`
writes, committed alongside the source it was built from. To change the front
end, edit `client/`, run `client/build.sh`, and commit both.
"""

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

router = APIRouter()

CLIENT_DIR = Path(__file__).parent / "client"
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
