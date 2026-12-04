"""ASGI entry point: ``uvicorn stacktester.server.main:app --port 8090`` (from the repo root)."""
from __future__ import annotations

import logging

from stacktester.server.app import create_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

app = create_app()
