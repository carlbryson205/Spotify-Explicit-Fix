"""Secure, same-origin web shell for read-only Spotify playlist scanning."""

from .app import create_app
from .config import Settings

__all__ = ["Settings", "create_app"]
