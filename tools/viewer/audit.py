"""Share the active audit between the command (__main__) and checks importing tools.viewer.run."""

from contextvars import ContextVar

axe_source: ContextVar[str | None] = ContextVar("axe_source", default=None)
