"""Catalogue entries and ordered collections of evidence."""

from airsweeper.viewer.openapi.common import stream
from airsweeper.viewer.openapi.schema import (
    BINARY,
    KEY,
    REC,
    UUID,
    B,
    I,
    S,
    T,
    arr,
    either,
    nullable,
    obj,
    op,
    ref,
    response,
)

_PAIR = {"key": KEY | {"minLength": 64}, "recording": REC}
_EVIDENCE = {"evidence": S | {"maxLength": 8000}, "verified": nullable(B)}
_BOOK = {
    "name": S | {"minLength": 1, "maxLength": 120},
    "items": arr(either(obj(**_PAIR, **_EVIDENCE), obj(entry=UUID, **_EVIDENCE)))
    | {"maxItems": 500},
}
_REPLY = obj(id=S, change=ref("Change"))
_OLD = {"409": response(ref("Error"), description="Refresh before trying again.")}
_PERSONAL = obj(
    name=S | {"maxLength": 300},
    note=S | {"maxLength": 8000},
    favourite=B,
    links={"type": "object", "additionalProperties": obj(**_PAIR)},
    revision=nullable(UUID),
)
_ENTRY = {
    "type": "object",
    "required": ["id", "name"],
    "properties": {
        "id": S,
        "name": S,
        "source": S,
        "slug": S,
        "type": S,
        "description": S,
        "personal": nullable(_PERSONAL),
        "count": I,
        "measurements": {"type": "object"},
        "methods": arr(S),
        "missing": arr(S),
        "examples": arr(
            {
                "type": "object",
                "properties": {"files": {"type": "object", "additionalProperties": UUID}},
            }
        ),
    },
}
_RECORDS = {
    **_BOOK,
    "id": UUID,
    "revision": UUID,
    "present": arr(B),
    "records": arr(nullable(either(ref("CatalogueEntry"), obj(name=S, kind=S, t=T, hz=I)))),
}
SCHEMAS = {"CatalogueEntry": _ENTRY, "Collection": obj(**_RECORDS, writable=B)}


_EXAMPLE = op(BINARY, media="image/png")
_EXAMPLE["responses"]["200"]["content"]["audio/wav"] = {"schema": BINARY}
_FILES = ("image/png", "audio/mpeg", "audio/wav", "application/json", "application/octet-stream")
OPERATIONS = {
    "GET /catalogue": op(
        obj(loading=B, refreshed=nullable(T), writable=B, entries=arr(ref("CatalogueEntry"))),
        query={"export": S},
        description="Supply export=1 to download the full catalogue with measurements and example references.",
    ),
    "GET /catalogue/{entry}": op(ref("CatalogueEntry")),
    "POST /catalogue/{entry}": op(
        _REPLY,
        body=_PERSONAL,
        responses=_OLD,
        description="Send the displayed personal object with your changes. Links use zero-based example numbers as keys.",
    ),
    "GET /catalogue/{entry}/example.{extension}": _EXAMPLE,
    **stream("/catalogue/files/{id}", *_FILES),
    "GET /collections": op(
        obj(collections=arr(obj(id=UUID, name=S, count=I, unverified=I)), writable=B)
    ),
    "POST /collections": op(_REPLY, body=obj(**_BOOK)),
    "GET /collections/{id}": op(
        ref("Collection"),
        description="Items, presence flags and original records have the same order. A missing record is null.",
    ),
    "POST /collections/{id}": op(_REPLY, body=obj(**_BOOK, revision=UUID), responses=_OLD),
    "DELETE /collections/{id}": op(_REPLY, body=obj(revision=UUID), responses=_OLD),
    "GET /collections/{id}/export": op(obj(**_RECORDS)),
}
