"""Shared search filters and errors, health checks and byte ranges for stored calls."""

from airsweeper.viewer import content
from airsweeper.viewer.openapi.schema import (
    ANY,
    BINARY,
    KEY,
    REC,
    B,
    I,
    N,
    S,
    Schema,
    T,
    arr,
    either,
    enum,
    file_ranges,
    obj,
    op,
    ref,
    required,
    response,
)
from airsweeper.viewer.query import filter as filters
from airsweeper.viewer.query.message import GROUPS

_TEXT = S | {"minLength": 1, "maxLength": 500}
_HZ = I | {"minimum": 0, "maximum": 10**13 - 1}
_RANGE = ref("Range")
_WORD = obj(text=_TEXT, optional={"place": enum(*filters.PLACES), "wildcard": B})
_LISTS = {
    "words": _WORD,
    "exclude_words": _WORD,
    "exclude_tags": _TEXT,
    "exclude_types": _TEXT,
    "identities": either(obj(id=_TEXT), obj(value=_TEXT)),
    "frequencies": either(obj(hz=_HZ, optional={"tolerance": _HZ}), _RANGE),
    "kinds": enum(*filters.KINDS),
    "checks": enum(*filters.CHECKS),
    "recordings": REC,
    "fields": obj(
        name=S, value=either(_TEXT, N, B), optional={"op": enum("=", "<", "<=", ">", ">=")}
    ),
    "readings": obj(name=S, value=N, optional={"op": enum("=", "<", "<=", ">", ">=")}),
    "has": enum(*filters.HAS),
    "band_ranges": _RANGE,
    "transcript_states": enum(*filters.TRANSCRIPT_STATES),
    "collections": _TEXT,
    "protections": enum(*content.TIERS),
    **dict.fromkeys(
        (
            "roles",
            "types",
            "receivers",
            "decoders",
            "frame_types",
            "modulations",
            "signal_groups",
            "tags",
        ),
        _TEXT,
    ),
}
_LISTS.update({f"exclude_{name}": _LISTS[name] for name in filters.NEGATED if name in _LISTS})
_FILTER = {
    name: arr(schema)
    | {"maxItems": 10 if name.removeprefix("exclude_") in ("words", "identities") else 100}
    for name, schema in _LISTS.items()
} | {
    "mode": enum(*filters.MODES),
    "bbox": arr(N)
    | {"minItems": 4, "maxItems": 4, "description": "West, south, east, north in degrees."},
    "near": arr(N)
    | {"minItems": 3, "maxItems": 3, "description": "Latitude, longitude, radius in km."},
    "from": T,
    "to": T,
    "snr_db": _RANGE,
    "level_db": _RANGE,
    "width_hz": _RANGE,
    "seconds": _RANGE,
    "encrypted": B,
    "message_group": enum(*GROUPS),
    "checked_clear": B | {"description": "Require a passed check and a clear item."},
    "call_visibility": enum("visible", "hidden", "all")
    | {"description": "Calls only. Without this filter, short and silent calls are included."},
    "historical": B | {"description": "Limit results to historical calls. Off by default."},
    "routine": B | {"description": "Include routine frames. Off by default."},
    "exclude_encrypted": B,
    "relative": obj(key=enum("from", "last", "on"), value=_TEXT, optional={"zone": _TEXT}),
    "any_of": arr(ref("Filter")) | {"minItems": 2, "maxItems": filters.MAX_ALTERNATIVES},
    "all_of": arr(ref("Filter")) | {"minItems": 1, "maxItems": filters.MAX_ALTERNATIVES},
}
_CHECKED = obj(state=S, checked=T)
_FAILED = obj(state=S, message=S, retry=B)
SCHEMAS = {
    "ItemRef": obj(key=KEY, recording=REC),
    "Range": obj(optional={"low": N, "above": N, "high": N, "upto": N})
    | {
        "minProperties": 1,
        "not": {"anyOf": [{"required": ["low", "above"]}, {"required": ["high", "upto"]}]},
        "description": "Low and upto include their edges. Above and high exclude them.",
    },
    "Filter": obj(optional=_FILTER)
    | {
        "description": "From is inclusive, to exclusive. Use Hz and seconds. All words, identities, "
        "fields, tags and has conditions must match. Other lists allow alternatives. Roles need "
        "an identity. Give an id as scheme::value, or a value across all schemes. "
        "All of all_of and at least one of any_of must match; groups inherit the outer mode.",
        "dependentRequired": {"roles": ["identities"]},
    },
    "Error": obj(
        error=obj(
            code=S,
            message=S,
            retry=B,
            optional={
                "at": arr(I)
                | {
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "Bad query start and exclusive end.",
                },
                "suggest": obj(**{"from": T, "to": T}),
                "current": ANY,
                "yours": ANY,
            },
        )
    ),
    "AudioState": obj(
        original=either(obj(state=enum("available"), checked=B, bytes=I, etag=S), _FAILED),
        cleaned=either(
            obj(state=enum("available"), bytes=I, etag=S), obj(state=enum("not_made")), _FAILED
        ),
    ),
}
_CLIPS = obj(
    state=enum("available"),
    spectrums=I,
    clips=I,
    sets_missing=I,
    sets_changed=I,
    sets_refused=I,
    clips_missing=I,
    clips_changed=I,
    spectrums_damaged=I,
)
_HEADERS = {
    "Accept-Ranges": {"schema": enum("bytes")},
    "ETag": {"schema": S, "description": "Quoted digest of this copy."},
    "Content-Length": {"schema": I},
}
_PART = {
    "Content-Range": {"schema": S, "description": "bytes first-last/size, both ends included."}
}
_COPY = {"recording": REC, "copy": enum("original", "cleaned") | {"default": "original"}}
_AUDIO = "/items/{key}/audio"
_RANGE_HEADERS = [
    {
        "in": "header",
        "name": "Range",
        "schema": S,
        "description": "One of bytes=a-b, bytes=a- or bytes=-n. Invalid or multiple ranges give the whole file.",
    },
    {
        "in": "header",
        "name": "If-Range",
        "schema": S,
        "description": "Send the exact ETag. A mismatch gives the whole file.",
    },
]


def stream(
    path: str,
    media: str,
    *other: str,
    query: Schema | None = None,
    headers: Schema | None = None,
    description: str = "",
) -> Schema:
    """Stored calls, listening questions, clips and catalogue files use the same byte ranges."""
    fields = _HEADERS | (headers or {})
    get = op(
        BINARY,
        query=query,
        headers=fields,
        description=description,
        media=media,
        responses={
            "206": response(BINARY, media, fields | _PART, "One byte range"),
            "416": response(
                ref("Error"),
                description="Range starts beyond the end or asks for the last zero bytes.",
                headers={"Content-Range": {"schema": S, "description": "bytes */size"}},
            ),
        },
    )
    get["parameters"].extend(_RANGE_HEADERS)
    head = op(
        BINARY,
        query=query,
        headers=fields,
        media=media,
        description="Headers for the whole file. Ignores Range.",
    )
    for extra in other:
        for reply in (get["responses"]["200"], get["responses"]["206"], head["responses"]["200"]):
            reply["content"][extra] = {"schema": BINARY}
    return {f"GET {path}": get, f"HEAD {path}": head}


OPERATIONS = {
    "GET /client.json": op(
        either(
            {"type": "null"},
            obj(
                version=S,
                url=S,
                name=S,
                environment=S,
                samplingRate=N,
                tracing=B,
                replay=B,
                replaySamplingRate=N,
                fullText=B,
            ),
        )
    ),
    "GET /healthz": op(obj(status=enum("ok"))),
    "GET /readyz": op(
        obj(status=enum("ready")),
        responses={
            "503": response(ref("Error"), description="Cannot use the search database."),
        },
    ),
    "GET /health": op(
        obj(
            database=_CHECKED,
            files={"type": "object", "additionalProperties": _CHECKED},
            clips=either(_CLIPS, obj(state=enum("not_set_up", "unavailable"))),
        )
    ),
    "GET /map.pmtiles": file_ranges(
        op(
            BINARY,
            media="application/vnd.pmtiles",
            responses={"204": {"description": "No local map is available. Use a plain grid."}},
        )
    ),
    "GET /openapi.json": file_ranges(
        op(
            obj(
                openapi=enum("3.1.0"),
                info={"type": "object"},
                paths={"type": "object"},
                components={"type": "object"},
            )
        )
    ),
    **stream(_AUDIO, "audio/mpeg", query=_COPY),
    **stream(
        "/items/{key}/conversation/audio",
        "audio/mpeg",
        query={"recording": REC, "copy": required(enum("original", "cleaned"))},
    ),
    f"GET {_AUDIO}/state": op(ref("AudioState"), query={"recording": REC}),
    f"POST {_AUDIO}/cleaned": op(ref("AudioState"), query={"recording": REC}),
}
