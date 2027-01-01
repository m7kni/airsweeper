"""Saved recordings, search coverage and the viewer's live radio proxy."""

from airsweeper import decoder_extra, decoder_kit
from airsweeper.duo_control import MODES
from airsweeper.viewer import embedding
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

_AGE = {"refreshed": nullable(T), "loading": B}
_PERIOD = {"from": T, "to": T}
_SPAN = {name: required(T) for name in _PERIOD}
_WHOLE = I | {"minimum": 0, "maximum": 999_999_999_999_999}
_LIMIT = _WHOLE | {"default": 100, "description": "Clamped to 1 through 200."}
_STATES = ("heard", "silent", "unknown", "failed", "import_failed", "waiting")
_STATE = enum(*_STATES, "media_missing")
_FILTERS = {
    **dict.fromkeys(("min_seconds", "max_seconds", "low", "high", "rate"), _WHOLE),
    "receiver": S,
    "stage": S,
}
_JOBS = ("failed", "import_failed", "stalled", "running", "waiting", "queued", "done")
_PLAN = {"receiver": S, "start": T, "end": T, "low_hz": I, "high_hz": I}
_RECORDING = {
    "recording": REC,
    "receiver": nullable(S),
    "stage": nullable(S),
    "start": T,
    "end": nullable(T),
    "seconds": nullable(N),
    "centre_hz": nullable(I),
    "rate": nullable(I),
    "low_hz": nullable(I),
    "high_hz": nullable(I),
    "rows": I,
    "states": arr(_STATE),
    "plan": either(obj(state=enum("planned"), **_PLAN), obj(state=enum("not_planned", "unknown"))),
}
_CAPTURE = ("format", "gain", "pass_name", "visit", "part", "usable_hz", "scale", "dropped")
_INTERVALS = nullable(arr(arr(N) | {"minItems": 2, "maxItems": 2})) | {
    "description": "Pairs of start and end offsets in seconds. Null means coverage is unknown."
}

_DECODER_TOTALS = {
    **dict.fromkeys(("passed", "failed", "checked_words", "frames"), nullable(I)),
    "peak_db": nullable(N),
    "skipped_minutes": nullable(I)
    | {"description": "Recording minutes with at least one skipped channel for this decoder."},
}
_STORED = {"state": nullable(enum("available", "missing", "changed")), "published": B, "bytes": I}
_COVERAGE = nullable(
    obj(
        clips=nullable(
            obj(
                **_STORED,
                count=I,
                available=I,
                skipped={"type": "object", "additionalProperties": I},
            )
        ),
        spectrum=nullable(obj(**_STORED)),
    )
)
_WINDOW = dict.fromkeys(("first", "stop", "low", "high"), N | {"minimum": 0})
_WINDOW_TEXT = (
    "Omit bounds for the whole recording, or give first and stop in seconds and low and high in Hz."
)
_CHANNEL = {"freq_hz": I, "width_hz": I}

_SETTINGS = {
    "enabled": B,
    "speech": B,
    "allowed": arr(enum(*embedding.TYPES)),
    "daily": I | {"minimum": 1, "maximum": 1_000_000, "description": "Tokens per UTC day."},
}
_MEANING = {"read": arr(ref("SearchTerm")), "filter": ref("Filter"), "hybrid": B}
_OPTIONS = {
    **_SETTINGS,
    "revision": I,
    "spent": I,
    "types": arr(S),
    "model": S,
    "maximum": I,
    "configured": B,
    "dimensions": I,
    "price": N,
    "dollars": N,
    "left": N,
}
_DAY = S | {"format": "date"}
_ROWS = arr(ref("CoverageRow"))
_SPEECH_QUEUE = obj(
    state=enum("current", "too_large", "unavailable"),
    models=arr(obj(model=S, done=I, waiting=I, no_speech=I, failed=I, not_allowed=I)),
    optional={"generation": S | {"pattern": "^[a-f0-9]{32}$"}, "as_of": T},
) | {
    "description": "Work units per registered shared speech model, not word index "
    "coverage. Copies form one unit unless kept separate. Waiting includes retryable failures "
    "and missing copies. Not allowed includes audible calls not yet eligible for work. "
    "Archive totals are exact at as_of, the start of the last successful recount, not live. "
    "The paged drill-down checks live calls again and omits rows that no longer match. "
    "If no generation is ready, totals are available only for small copies with the necessary tables and models."
}
_QUOTE = S | {"description": "Pass the current preview quote unchanged to meaning/index."}
_STAMP = nullable(S) | {"description": "Database timestamp with offset, or null if unknown."}
_DOCUMENT_MATCHES = obj(possible=I, matched=I, percent=nullable(N))

_MODE = enum("am", "nfm", "usb", "lsb", "cw", "wfm")
_WHEN = either(T, enum(""))
_RFGR = I | {"minimum": 0, "maximum": 27}
_IFGR = I | {"minimum": 20, "maximum": 59}
_LIVE = {
    "id": S,
    "radio": S,
    "hz": I,
    "mode": _MODE,
    "centre_hz": I,
    "rate_hz": I,
    "seconds": N,
    "asked": T,
    "state": enum("running", "saving", "complete", "partial", "failed"),
    "optional": {"save_note": S},
    "reason": S,
    "began": _WHEN,
    "ended": _WHEN,
    "recorded_s": N,
    "dropped": nullable(I),
    "parts": arr(S),
}
_PROCESSING = obj(recording=obj(**_LIVE, processing=arr(obj(name=S, state=S))))

SCHEMAS = {
    "Recording": obj(
        **_RECORDING, optional={"media": ref("RecordingMedia"), "coverage": _COVERAGE}
    ),
    "RecordingMedia": obj(state=S, expected=I, missing=I),
    "RecordingJob": obj(
        job=S,
        recording=nullable(REC),
        start=nullable(T),
        seconds=nullable(N),
        state=enum(*_JOBS),
        attempt=I,
        crashes=I,
        seen=nullable(T),
        loaded=nullable(T),
        technical=obj(worker=nullable(S), error=nullable(S), import_error=nullable(S)),
    ),
    "RecordingGap": obj(
        start=T,
        end=T,
        state=enum("not_recorded", "not_loaded", "idle", "unknown"),
        plan=nullable(obj(**_PLAN)),
    ),
    "CoverageRow": obj(
        day=_DAY,
        field=S,
        model=S,
        possible=I,
        ready=I,
        failed=I,
        waiting=I,
        updated=nullable(S) | {"description": "Timestamp with offset, null or empty if unknown."},
    ),
    "LiveRadio": obj(
        radio=S,
        driver=S,
        state=enum("planned", "recording", "listening", "opening", "fault", "free"),
        owner=nullable(enum("plan", "live")),
        hz=nullable(I),
        mode=nullable(_MODE),
        centre_hz=nullable(I),
        rate_hz=nullable(I),
        gain=nullable(N),
        optional={
            "gains": arr(N),
            "rfgr": _RFGR,
            "ifgr": nullable(_IFGR),
            "rf_steps": arr(obj(step=_RFGR, db=I)),
            "initial_reductions": obj(rfgr=_RFGR, ifgr=nullable(_IFGR)),
            "rates": arr(I),
            "usable_hz": nullable(I),
            "width_hz": nullable(I),
            "squelch_dbfs": nullable(N),
            "second": nullable(obj(hz=I, mode=_MODE, width_hz=I, squelch_dbfs=N)),
            "levels": nullable(arr(obj(dbfs=N, squelched=B))),
            "vfo": nullable(B),
            "overload": nullable(B),
        },
        low_hz=nullable(I),
        high_hz=nullable(I),
        recording=nullable(S),
        next_planned=nullable(T),
        warning=nullable(obj(at=T, message=S)),
        reason=S,
    ),
    "LiveRecording": obj(**_LIVE),
}

_QUEUE = nullable({"type": "object", "additionalProperties": I})
_ACTION = {"version": S, "action": enum("pause", "resume", "retry")}
_ASSIGNMENT = {"slot": I, "generation": I, "revision": I, "mode": enum("pinned", "roving")}
_RADIO_SLOT = obj(
    **_ASSIGNMENT,
    current=B,
    centre_hz=nullable(I),
    low_hz=I,
    high_hz=I,
    rates=arr(I),
    usable=N,
    health=enum("online", "degraded", "offline"),
)

OPERATIONS = {
    "GET /operations/decoders": op(
        obj(
            programs=arr(
                obj(
                    program=S,
                    readers=arr(S),
                    source=enum("extra", "installed", "missing"),
                    extra_state=enum(
                        *sorted(decoder_extra.ACTIONS.keys() | decoder_kit.ACTIONS.keys())
                    ),
                    local_kit=B,
                    action=S,
                )
            )
        ),
        description="Read-only status for the viewer service, not for remote workers. Owner only.",
    ),
    "GET /operations/queues": op(
        obj(
            queues=obj(
                viewer=_QUEUE,
                harvest=_QUEUE,
                harvest_control=_QUEUE,
                transcription=_QUEUE,
                embeddings=_QUEUE,
            ),
            jobs=arr(obj(id=UUID, kind=S, **_ACTION)),
        )
    ),
    "POST /operations/jobs/{id}": op(obj(accepted=B), body=obj(**_ACTION)),
    "GET /operations/radios": op(
        obj(
            radios=arr(_RADIO_SLOT),
            writable=B,
            optional={
                "duo": nullable(
                    obj(revision=S, requested=enum(*MODES), started=enum(*MODES), fixed=B, last=B)
                )
            },
        )
    ),
    "POST /operations/duo": op(obj(revision=S), body=obj(revision=S, mode=enum(*MODES))),
    "POST /operations/radios": op(obj(revision=I), body=obj(**_ASSIGNMENT)),
    "GET /calls/grouping-diagnostics": op(
        obj(
            available=B,
            has_windows=nullable(B) | {"description": "Null if the window summary is unavailable."},
            build_version=nullable(I),
            truncated=B,
            histograms=arr(
                obj(
                    mode=S,
                    reason=S,
                    limit_seconds=nullable(N)
                    | {
                        "description": "Cutoff from the build that produced these counts, if known."
                    },
                    buckets=arr(
                        obj(
                            through_seconds=nullable(N)
                            | {
                                "description": "Inclusive upper edge in seconds; null means over 60 s."
                            },
                            count=I | {"minimum": 1},
                        )
                    ),
                )
            ),
        ),
        description="Half-second buckets with observed pauses only. At most 8192 buckets across "
        "complete mode and reason histograms. No individual calls or recordings are returned.",
    ),
    "GET /recordings": op(
        obj(**_AGE, recordings=arr(ref("Recording")), after=nullable(AFTER), unchecked=I),
        query={
            **_PERIOD,
            **_FILTERS,
            "state": _STATE,
            "after": AFTER,
            "limit": _LIMIT,
            "coverage": enum("1"),
            "q": S
            | {
                "maxLength": 100,
                "description": "Part of a receiver or stage name, a recording UUID, a UTC date "
                "(YYYY-MM-DD), or an exact centre frequency in MHz (default) or Hz.",
            },
            "sort": enum("newest", "oldest", "frequency", "longest")
            | {
                "default": "newest",
                "description": "Frequency sorts low to high and longest sorts by descending duration. "
                "Recordings without that field come last.",
            },
            "has_spectrum": enum("0", "1")
            | {
                "description": "Match recordings with (1) or without (0) a selected available catalogue spectrum.",
            },
            "has_clips": enum("0", "1")
            | {
                "description": "Match recordings with (1) or without (0) available clips in the selected catalogue set.",
            },
        },
        description=(
            "Recordings overlapping [from, to). Duration and centre frequency bounds are inclusive. "
            "Use Hz for low, high and rate. Search, sort and catalogue media filters apply before paging. "
            "Keep them unchanged when passing after. Media filters do not open stored files. "
            "With media_missing, unchecked counts storage failures. An empty page can still have a "
            "next page. Give coverage=1 for catalogued media."
        ),
    ),
    "GET /recordings/latest-night": op(
        obj(night=nullable(_DAY)),
        query={
            "last": required(_DAY | {"description": "Latest eligible local evening, inclusive."}),
            "zone": required(S | {"description": "IANA time zone used to find local nights."}),
        },
        description=(
            "A night runs from 18:00 to 08:00 the next day, rounded out to whole UTC hours. "
            "Returns the evening date of the latest night overlapping a recording, or null."
        ),
    ),
    "GET /recordings/choices": op(
        obj(receivers=arr(S), stages=arr(S), rates=arr(I), states=arr(_STATE))
    ),
    "GET /recordings/timeline": op(
        obj(
            **_AGE,
            **_PERIOD,
            until=T,
            receivers=arr(obj(receiver=nullable(S), gaps=arr(ref("RecordingGap")))),
            recordings=arr(ref("Recording")),
            overlaps=arr(obj(start=T, end=T)),
            filtered=B,
            more=B,
        ),
        query={**_SPAN, **_FILTERS, "state": enum(*_STATES)},
        description="At most 8 days. When more is true, narrow the period. "
        "Gaps stop at until and are omitted on filtered timelines.",
    ),
    "GET /recordings/jobs": op(
        obj(
            **_AGE,
            queue=enum("none", "paused", "open"),
            counts=obj(**dict.fromkeys(_JOBS, I)),
            jobs=arr(ref("RecordingJob")),
            after=nullable(AFTER),
            more=B,
        ),
        query={"limit": _LIMIT, "state": enum(*_JOBS), "after": AFTER},
    ),
    "GET /recordings/media": op(
        obj(checked=T, media={"type": "object", "additionalProperties": ref("RecordingMedia")}),
        query={"recording": required(arr(REC) | {"minItems": 1, "maxItems": 200})},
    ),
    "GET /recordings/first-heard": op(
        obj(
            **_AGE, identities=arr(obj(id=S, scheme=S, value=S, name=nullable(S), first=T)), more=B
        ),
        query={**_SPAN, "limit": _LIMIT},
    ),
    "GET /recordings/live": op(obj(live=obj(state=enum("not_set", "available", "off"), checked=T))),
    "GET /recordings/decoders": op(
        obj(
            decoders=arr(
                obj(
                    **_DECODER_TOTALS,
                    name=S,
                    version=S,
                    title=S,
                    recordings=I,
                    error_rate=nullable(N),
                    recording=nullable(REC),
                    found=_INTERVALS,
                )
            ),
            partial=B
            | {
                "description": "True for page totals rather than whole-archive totals, including the last page of a larger archive."
            },
            after=nullable(AFTER),
        ),
        query={"after": AFTER},
        description="Totals by decoder build for up to 4,096 measurements in search-copy order. "
        "A recording may span multiple pages, so do not add recording or skipped-minute counts across pages. "
        "The search copy can change between pages. Error rate is failed divided by passed plus failed. "
        "Found spans are offsets within the measurements on this page for one example recording.",
    ),
    "GET /recordings/{uid}/metadata-ranges": op(
        obj(ranges=arr(obj(**_CHANNEL, first=I, stop=I)), more=B),
        query=_WINDOW,
        description=f"{_WINDOW_TEXT} Returns sample offsets for up to 1,000 intersecting ranges.",
    ),
    "GET /recordings/{uid}/channel-levels": op(
        obj(
            channels=arr(
                obj(
                    **_CHANNEL,
                    total=I,
                    points=arr(
                        obj(
                            first_s=N,
                            last_s=N,
                            noise=nullable(N),
                            mean=nullable(N),
                            peak=nullable(N),
                        )
                    ),
                )
            ),
            more=B,
        ),
        query=_WINDOW,
        description=f"{_WINDOW_TEXT} Returns up to 32 intersecting channels and up to 256 points per channel. "
        "Noise is linear power; mean and peak are dB above noise. Total counts matching points before sampling.",
    ),
    "GET /recordings/{uid}": op(
        obj(
            **_AGE,
            **_RECORDING,
            coverage=_COVERAGE,
            settings=obj(
                **dict.fromkeys(_CAPTURE, nullable(either(S, N, B))),
                optional={"breaks": I, "lost_seconds": N},
            ),
            decoders=arr(
                obj(
                    **_DECODER_TOTALS,
                    name=S,
                    title=S,
                    version=S,
                    rows=I,
                    channels=nullable(I),
                    searched=_INTERVALS,
                    searched_seconds=nullable(N),
                    found=_INTERVALS,
                )
            ),
            job=nullable(ref("RecordingJob")),
            runs=arr(
                obj(result=nullable(S), version=nullable(S), started=nullable(S), ended=nullable(S))
            ),
        ),
    ),
    "GET /coverage": op(
        obj(
            **_OPTIONS,
            summary=B,
            loading=B,
            as_of=_STAMP,
            editable=B,
            rows=_ROWS,
            preview=obj(
                rows=_ROWS,
                words=I,
                tokens=I,
                count=I,
                quote=_QUOTE,
                too_long=B,
                after=nullable(AFTER),
            ),
            replica=nullable(
                obj(
                    as_of=nullable(S)
                    | {"description": "Timestamp, pending, or null for a live count."},
                    models=arr(obj(name=S, dimensions=I, texts=nullable(I))),
                    tokens=I,
                    optional={
                        "matched": I
                        | {"description": "Compatible vectors with a checked passage hash."},
                        "orphaned": I
                        | {
                            "description": "Vectors without a current passage hash. Omitted if the set of passages was sampled."
                        },
                        "incompatible": I
                        | {
                            "description": "Vectors with a checked passage hash but an unknown model or wrong dimensions. Excluded from matched."
                        },
                        "health_as_of": T
                        | {"description": "Snapshot of the complete archive count."},
                        "health_pending": B
                        | {
                            "description": "The worker has not yet published the first scheduled archive count."
                        },
                        "model_health": arr(
                            obj(
                                name=S,
                                dimensions=nullable(I),
                                matched=I,
                                orphaned=I,
                                incompatible=I,
                            )
                        ),
                        "vectors_sampled": B,
                        "passages_sampled": B,
                        "passages": obj(message=_DOCUMENT_MATCHES, transcript=_DOCUMENT_MATCHES)
                        | {
                            "description": "Distinct eligible passages per kind covered by any compatible model."
                        },
                        "documents_sampled": B
                        | {"description": "Legacy alias of passages_sampled."},
                        "documents": obj(message=_DOCUMENT_MATCHES, transcript=_DOCUMENT_MATCHES)
                        | {
                            "description": "Legacy per-kind totals counting repeated passage occurrences."
                        },
                        "document_hashes": obj(
                            message=_DOCUMENT_MATCHES, transcript=_DOCUMENT_MATCHES
                        )
                        | {"description": "Legacy alias of passages."},
                    },
                )
            ),
            optional={
                "recordings": I,
                "counted": I,
                "failures": I,
                "speech_queue": _SPEECH_QUEUE,
            },
        ),
        query={"after": AFTER},
        description="Follow preview.after until it is null before using the quote to index text. "
        "Passage checks are on the first response only. Sampled counts cover only the checked rows. "
        "When health_as_of is set, counts share one complete snapshot and matches require a compatible vector.",
    ),
    "GET /coverage/speech": op(_SPEECH_QUEUE),
    "GET /coverage/gaps": op(
        either(
            obj(loading={"const": True}),
            obj(possible=I, ready=I),
            obj(rows=arr(obj(start=T, end=T, ready=I, unready=I))),
        ),
        query={**_PERIOD, "day": _DAY, "zone": S | {"default": "UTC"}},
        description="Counts cover [from, to). Supply a day and optional IANA zone instead for a "
        "breakdown by local hour, with UTC edges. Try again if the summary is loading.",
    ),
    "POST /meaning/settings": op(
        obj(),
        body=obj(**_SETTINGS, optional={"server": B})
        | {
            "if": {"properties": {"enabled": {"const": True}}},
            "then": {"required": ["server"], "properties": {"server": {"const": True}}},
        },
        description="Set server to true to enable sending to the configured embedding service.",
    ),
    "POST /meaning/index": op(
        obj(indexed=I),
        body=obj(quote=_QUOTE),
        description="A 409 can mean the quote has changed. Fetch coverage again before confirming.",
    ),
    "POST /meaning/query": op(
        either(
            obj(**_OPTIONS, **_MEANING, words=I, tokens=I, query=S),
            obj(
                **_MEANING,
                items=arr(
                    obj(
                        key=KEY,
                        recording=REC,
                        field=S,
                        date=_DAY,
                        passage=S,
                        passage_id=S,
                        count=I,
                        first=T,
                        last=T,
                        channels=arr(I),
                        hearings=arr(obj(key=KEY, recording=REC, t=T, freq_hz=I, field=S, type=S)),
                    )
                ),
                after=nullable(AFTER),
                more=B,
                partial=B,
                period=obj(optional=_PERIOD),
            ),
        ),
        body=obj(
            q=S,
            optional={
                "zone": S,
                "filter": ref("Filter"),
                "send": B | {"default": False},
                "hybrid": B | {"default": True},
                "after": AFTER,
            },
        ),
        description="Reuse a cached query. For new words, preview the cost unless send is true. "
        "By default combine word and vector rankings. Set hybrid to false for vectors alone. "
        "Returns up to 50 different texts. Pass after with the same search for more.",
    ),
    "GET /live/marks": op(
        obj(bands=arr(obj(low=I, high=I, name=S)), signals=arr(obj(hz=I, type=S))),
        query={"low": required(_WHOLE), "high": required(_WHOLE)},
    ),
    "GET /events": op(
        S,
        media="text/event-stream",
        description="Ready and alert carry an unread count. Job carries progress for the newest 20 jobs. "
        "Arrival and recording prompt a list or recording strip check. Poll while disconnected.",
    ),
    "GET /live": op(
        obj(
            available=B,
            reason=S,
            checked=T,
            radios=arr(ref("LiveRadio")),
            recordings=arr(ref("LiveRecording")),
            optional={"warning_s": N, "longest_s": N, "live_streams": B},
        ),
        description="If unavailable, both lists are empty. Live commands accept up to 4096 bytes of JSON.",
    ),
    "GET /live/radios/{radio}/events": op(
        S,
        media="text/event-stream",
        description=(
            "Each event carries JSON. Status gives a LiveRadio. Spectrum gives low_hz, high_hz and "
            "db in frequency order. Warning gives seconds, at and message. Released gives reason and "
            "planned. Reconnect after lost."
        ),
    ),
    "GET /live/radios/{radio}/sound": op(
        BINARY,
        media="audio/wav",
        description="Tune first. This stream carries 16 bit mono PCM until the radio is released.",
    ),
    "POST /live/radios/{radio}/tune": op(
        ref("LiveRadio"),
        description="For SDRplay omit numeric gain. Set rfgr and ifgr together, or only rfgr with IF AGC. "
        "The applied ifgr is null under IF AGC. rf_steps lists approximate dB at the radio centre.",
        body=either(
            obj(
                hz=N | {"minimum": 1, "maximum": 100_000_000_000},
                mode=_MODE,
                optional={
                    "gain": nullable(either(N | {"minimum": -200, "maximum": 200}, enum("auto"))),
                    "rfgr": _RFGR,
                    "ifgr": _IFGR,
                    "width_hz": I,
                    "slot": I | {"minimum": 0, "maximum": 1},
                    "squelch_dbfs": N | {"minimum": -160, "maximum": 0},
                },
            ),
            obj(slot=I | {"const": 1}, remove=B | {"const": True}),
        ),
    ),
    "POST /live/radios/{radio}/release": op(ref("LiveRadio"), body=obj()),
    "POST /live/radios/{radio}/record": op(
        obj(recording=ref("LiveRecording"), next_planned=nullable(T)),
        body=obj(optional={"seconds": nullable(N | {"minimum": 1})}),
        description="The longest_s value from /live is both the maximum and the default.",
    ),
    "GET /live/recordings/{id}": op(_PROCESSING),
    "GET /live/recordings/{id}/saved": op(
        obj(recordings=arr(REC)),
        description="Recording keys for the parts of the live pass already imported, in time order.",
    ),
    "POST /live/recordings/{id}/stop": op(_PROCESSING, body=obj()),
}

for _path in ("radios/{radio}/release", "radios/{radio}/record", "recordings/{id}/stop"):
    OPERATIONS[f"POST /live/{_path}"]["requestBody"]["required"] = False
