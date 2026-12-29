"""The viewer: a versioned API over the search database. It needs no data folder or radio."""

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from airsweeper.viewer.app import create_app as create_app
    from airsweeper.viewer.app import serve as serve

__all__ = ["create_app", "serve"]


def __getattr__(name: str) -> Callable[..., object]:
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    # Only callers asking for the server should import the web application.
    from airsweeper.viewer.app import create_app, serve

    exports = {"create_app": create_app, "serve": serve}
    globals().update(exports)
    return exports[name]


def __dir__() -> list[str]:
    return sorted(globals().keys() | set(__all__))
