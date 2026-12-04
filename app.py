#!/usr/bin/env python3
"""
Sketch Server: mounts the sketch-flow routes (sketches.py), the robot protocol
routes (robots.py), and the cached front-end pages (pages.py).
"""

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import pages, robots, sketches
from .config import ADMIN_TOKEN, OPENAI_API_KEY

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://mitmedialab.github.io", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for module in (pages, robots, sketches):
    app.include_router(module.router)


if __name__ == "__main__":
    print("=" * 60)
    print("  Sketch Server")
    print("=" * 60)
    print("  Server       : http://localhost:5000/")
    if ADMIN_TOKEN == "test":
        print("  ⚠  WARNING: Using default ADMIN_TOKEN!")
    else:
        print(f"  Admin token  : {ADMIN_TOKEN}")
    print(f"  OpenAI key   : {'set ✓' if OPENAI_API_KEY else 'NOT SET ✗'}")
    print("=" * 60)

    print()
    uvicorn.run(app, host="0.0.0.0", port=5000)
