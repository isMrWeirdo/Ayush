"""ASGI entry point for deployments that run ``uvicorn main:app``."""

from api import app

__all__ = ["app"]
