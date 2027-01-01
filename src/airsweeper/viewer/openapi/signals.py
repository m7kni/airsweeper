"""Stored spectra, raw samples, workbench measurements and repeat readings."""

from airsweeper.viewer import redecode
from airsweeper.viewer.media import signal
from airsweeper.viewer.openapi.common import stream
from airsweeper.viewer.openapi.edits import JOB_FIELDS
from airsweeper.viewer.openapi.schema import (
    AFTER,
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
    required,
)

_CLIP = S | {"pattern": "^[0-9a-f]{32}$", "description": "Content ID from the clips list."}
_NULL = {"type": "null"}
_WHY = arr(obj(code=S, message=S))
_SPAN = {"first": I, "samples": I, "start": T, "seconds": N}
_SPACING = {"bin_hz": N, "row_seconds": N, "resolution_hz": N, "resolution_seconds": N}
_SCALE = {"level_low": N, "level_step": N}
_GRID = {"rows": I, "columns": I, "low_hz": N, "first_row_second": N, **_SPACING, **_SCALE}
_STORED = {"source": enum("stored"), "reference": enum("full_scale")}
_DRAWING = {
    **_SPAN,
    "whole": B,
    "why": _WHY,
    "silent": arr(obj(**_SPAN)),
}
_RAW = {"source": enum("raw"), "clip": _CLIP, "reference": enum("full_scale", "original_value")}
_FREQUENCY = dict(
    **_RAW,
    **_DRAWING,
    centre_hz=N,
    width_hz=N,
    points=I,
    first_point_second=N,
    point_seconds=N,
    resolution_seconds=N,
    resolution_hz=N,
    frequency_hz=arr(nullable(N)),
)
_PICTURE = {
    **_DRAWING,
    **_GRID,
    "plane": enum("mean"),
    "values": S
    | {
        "contentEncoding": "base64",
        "description": "Row by row, one byte per cell. Level in dB = level_low + byte * level_step.",
    },
}
_WINDOW = enum(*signal.WINDOWS)
_CHECK = enum("passed", "failed", "none")
_CLIPS = {"clips": arr(ref("Clip")), "why": _WHY}

# Both paths select the same clip, but only the recording path needs a sample interval.
_FIRST = I | {"minimum": 0, "maximum": 10**15 - 1, "description": "Recording sample index."}
_COUNT = I | {"minimum": 1, "maximum": 10**15 - 1}
_ITEM = {"recording": REC, "clip": _CLIP, "first": _FIRST, "samples": _COUNT}
_RANGE = {"first": required(_FIRST), "samples": required(_COUNT)}
_RECORDING = {
    **_RANGE,
    "frequency": required(_COUNT | {"description": "Channel frequency in Hz."}),
    "guard": KEY | {"description": "Apply this item's restrictions to the saved interval."},
    "clip": _CLIP,
}
_HZ = {"low": required(N | {"minimum": 0}), "high": required(N | {"exclusiveMinimum": 0})}
_TRANSFORM = {
    "low": N,
    "high": N,
    "window": _WINDOW | {"default": "hann"},
    "overlap": N | {"minimum": 0, "maximum": signal.MOST_OVERLAP},
    "average": I | {"minimum": 1, "maximum": signal.MOST_AVERAGE},
    "size": I | {"enum": list(signal.SIZES)},
    "level_low": N | {"minimum": signal.LEVELS[0], "default": -150},
    "level_high": N | {"maximum": signal.LEVELS[1], "default": 0},
}
_ATTACHMENT = {"Content-Disposition": {"schema": S}}

_BOOKMARK_RANGE = I | {"minimum": 0, "maximum": 10**15 - 1}
_INTERVAL = {
    "clip": _CLIP,
    "start_ms": I | {"minimum": 0, "maximum": redecode.MAX_MS - 100},
    "end_ms": I | {"minimum": 100, "maximum": redecode.MAX_MS},
    "offset_hz": I | {"minimum": -3000, "maximum": 3000},
}
_READ = {**_INTERVAL, "decoder": enum(*redecode.READERS), "mode": enum("normal", "inverted")}
_LISTEN = enum("AM", "FM")
_FORMAT = {"rate_hz": I, "length_ms": I, "count": I, "first": I, "centre_hz": I}
_RESULT = {
    "version": I,
    "checked": enum("passed"),
    "type": S,
    "text": S,
    "rate": I,
    "checked_words": I,
    "deviation": I,
    "carries": enum("idle", "paging"),
}
_DURATION = "Give at least 100 ms within the chosen clip, measured from its start."

SCHEMAS = {
    "Clip": obj(
        **_SPAN,
        recording=REC,
        clip=_CLIP,
        rate_hz=I,
        centre_hz=I,
        usable_hz=N,
        bytes=I,
        partly_silent=B,
        whole=B,
        state=enum("available", "missing", "changed"),
    ),
    "Spectrum": obj(
        **_STORED,
        **_SCALE,
        recording=REC,
        start=T,
        seconds=N,
        centre_hz=N,
        rate_hz=I,
        tile=I,
        window=_WINDOW,
        gaps=arr(obj(second=N, samples=I)),
        levels=arr(obj(bins=I, rows=I, planes=arr(S), low_hz=N, **_SPACING)),
    ),
    "RawSpectrum": obj(
        **_RAW,
        **_PICTURE,
        settings=obj(size=I, overlap=N, window=_WINDOW, average=I),
    ),
    "RawTrace": obj(
        **_FREQUENCY,
        strength_db=arr(nullable(N)),
        phase_radians=arr(nullable(N)),
    ),
    "SpectrumFallback": either(
        obj(
            **_STORED,
            **_PICTURE,
            level=I,
            joined=obj(rows=I, columns=I),
            clip=_NULL,
            settings=_NULL,
        ),
        obj(source=_NULL, why=_WHY),
    ),
    "OverlayItem": obj(
        key=KEY,
        second=N,
        freq_hz=I,
        kind=enum("frame", "message", "call", "signal"),
        checked=_CHECK,
        type=nullable(S),
        title=S,
        seconds=nullable(N),
        bandwidth_hz=nullable(N),
        identities=arr(S),
        optional={"unconfirmed": B},
    ),
    "Bookmark": obj(
        views=arr(ref("BookmarkView")) | {"minItems": 1, "maxItems": 2},
        locks=obj(time=B, width=B, contrast=B, optional={"span": B}),
        note=S | {"maxLength": 2000},
    ),
    "BookmarkView": obj(
        recording=REC,
        key=either(enum(""), KEY | {"minLength": 64}),
        clip=_CLIP,
        frequency=_COUNT,
        samples=_COUNT,
        **dict.fromkeys(
            ("first", "start", "stop", "low", "high", "lower", "upper"), _BOOKMARK_RANGE
        ),
        symbols=nullable(I | {"minimum": 1, "maximum": 4096}),
        contrast=N | {"minimum": 0.4, "maximum": 2.5},
    )
    | {
        "description": "Select [start, stop) within first and samples on the recording clock. "
        "Select lower to upper within low and high in Hz. Use an empty key for a recording alone.",
    },
    "ClipRun": obj(
        **JOB_FIELDS,
        input=obj(**_READ, **_FORMAT, recording=REC, key=KEY),
        answer=nullable(
            either(
                obj(version=I, checked=enum("no match")),
                obj(**_RESULT, batches=I),
                obj(**_RESULT, levels=I, frames=I),
            )
        ),
    ),
    "SigMF": obj(
        **{"global": ref("SigMFGlobal")},
        captures=arr(obj(**{"core:sample_start": I, "core:frequency": I, "core:datetime": T})),
        annotations=arr(ref("SigMFAnnotation")),
    ),
    "SigMFAnnotation": obj(
        **{"core:sample_start": I},
        optional={
            "core:sample_count": I,
            "core:freq_lower_edge": N,
            "core:freq_upper_edge": N,
            "core:label": S,
            "core:comment": S,
            "airsweeper:kind": S,
            "airsweeper:event_key": S,
            "airsweeper:snr_db": N,
            "airsweeper:bookmark": UUID,
            "airsweeper:symbols": I,
        },
    ),
    "SigMFGlobal": obj(
        **{
            "core:datatype": enum("ci16_le"),
            "core:sample_rate": I,
            "core:version": S,
            "core:num_channels": I,
            "core:sha512": S,
            "core:description": S,
            "core:extensions": arr(
                {
                    "type": "object",
                    "properties": {"name": S, "version": S, "optional": B},
                    "required": ["name", "version", "optional"],
                    "additionalProperties": False,
                }
            ),
            "airsweeper:usable_hz": N,
            "airsweeper:scale": N,
            "airsweeper:recording": REC,
            "airsweeper:source_rate": I,
            "airsweeper:source_centre_hz": I,
            "airsweeper:source_start": T,
            "airsweeper:source_first": I,
            "airsweeper:source_samples": I,
            "airsweeper:owner_notes": arr(
                obj(
                    event_key=KEY,
                    frequency_hz=I,
                    sample_start=I,
                    optional={
                        "sample_count": I,
                        "note": S,
                        "favourite": B,
                        "tags": arr(S),
                        "corrections": {"type": "object"},
                    },
                )
            ),
        },
        optional={
            "core:hw": S,
            "core:recorder": S,
            "core:author": S,
            "core:license": S,
            "airsweeper:radio": S,
            "airsweeper:gain": N,
            "airsweeper:full_scale": N,
            "airsweeper:requantised": N,
            "airsweeper:kept_samples": arr(arr(I) | {"minItems": 2, "maxItems": 2}),
        },
    ),
}

OPERATIONS = {
    "GET /recordings/{uid}/spectrum": op(ref("Spectrum")),
    "GET /recordings/{uid}/spectrum/{level}/{plane}/{row}/{column}": op(
        BINARY,
        media="application/octet-stream",
        headers={
            "signal": {"content": {"application/json": {"schema": obj(**_STORED, **_GRID)}}},
            "ETag": {"schema": S},
        },
        responses={"304": {"description": "The tile and its signal header match If-None-Match."}},
        description="Choose a plane listed for the level. Tile indices start at zero.",
    ),
    "GET /recordings/{uid}/overlay-source": op(
        obj(
            recording=REC,
            start=T,
            rate=nullable(I),
            seconds=nullable(N),
            low_hz=nullable(I),
            high_hz=nullable(I),
            item=nullable(ref("OverlayItem")),
            storage=B,
            uk_bands=arr(obj(low_hz=I, high_hz=I, name=S)),
        ),
        query={"key": KEY},
    ),
    "GET /recordings/{uid}/overlay": op(
        either(
            obj(mode=enum("items"), items=arr(ref("OverlayItem"))),
            obj(
                mode=enum("density"),
                columns=I,
                rows=I,
                cells=arr(arr(I) | {"minItems": 3, "maxItems": 3}),
                types=arr(arr(S) | {"minItems": 2, "maxItems": 2}),
            ),
        ),
        query={
            **_HZ,
            "first": required(N | {"minimum": 0}),
            "stop": required(N | {"exclusiveMinimum": 0}),
            "mode": enum("items", "density") | {"default": "items"},
            "frames": enum("fold", "show", "hide") | {"default": "fold"},
            "type": S | {"maxLength": 128},
            "check": _CHECK,
            "id": S | {"description": "Public identity."},
        },
        description="Give first and stop in recording seconds, low and high in Hz. "
        "More than 250 marks trigger density mode. Cells give column, row and count. "
        "Types give name and title.",
    ),
    "GET /recordings/{uid}/clip-areas": op(
        obj(**_CLIPS, complete=B),
        query={**_RANGE, **_HZ},
        description="Give low and high in Hz. Zoom in if complete is false.",
    ),
    "GET /bookmarks": op(
        obj(
            bookmarks=arr(
                obj(
                    id=UUID,
                    at=T,
                    note=S,
                    frequencies_hz=arr(I) | {"minItems": 1, "maxItems": 2},
                )
            ),
            after=nullable(AFTER),
        ),
        query={"limit": I | {"minimum": 1, "maximum": 100, "default": 50}, "after": AFTER},
        description="Newest first. A bookmark with one frequency is a measurement; two is a "
        "comparison. Open the bookmark separately to read its settings.",
    ),
    "POST /bookmarks": op(obj(id=UUID), body=ref("Bookmark")),
    "GET /bookmarks/{public}": op(ref("Bookmark")),
    "GET /recordings/{uid}/cut.tar": op(
        BINARY,
        query={
            **_RECORDING,
            "low": required(_FIRST | {"description": "Lower edge in Hz."}),
            "high": required(_COUNT),
        },
        media="application/x-tar",
        headers=_ATTACHMENT,
        description="Select a complete interval on the recording clock and channel in Hz containing frequency. Plain SigMF tar, at most 100 MB.",
    ),
    "GET /bookmarks/{public}/{side}/clip.sigmf-meta": op(ref("SigMF"), headers=_ATTACHMENT),
    "POST /recordings/{uid}/read-clip": op(
        obj(
            readers=arr(S),
            hits=arr(
                obj(
                    reader=S,
                    type=S,
                    certainty=enum("decoded", "measured"),
                    facts={"type": "object", "additionalProperties": either(N, S, B)},
                )
            ),
        ),
        query={**_RECORDING, "clip": required(_CLIP)},
        body=obj(mode=enum("normal", "inverted"), optional={"packet": S | {"maxLength": 4096}}),
    ),
    "GET /redecode/{recording}/{key}": op(
        either(
            obj(why=S),
            obj(
                clips=arr(_CLIP),
                formats={"type": "object", "additionalProperties": obj(**_FORMAT)},
                runs=arr(ref("ClipRun")),
            ),
        ),
        description="Requires a local viewer with edits enabled. Check why if clips is absent.",
    ),
    "POST /redecode/{recording}/{key}": op(
        obj(id=UUID), status=202, body=obj(**_READ), description=_DURATION
    ),
    "POST /redecode/{recording}/{key}/listen": op(
        obj(
            pcm=S | {"contentEncoding": "base64", "description": "Little-endian mono float32."},
            rate=I,
            mode=_LISTEN,
            clip=_CLIP,
        ),
        body=obj(**_INTERVAL, mode=_LISTEN),
        description=_DURATION,
    ),
}

for _place, _query, _where in (
    ("GET /recordings/{uid}", _RECORDING, "Count samples from the start of the recording."),
    (
        "GET /items/{key}",
        _ITEM,
        "Give first and samples together on the recording clock or omit both.",
    ),
):
    OPERATIONS[f"{_place}/clips"] = op(obj(**_CLIPS), query=_query, description=_where)
    OPERATIONS[f"{_place}/redraw"] = op(
        either(ref("RawSpectrum"), ref("SpectrumFallback")),
        query={**_query, **_TRANSFORM},
        description=_where + " Give low and high in Hz and levels at least 10 dB apart.",
    )
    OPERATIONS[f"{_place}/measure"] = op(
        either(
            obj(retained=ref("Clip"), image=ref("RawSpectrum"), trace=obj(**_FREQUENCY)),
            obj(why=_WHY, optional={"retained": ref("Clip")}),
        ),
        query={**_query, "low": N, "high": N},
        description=_where
        + " Give low and high in Hz. Only uninterrupted raw clips can be measured.",
    )
    OPERATIONS[f"{_place}/trace"] = op(
        either(ref("RawTrace"), ref("SpectrumFallback")),
        query={
            **_query,
            "width": N | {"exclusiveMinimum": 0, "description": "Channel width in Hz."},
            "points": I | {"minimum": 1, "maximum": signal.MOST_POINTS, "default": 1024},
        },
        description=_where + " Without raw samples this can return a stored spectrum or no source.",
    )
    OPERATIONS.update(
        stream(
            f"{_place.removeprefix('GET ')}/clip.sigmf-data",
            "application/octet-stream",
            query=_query,
            headers=_ATTACHMENT,
            description=_where
            + " Downloads little-endian signed 16-bit IQ pairs. Ranges count uncompressed bytes.",
        )
    )
    OPERATIONS[f"{_place}/clip.sigmf-meta"] = op(
        ref("SigMF"), query=_query, headers=_ATTACHMENT, description=_where
    )
