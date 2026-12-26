"""The one shape of an error reply: a code, a plain sentence and whether a retry can help."""

from __future__ import annotations

import psycopg
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

_HTTP = {
    404: ("not_found", "There is nothing at this address."),
    405: ("method_not_allowed", "This address does not accept that method."),
}


class Problem(Exception):
    """Raise this from any handler. The message is shown to the reader, so keep it plain."""

    def __init__(self, code: str, message: str, status: int = 400, *, retry: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": {"code": code, "message": message, "retry": retry}}

    def reply(self) -> JSONResponse:
        return JSONResponse(self.body, self.status)


async def _problem(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, Problem)
    return error.reply()


async def _http(_: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, HTTPException)
    code, message = _HTTP.get(error.status_code, ("refused", "The request was refused."))
    reply = Problem(code, message, error.status_code).reply()
    reply.headers.update(error.headers or {})
    return reply


async def _database(_: Request, error: Exception) -> JSONResponse:
    # The driver's own text can hold host names and values, so none of it is passed on.
    if isinstance(error, psycopg.errors.QueryCanceled):
        return Problem("too_slow", "The database took too long.", 504, retry=True).reply()
    if isinstance(error, psycopg.OperationalError):
        message = "The database cannot be reached."
        return Problem("database_unavailable", message, 503, retry=True).reply()
    return Problem("database_error", "The database could not answer this.", 500).reply()


async def _unexpected(_: Request, __: Exception) -> JSONResponse:
    return Problem("internal", "Something went wrong in the viewer.", 500).reply()


HANDLERS = {
    Problem: _problem,
    HTTPException: _http,
    psycopg.Error: _database,
    Exception: _unexpected,
}
