"""Saved survey snapshots and a separate frequency lookup in the search copy."""

from airsweeper.viewer.openapi.schema import (
    UUID,
    B,
    I,
    N,
    S,
    T,
    arr,
    enum,
    nullable,
    obj,
    op,
    ref,
    required,
)

_RADIOS = {"a": S, "b": S}
_OFFSET = I | {"minimum": 0, "maximum": 100000}
_PAGE = {"after": _OFFSET | {"description": "Takes precedence over offset."}, "offset": _OFFSET}
_DIFF_PAGE = {name: schema | {"maximum": 200000} for name, schema in _PAGE.items()}
_CONTINUATION = {"after": nullable(I), "next": nullable(I)}
_LEVEL = nullable(N)
_COUNT = I | {"minimum": 0}
_HZ = I | {"minimum": 0}
_SCAN = enum("main", "sensitive")
_BIN = {"minItems": 128, "maxItems": 128}
_OUTCOME_STATES = ("ran", "failed", "disabled", "not examined")
_OUTCOME_FAULT = enum("timeout", "missing tool", "tool failure", "other", "multiple")
_OUTCOME_FILTERS = {
    "state": enum(*_OUTCOME_STATES, "found")
    | {"description": "Found matches a slice that ran and recorded at least one finding."},
    "fault": _OUTCOME_FAULT,
}


def _sort(*columns: str) -> dict:
    return S | {
        "pattern": rf"^-?({'|'.join(columns)})$",
        "description": "Order by a named column. Prefix with a minus sign to reverse the order; nulls remain last.",
    }


SCHEMAS = {
    "SweepSnapshot": obj(
        id=UUID,
        imported=T,
        low_hz=_HZ,
        cell_hz=I,
        radios=arr(S) | {"maxItems": 16},
        main_visits=nullable(I),
        sensitive_visits=nullable(I),
        main=nullable(I),
        sensitive=nullable(I),
        additional=nullable(I),
    ),
    "SweepSignal": obj(
        key=UUID,
        scan=_SCAN,
        additional=B,
        hz=_HZ,
        width_hz=nullable(I),
        type=S,
        band=nullable(S),
        confidence=nullable(S),
        method=nullable(S),
        checked=nullable(enum("passed", "failed", "none")),
        first_t=nullable(T),
        last_t=nullable(T),
        heard=nullable(I),
        covered=nullable(I),
        duty=_LEVEL,
        levels={"type": "object", "additionalProperties": _LEVEL},
        optional={
            "disputed": B,
            "rivals": arr(S)
            | {"description": "Competing type names when the merged identification is disputed."},
            "suspect": nullable(S),
            "capped": B,
            "hint": nullable(S),
            "possible_overload": B
            | {"description": "Every saved observation came from a clipped capture."},
        },
    ),
    "SweepSource": obj(
        recording=I,
        centre_hz=I,
        radio=S,
        stage=nullable(S),
        start_t=T,
        seconds=N,
        rate_hz=I,
        usable_hz=I,
        state=S,
        samples_present=B,
        observations=I,
    ),
    "SweepVisit": obj(
        recording=nullable(I),
        at=T,
        radio=S,
        stage=nullable(S),
        seconds=_LEVEL,
        hz=_HZ,
        level_db=_LEVEL,
        duty=_LEVEL,
        width_hz=nullable(I),
        gain=_LEVEL,
        snr_db=_LEVEL,
        type=nullable(S),
        confidence=nullable(S),
    ),
}
OPERATIONS = {
    "GET /bands": op(
        obj(
            country=S,
            bands=arr(
                obj(
                    low_hz=_HZ,
                    high_hz=_HZ,
                    name=S,
                    types=arr(obj(id=S, label=S, family=S, kind=S)),
                    raster_hz=_HZ,
                    source=S,
                )
            ),
        ),
        query={"low": required(_HZ), "high": required(_HZ)},
        description="Whole reference bands overlapping [low, high) in Hz, not survey evidence.",
    ),
    "GET /detectors": op(
        obj(
            types=arr(
                obj(
                    id=S,
                    label=S,
                    family=S,
                    recognition=S,
                    reason=S,
                    detectors=arr(S),
                    available=B,
                    missing=arr(S),
                    experimental=B,
                    weak=B,
                    floor=N,
                    false_limit=N,
                    tested=S,
                    crosscheck=S,
                )
            )
        )
    ),
    "GET /register": op(
        obj(
            dated=nullable(S),
            attribution=nullable(S),
            possible_users=arr(obj(name=S, licence=S, hz=I, km=nullable(I), fits=B)),
        ),
        query={"hz": required(I | {"minimum": 1, "maximum": 6_000_000_000}), "type": S},
    ),
    "GET /harvest": op(obj(published=nullable(I), waiting=nullable(I))),
    "GET /harvest/status": op(
        obj(status=nullable(obj(last_loaded=nullable(T), loaded=I, waiting=I, hours=N))),
        description="Shared harvest recordings in the search copy. Hours cover loaded recordings only. Null when the queue is unavailable.",
    ),
    "GET /sweep": op(
        obj(
            snapshot=nullable(ref("SweepSnapshot")),
            cells=arr(obj(cell=I, trace=arr(_LEVEL) | _BIN, markers=arr(I) | _BIN))
            | {"maxItems": 512},
        ),
        query={"snapshot": UUID},
        description="Defaults to the latest saved snapshot. Null means no import.",
    ),
    "GET /sweep/snapshots": op(
        obj(snapshots=arr(ref("SweepSnapshot")) | {"maxItems": 50}, **_CONTINUATION),
        query=_PAGE,
        description="Recently published snapshots first. The list is empty when no sweep has been saved.",
    ),
    "GET /sweep/possible-calls": op(
        obj(
            calls=arr(
                obj(
                    t=T,
                    freq_hz=_HZ,
                    seconds=nullable(N),
                    type=nullable(S),
                    optional={"item": ref("ItemRef")},
                )
            )
            | {"maxItems": 50},
            start=S,
            after=nullable(S),
        ),
        query={
            "from": required(T),
            "to": required(T),
            "low": required(_HZ),
            "high": required(_HZ),
            "after": S,
            "links": enum("1")
            | {"description": "Include the call's own item reference in each match."},
        },
        description="Time overlap (exclusive end), inclusive centre frequencies in Hz. No association is implied.",
    ),
    "GET /sweep/events": op(
        obj(
            events=arr(
                obj(
                    t=T,
                    kind=S,
                    checked=S,
                    type=nullable(S),
                    radio=nullable(S),
                    level_db=_LEVEL,
                    bandwidth_hz=_LEVEL,
                    optional={"unconfirmed": B},
                )
            )
            | {"maxItems": 20},
            more=B,
        ),
        query={"hz": required(_HZ)},
        description="Exact frequency only. These events have no survey identity.",
    ),
    "GET /sweep/{snapshot}/diff": op(
        obj(
            changes=arr(
                obj(
                    hz=_HZ,
                    type=S,
                    change=enum("new", "vanished", "shifted"),
                    before_count=_COUNT,
                    after_count=_COUNT,
                    radio=nullable(S)
                    | {"description": "Shared receiver used for the level comparison."},
                    power_delta_db=_LEVEL
                    | {"description": "Change in peak level above the floor, in dB."},
                    occupancy_delta=_LEVEL
                    | {"description": "Change in estimated on-air share, as a fraction."},
                )
            )
            | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_DIFF_PAGE | {"baseline": required(UUID)},
        description="Compare visible signals in the two saved sweeps by exact frequency and stored type, not by transmitter. Deltas subtract the baseline from the selected snapshot. Missing or ambiguous measurements are null.",
    ),
    "GET /sweep/{snapshot}/signals": op(
        obj(signals=arr(ref("SweepSignal")) | {"maxItems": 50}, **_CONTINUATION),
        query=_PAGE
        | _RADIOS
        | {
            "scan": enum("both", "main", "sensitive", "new", "compare"),
            "kind": enum("mesh", "digital", "data", "home", "analogue", "carrier"),
            "confidence": S,
            "checked": enum("passed", "failed", "none", "missing"),
            "hidden": enum("show"),
            "type": S,
            "radio": S | {"description": "several or only: followed by a receiver name."},
            "q": S | {"maxLength": 100},
            "low": _HZ,
            "high": _HZ,
            "hz": _HZ,
            "sort": S
            | {
                "pattern": "^-?(frequency|type|confidence|method|check|band|a|b|difference|share|duty|width|first|last)$"
            },
        },
        description="Continue with after and the same filters. Next and offset still work. Both omits sensitive repeats. The high edge is exclusive.",
    ),
    "GET /sweep/{snapshot}/signals/{key}": op(
        obj(
            signal=ref("SweepSignal"),
            neighbours=arr(obj(key=UUID, scan=_SCAN, hz=_HZ, type=S, confidence=nullable(S)))
            | {"maxItems": 12},
            visits=arr(ref("SweepVisit")) | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_PAGE,
    ),
    "GET /sweep/{snapshot}/quiet": op(
        obj(
            quiet=arr(
                obj(
                    centre_hz=I,
                    radio=S,
                    rate_hz=I,
                    usable_hz=I,
                    report=obj(
                        answer=enum("quiet", "faint signal", "not enough data"),
                        recordings=I,
                        expected=I,
                        verdict=nullable(S),
                        carrier_db=_LEVEL,
                        steady_db=_LEVEL,
                        burst_db=_LEVEL,
                        faint=arr(obj(low_hz=I, high_hz=I, over_db=N)),
                    ),
                )
            )
            | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_PAGE | {"sort": _sort("centre", "radio", "rate", "width")},
    ),
    "GET /sweep/{snapshot}/sources": op(
        obj(sources=arr(ref("SweepSource")) | {"maxItems": 50}, **_CONTINUATION),
        query=_PAGE
        | {
            "sort": _sort(
                "recording",
                "state",
                "samples",
                "found",
                "radio",
                "start",
                "centre",
                "seconds",
                "stage",
            )
        },
        description="Omitting sort keeps plan order and its position-based pagination. With sort, the continuation is a row offset; keep the same sort for later pages.",
    ),
    "GET /sweep/{snapshot}/sources/{position}": op(
        obj(
            source=ref("SweepSource"),
            peaks=arr(obj(peak=S, signal=nullable(UUID), hz=I, inside=B)) | {"maxItems": 50},
            next=nullable(S),
        ),
        query={"peak": S},
    ),
    "GET /sweep/{snapshot}/signals/{key}/observations": op(
        obj(
            observations=arr(
                obj(
                    observation=S,
                    recording=I,
                    at=T,
                    radio=S,
                    detail=obj(
                        type=nullable(S),
                        certainty=S,
                        capped=B,
                        disputed=B,
                        examined=B,
                        doubt=nullable(S),
                        hz=_HZ,
                        snr_db=N,
                        bursts=I,
                        duty=N,
                        measurements=nullable(
                            obj(
                                occupied_hz=_LEVEL,
                                burst_s=_LEVEL,
                                repeat_s=_LEVEL,
                                envelope_cv=_LEVEL,
                                carrier_fraction=_LEVEL,
                                deviation_hz=_LEVEL,
                                levels=_LEVEL,
                                line_hz=_LEVEL,
                                line_db=_LEVEL,
                                waveform=arr(S),
                            )
                        ),
                        rivals=arr(S),
                        optional={
                            "signal_disputed": B,
                            "hint": nullable(S),
                            "possible_overload": B,
                        },
                        findings=arr(
                            obj(
                                detector=S,
                                type=nullable(S),
                                certainty=nullable(S),
                                score=_LEVEL,
                                failed=B,
                            )
                        ),
                    ),
                )
            )
            | {"maxItems": 50},
            after=nullable(S),
        ),
        query={"after": S},
        description="Individual observations in import order. Continue with after until null.",
    ),
    "GET /sweep/{snapshot}/plan": op(
        obj(
            plan=arr(
                obj(
                    centre_hz=I,
                    radio=S,
                    stage=nullable(S),
                    start_t=nullable(T),
                    seconds=_LEVEL,
                    lost=_LEVEL,
                    planned=nullable(I),
                    done=nullable(I),
                )
            )
            | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_PAGE
        | {
            "sort": _sort(
                "position", "centre", "radio", "stage", "start", "seconds", "lost", "done"
            )
        },
    ),
    "GET /sweep/{snapshot}/outcomes": op(
        obj(
            position=I,
            total=I,
            centre_hz=I,
            radio=S,
            start_t=nullable(T),
            not_examined=nullable(I),
            outcomes=arr(
                obj(
                    detector=S,
                    stage=enum("slice", "channel"),
                    state=enum(*_OUTCOME_STATES),
                    count=I,
                    fault=nullable(_OUTCOME_FAULT),
                )
            ),
        ),
        query={"slice": I | {"minimum": 1, "maximum": 100000}},
    ),
    "GET /sweep/{snapshot}/outcomes/summary": op(
        obj(
            detectors=arr(
                obj(
                    detector=S,
                    stage=enum("slice", "channel"),
                    recorded=_COUNT,
                    ran=_COUNT,
                    found=_COUNT
                    | {"description": "Slices that ran and recorded at least one finding."},
                    failed=_COUNT,
                    disabled=_COUNT,
                    not_examined=_COUNT,
                    total_count=_COUNT
                    | {"description": "Sum of findings and faults, not a slice count."},
                    faults=arr(_OUTCOME_FAULT) | {"uniqueItems": True},
                )
            )
            | {"maxItems": 50},
            total=_COUNT
            | {"description": "All saved slices, including those with no outcome rows."},
            **_CONTINUATION,
        ),
        query=_PAGE | _OUTCOME_FILTERS,
        description="One row per detector and stage. Filters select rows with at least one matching slice; counts still cover the whole snapshot.",
    ),
    "GET /sweep/{snapshot}/outcomes/slices": op(
        obj(
            slices=arr(
                obj(
                    position=I,
                    centre_hz=_HZ,
                    radio=S,
                    start_t=nullable(T),
                    state=enum(*_OUTCOME_STATES),
                    count=_COUNT,
                    fault=nullable(_OUTCOME_FAULT),
                )
            )
            | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_PAGE
        | _OUTCOME_FILTERS
        | {"detector": required(S | {"minLength": 1, "maxLength": 100})},
        description="Matching outcomes for one detector, in saved slice order.",
    ),
    "GET /sweep/{snapshot}/slices": op(
        obj(
            slices=arr(
                obj(
                    centre_hz=I,
                    radio=S,
                    usable_hz=nullable(I),
                    visits=I,
                    seconds=_LEVEL,
                    floor_db=_LEVEL,
                    gain=_LEVEL,
                    clip=_LEVEL,
                    not_examined=nullable(I),
                    turned_off=nullable(arr(S)),
                )
            )
            | {"maxItems": 50},
            total=I,
            visits=I,
            **_CONTINUATION,
        ),
        query=_PAGE
        | {
            "receiver": S,
            "sort": _sort(
                "centre",
                "radio",
                "width",
                "visits",
                "seconds",
                "floor",
                "gain",
                "clip",
                "not-examined",
            ),
        },
        description="Totals cover all pages for the selected receiver. Clipping is a fraction.",
    ),
    "GET /sweep/{snapshot}/compare": op(
        obj(
            comparison=arr(obj(centre_hz=I, bins=I, difference_db=_LEVEL)) | {"maxItems": 50},
            **_CONTINUATION,
        ),
        query=_PAGE | _RADIOS | {"sort": _sort("centre", "bins", "difference")},
    ),
    "GET /sweep/{snapshot}/growth": op(
        obj(growth=arr(obj(at=T, finds=I)) | {"maxItems": 200}),
    ),
}
