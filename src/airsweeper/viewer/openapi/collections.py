"""Catalogue entries and ordered collections of evidence."""

from airsweeper.viewer.openapi.common import stream
from airsweeper.viewer.openapi.schema import (
    BINARY,
    KEY,
    REC,
    UUID,
    B,
    I,
    N,
    S,
    T,
    arr,
    either,
    enum,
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
    "items": arr(
        either(
            obj(**_PAIR, **_EVIDENCE),
            obj(entry=either(UUID, S | {"pattern": "^type:.+$"}), **_EVIDENCE),
        )
    )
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
_FILES_BY_ROLE = {"type": "object", "additionalProperties": UUID}
_ENTRY = obj(
    id=S,
    name=S,
    description=S,
    # The guide describes a type. An imported entry describes what one catalogue published.
    # The list leaves out examples, methods, measurements and downloads unless exported.
    optional={
        "source": S,
        "slug": S,
        "type": S,
        "category": S,
        "reason": S,
        "certainty": S,
        "bands": arr(S),
        "where": S,
        "keywords": S,
        "original_verified": B,
        "personal": nullable(_PERSONAL),
        "count": I,
        "first": nullable(S),
        "last": nullable(S),
        "strength": nullable(N),
        "low_hz": I,
        "high_hz": I,
        "illustrated": B,
        "preview": B,
        "thumbnail": UUID
        | {"description": "An available picture's id for the catalogue files route."},
        "artemis": obj(
            optional={"frequency": arr(I), "bandwidth": arr(I), "acf": arr(N), "modulation": arr(S)}
        ),
        "measurements": {"type": "object", "additionalProperties": S},
        "methods": arr(S),
        "warnings": arr(obj(label=S, count=I)),
        "missing": arr(S),
        "unlinked": I,
        "audio": B,
        "downloads": _FILES_BY_ROLE,
        "examples": arr(
            obj(files=_FILES_BY_ROLE, optional={"caption": S, "pinned": B, "hz": nullable(I)})
        ),
        "loading": B,
        "refreshed": nullable(T),
        "writable": B,
    },
)
_RECORDS = {
    **_BOOK,
    "id": UUID,
    "revision": UUID,
    "present": arr(B),
    "records": arr(
        nullable(
            either(ref("CatalogueEntry"), obj(name=S, kind=S, t=T, hz=I, optional={"audio": B}))
        )
    ),
}
# Original SigMF files retain their own fields and extensions. They need not carry
# the provenance that the viewer adds to clips it makes itself.
_METADATA = obj(
    **{"global": {"type": "object"}},
    captures=arr({"type": "object"}),
    annotations=arr({"type": "object"}),
)
SCHEMAS = {
    "CatalogueEntry": _ENTRY,
    "CatalogueMetadata": _METADATA,
    "Collection": obj(**_RECORDS, writable=B),
}


_EXPORT = op(obj(**_RECORDS), query={"format": enum("json", "md", "zip")})
_EXPORT["responses"]["200"]["content"].update(
    {"text/markdown": {"schema": S}, "application/zip": {"schema": BINARY}}
)
_EXAMPLE = op(BINARY, media="image/png")
_EXAMPLE["responses"]["200"]["content"]["audio/wav"] = {"schema": BINARY}
_FILES = (
    "image/png",
    "audio/mpeg",
    "audio/wav",
    "audio/ogg",
    "application/json",
    "application/octet-stream",
)
_DOWNLOAD = stream("/catalogue/files/{id}", *_FILES)
# Only the complete metadata download is JSON. A byte range can cut through a field.
_FULL = _DOWNLOAD["GET /catalogue/files/{id}"]["responses"]["200"]
_FULL["content"]["application/json"] = {"schema": ref("CatalogueMetadata")}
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
    **_DOWNLOAD,
    "GET /collections": op(
        obj(collections=arr(obj(id=UUID, name=S, count=I, unverified=I)), writable=B),
        query={"short": enum("1")},
        description="Supply short=1 for at most the first 50 collections in name order.",
    ),
    "POST /collections": op(_REPLY, body=obj(**_BOOK)),
    "GET /collections/{id}": op(
        ref("Collection"),
        description="Items, presence flags and original records have the same order. A missing record is null.",
    ),
    "POST /collections/{id}": op(_REPLY, body=obj(**_BOOK, revision=UUID), responses=_OLD),
    "DELETE /collections/{id}": op(_REPLY, body=obj(revision=UUID), responses=_OLD),
    "GET /collections/{id}/export": _EXPORT,
    "GET /collections/{id}/positions": op(
        obj(name=S, points=arr(ref("PositionPoint")), gap_seconds=I),
        query={"view": enum("verified", "unverified", "no-verdict", "unlinked")},
        description="Checked, clear positions for exact saved receptions in the collection. "
        "Omit view for all saved items. Catalogue entries, unavailable receptions and "
        "protected positions are not included.",
    ),
}
