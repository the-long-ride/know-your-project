"""The admin web UI, mounted under /ui of the serving app."""

from .app import STATIC_DIR, TEMPLATES_DIR, ServerControl, create_web_app

__all__ = ["STATIC_DIR", "TEMPLATES_DIR", "ServerControl", "create_web_app"]
