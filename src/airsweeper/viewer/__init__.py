"""The viewer: a versioned API over the search database. It needs no data folder or radio."""

from airsweeper.viewer.app import create_app, serve

__all__ = ["create_app", "serve"]
