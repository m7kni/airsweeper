"""Owner edits, automatic tags and background work, including the two export formats."""

from airsweeper.viewer import content
from airsweeper.viewer.openapi.schema import (
    ANY,
    BINARY,
    KEY,
    PICKED,
    REC,
    SEARCH,
    UUID,
    B,
    I,
    N,
    S,
    T,
    arr,
    either,
    enum,
    file_ranges,
    nullable,
    obj,
    op,
    ref,
    response,
)

_STATES = ("waiting", "running", "done", "failed", "cancelled")
JOB_FIELDS = {
    "id": UUID,
    "kind": S,
    "state": enum(*_STATES),
    "progress": I,
    "total": nullable(I),
    "result": {"description": "Job-specific JSON, or null if there is no result."},
    "error": nullable(S),
    "made": T,
    "started": nullable(T),
    "finished": nullable(T),
}
_HISTORY = {
    "id": UUID,
    "at": T,
    "source": S,
    "edit": either(
        obj(kind=S, subject=S, value=ANY, optional={"tag": S, "was": ANY}),
        obj(kind=enum("link")),
        obj(kind=enum("rule", "veto"), name=S, version=I, optional={"removed": B}),
    ),
    "job": nullable(UUID),
    "summary": S,
    "counts": obj(total=I, done=I, unchanged=I, undone=I, held=I, failed=I),
    "attempts": arr(obj(at=T, action=enum("undo", "redo"), changed=I, left=I)),
}
CHANGE_FIELDS = {
    **_HISTORY,
    "changes": arr(
        obj(
            item=nullable(obj(key=KEY, recording=REC, t=T, freq_hz=I, type=S)),
            kind=S,
            subject=S,
            before=ANY,
            after=ANY,
            result=enum("done", "unchanged", "undone"),
            problem=nullable(S),
        )
    ),
    "failures": arr(obj(key=KEY, recording=REC, problem=S, current=ANY)),
}
_LIMIT = I | {"minimum": 0, "default": 100, "description": "Capped at 500."}
_SKIP = I | {"minimum": 0, "default": 0, "maximum": 999999999}
_QUEUED = obj(id=UUID, job=UUID)
_TURN = {
    "202": response(_QUEUED, description="Poll the job, then read the change."),
    "409": response(ref("Error"), description="Cannot undo or redo now, or idempotency_conflict."),
}
_ITEMS = arr(obj(key=KEY, optional={"recording": REC})) | {"maxItems": 200}
_TARGET = {"items": _ITEMS, "selection": UUID, "was": ANY}
_ON_ITEMS = {
    "anyOf": [
        {"required": ["selection"]},
        {"required": ["items"], "properties": {"items": {"minItems": 1}}},
    ]
}
_FLAG = nullable({"const": True})
_TAG = obj(
    id=UUID,
    name=S,
    manual=B,
    automatic=B,
    rules=nullable(arr(obj(id=UUID, name=S, version=I))),
)
_NAME = S | {"minLength": 1, "maxLength": 120}
_FILTERS = {
    "type": "object",
    "propertyNames": {"minLength": 1, "not": {"enum": ["item", "rec", "tab", "sort"]}},
    "additionalProperties": arr(S),
    "description": "Viewer address fields, each with its list of values.",
}
_SAVED = {"name": _NAME, "filters": _FILTERS}
_TAG_ACTION = enum("rename", "merge", "delete")
_TAG_OPTIONS = {"name": _NAME, "target": UUID}
_RULE = {"name": _NAME, "tag": _NAME, "enabled": B}
_DRAFT = {
    **_RULE,
    "search": obj(optional=SEARCH | {"filter": either(ref("Filter"), S)}),
}
_OPTIONS = {
    "version": I | {"default": 0, "description": "Current saved version, zero for a new rule."},
    "filters": _FILTERS,
    "after": S
    | {"description": "Pass after from the chosen preview list with the rule id and token."},
}
_LIST = obj(
    count=I,
    more=B,
    after=nullable(S),
    items=arr(obj(key=KEY, recording=REC, kind=S, t=T, freq_hz=I, shared=B)),
)
_FORMAT = enum("json", "csv", "jsonl", "pcapng")
_WHO = {"id": S, "scheme": S, "value": S, "name": nullable(S)}
_ROW = obj(
    key=KEY,
    state=enum("present", "moved"),
    moved_to=nullable(KEY),
    time=T,
    seconds=nullable(N),
    kind=S,
    type=nullable(S),
    type_title=S,
    family=nullable(S),
    frame_type=nullable(S),
    freq_hz=I,
    bandwidth_hz=nullable(N),
    snr_db=nullable(N),
    level_db=nullable(N),
    checked=S,
    encrypted=B,
    protection=enum(*content.TIERS),
    header_only=B,
    sample_start=nullable(I),
    position=nullable(
        obj(
            latitude=N,
            longitude=N,
            altitude_m=nullable(N),
            speed_kmh=nullable(N),
            course_deg=nullable(N),
            format=S,
            time=T,
            sender=nullable(obj(**_WHO)),
        )
    ),
    identities=arr(obj(**_WHO, role=S, first_heard=nullable(T), last_heard=nullable(T))),
    measurements={
        "type": "object",
        "additionalProperties": obj(value=nullable(N), unit=nullable(S), of=nullable(obj(**_WHO))),
    },
    texts={"type": "object", "additionalProperties": S},
    transcripts={
        "type": "object",
        "additionalProperties": either(
            obj(state=S, text=S),
            obj(
                version=S,
                state=S,
                language=nullable(S),
                text=nullable(S),
                score=nullable(N),
                failure=nullable(S),
                segments=arr(ANY),
            ),
        ),
    },
    call=nullable(obj(status=S, slot=nullable(I), colour=nullable(I), audio_seconds=nullable(N))),
    conversation=nullable(
        obj(
            key=S,
            version=I,
            reason=S,
            uncertain=B,
            start=nullable(T),
            end=nullable(T),
            ordinal=I,
            speaker=nullable(S),
            gap_seconds=nullable(N),
            limit_seconds=N,
            copy_of=nullable(KEY),
        )
    ),
    signal=nullable(
        obj(
            modulation=nullable(S),
            symbol_rate=nullable(N),
            deviation_hz=nullable(N),
            sync=nullable(S),
            frame_bits=nullable(I),
            repeat_seconds=nullable(N),
            detail=ANY,
            group=nullable(S),
            group_note=nullable(S),
            occupied_hz=nullable(N),
            line_hz=nullable(N),
            layout=nullable(S),
            evidence=nullable(S),
        )
    ),
    fields=ANY,
    raw_hex=nullable(S),
    tags=arr(S),
    favourite=B,
    note=nullable(S),
    recording=obj(
        uid=REC,
        radio=nullable(S),
        stage=nullable(S),
        start=T,
        seconds=nullable(N),
        centre_hz=nullable(I),
        rate_hz=nullable(I),
        setup=ANY,
    ),
    decoder=obj(
        name=S,
        version=S,
        source_key=nullable(S),
        copied=nullable(T),
        rows=nullable(I),
        runs=arr(
            obj(
                program=nullable(S),
                version=nullable(S),
                started=nullable(T),
                ended=nullable(T),
                result=nullable(S),
            )
        ),
    ),
    corrections={
        "type": "object",
        "additionalProperties": obj(original=ANY, corrected=ANY, at=nullable(T)),
    },
    links=obj(
        item=S,
        audio=nullable(S),
        clips=nullable(S),
        spectrum=nullable(S),
        receptions=nullable(arr(obj(key=KEY, recording=REC, preferred=B, match=S))),
    ),
    optional={"key_source": nullable(S)},
)

SCHEMAS = {
    "NameCandidate": obj(
        id=UUID,
        name=nullable(_NAME),
        source=S,
        version=S,
        context_only=B,
        against=arr(S),
        optional={"imported_at": T},
        **{"for": arr(S)},
    ),
    "NameSuggestion": obj(
        subject=S,
        uses=I,
        frames=I,
        name=nullable(S),
        possible=nullable(S),
        count=I,
        optional={"candidates": arr(ref("NameCandidate"))},
    ),
    "Job": obj(**JOB_FIELDS),
    "HistoryEntry": obj(**_HISTORY),
    "Change": obj(**CHANGE_FIELDS),
    "Turn": obj(**CHANGE_FIELDS, retry=B),
    "Edit": either(
        obj(kind=enum("tag"), value=_FLAG, tag=S, optional=_TARGET) | _ON_ITEMS,
        obj(kind=enum("favourite"), value=_FLAG, optional=_TARGET) | _ON_ITEMS,
        obj(kind=enum("note"), value=nullable(S), optional=_TARGET) | _ON_ITEMS,
        obj(kind=enum("correction"), subject=S, value=ANY, optional=_TARGET) | _ON_ITEMS,
        obj(
            kind=enum("boundary"),
            items=_ITEMS | {"minItems": 1, "maxItems": 1},
            value=nullable(either(enum("start"), obj(key=KEY, recording=REC))),
            was=ANY,
            optional={"confirm": B},
        ),
        obj(kind=enum("signal_group"), value=nullable(UUID), optional=_TARGET) | _ON_ITEMS,
        obj(
            kind=enum("name", "group_name", "entity"),
            subject=S,
            value=nullable(S),
            optional={"was": nullable(S), "items": _ITEMS},
        ),
    ),
    "SavedSearch": obj(id=UUID, **_SAVED, sort=nullable(S)),
    "Rule": obj(**_RULE, id=UUID, version=I, filters=_FILTERS, filter=ref("Filter"), zone=S),
    "RuleResult": obj(
        rule=ref("Rule"),
        lists=obj(add=_LIST, remove=_LIST, already=_LIST, excluded=_LIST),
        token=S,
        change=nullable(UUID),
    ),
    "Export": obj(
        id=UUID,
        state=enum(*_STATES, "expired"),
        format=_FORMAT,
        items=I,
        written=I,
        share=N,
        message=nullable(S),
        made=T,
        until=nullable(T),
        bytes=nullable(I),
        skipped=I
        | {
            "description": "Frames skipped for a PCAPNG export because they had no usable clear raw bytes."
        },
        name=S,
        file=nullable(S),
    ),
    "ExportRow": either(
        _ROW, obj(key=KEY, state=enum("gone"), moved_to={"type": "null"}, recording=obj(uid=REC))
    ),
}

_DOWNLOAD = op(
    obj(export=obj(version=I, made=T, items=I), items=arr(ref("ExportRow"))),
    description="The chosen format is fixed when you start the export. Files expire after a day.",
    headers={"Content-Disposition": {"schema": S}},
    responses={
        "409": response(ref("Error"), description="The export is still running or has changed."),
        "410": response(ref("Error"), description="No file remains or an item is now encrypted."),
    },
)
_DOWNLOAD["responses"]["200"]["content"]["text/csv"] = {"schema": S}
_DOWNLOAD["responses"]["200"]["content"]["application/x-ndjson"] = {"schema": S}
_DOWNLOAD["responses"]["200"]["content"]["application/x-pcapng"] = {"schema": BINARY}

OPERATIONS = {
    "GET /changes": op(
        obj(changes=arr(ref("HistoryEntry")), after=nullable(UUID)),
        query={"after": UUID, "limit": _LIMIT},
    ),
    "POST /changes": op(
        ref("Change"),
        body=ref("Edit"),
        description=(
            "Use null to remove a value. Send the field or identity in subject, and the old value "
            "in was when replacing text or a correction. A selection queues a job and defaults to "
            "the values seen when frozen. Otherwise send up to 200 items. Include recording to "
            "resolve an ambiguous key. Names apply to an identity or group without items. "
            "For entity use the identity as subject and the shared station name as value. "
            "For group_name put the group UUID in subject. For signal_group put it in value. "
            "For boundary, send one call, its boundary in was (null if absent), and start or "
            "the earlier call's key and recording in value. After confirm_join, ask before "
            "resending with confirm true."
        ),
        responses={
            "202": response(obj(id=UUID, job=UUID, replaces=I)),
            "409": response(
                ref("Error"),
                description="Ambiguous key, conflicting edit (compare yours and current), or idempotency_conflict.",
            ),
        },
    ),
    "GET /changes/{id}": op(
        ref("Change"),
        query={
            "held": S | {"description": "If present, show only changes left by undo or redo."},
            "skip": _SKIP,
            "failure_skip": _SKIP,
            "limit": _LIMIT,
        },
    ),
    "POST /changes/undo": op(either(ref("Turn"), obj(id={"type": "null"})), responses=_TURN),
    "POST /changes/{id}/undo": op(ref("Turn"), responses=_TURN),
    "POST /changes/{id}/redo": op(ref("Turn"), responses=_TURN),
    "POST /changes/{id}/retry": op(_QUEUED, status=202),
    "GET /edits/tags": op(
        obj(tags=arr(obj(id=UUID, name=S, optional={"items": I})), writable=B),
        query={"names": enum("1")},
        description="Supply names=1 for the first 50 names without item counts.",
    ),
    "POST /edits/tags/{id}/preview": op(
        obj(
            token=S,
            action=_TAG_ACTION,
            old=S,
            new=nullable(S),
            target=nullable(UUID),
            items=I,
            references=I,
        ),
        body=obj(action=_TAG_ACTION, optional=_TAG_OPTIONS),
        description="Rename with name, merge into target, or delete an unreferenced tag.",
    ),
    "POST /edits/tags/{id}/save": op(
        obj(change=UUID),
        body=obj(action=_TAG_ACTION, token=S, optional=_TAG_OPTIONS),
        description="Repeat the preview with its token. Shared changes cannot be undone in parts.",
    ),
    "GET /edits/names": op(obj(names=arr(obj(id=S, scheme=S, network=S, value=S, name=S)))),
    "GET /edits/suggestions": op(
        obj(writable=B, suggestions=arr(ref("NameSuggestion")), optional={"more": B}),
        query={
            "subject": S,
            "match": arr(S),
            "source": S | {"maxLength": 200},
            "support": enum("name", "context"),
            "review": enum("yes"),
        },
        description=(
            "Open targets in order of usage. Give subject for the evidence on one target "
            "or repeat match for identities and channel:protocol:hz tunings. Matches can "
            "include a saved name. A possible name alone is never a fact. Review requests "
            "can filter by a source substring and by name or background support. They "
            "include the import time when known, and show at most 200 targets or candidates."
        ),
    ),
    "GET /edits/suggestions/overview": op(
        obj(open_count=I, optional={"more": B}),
        description="Count open candidates. More means there are over 10,000.",
    ),
    "GET /edits/suggestions/preview": op(
        obj(calls=arr(obj(key=KEY, recording=REC, t=T, freq_hz=I, withheld=B, text=nullable(S)))),
        query={"subject": S},
        description="Give an open channel subject. Returns up to five recent calls at its tuning, "
        "with a short transcript only for clear, unrestricted calls.",
    ),
    "POST /edits/suggestions/refuse": op(
        obj(refused=I),
        body=obj(ids=arr(UUID) | {"minItems": 1, "maxItems": 200, "uniqueItems": True}),
        description="Refuse these open candidates without changing names. A stale ID aborts the batch.",
        responses={"409": response(ref("Error"), description="Already decided or replaced.")},
    ),
    "POST /edits/suggestions/{id}": op(
        either(ref("Change"), obj(refused={"const": True})),
        body=either(
            obj(action=enum("accept"), optional={"value": _NAME}), obj(action=enum("refuse"))
        ),
        description="Accept a candidate, optionally edited, or refuse its evidence. Refresh on 409.",
        responses={"409": response(ref("Error"), description="Already decided or replaced.")},
    ),
    "GET /edits/items/{key}": op(
        either(
            obj(available={"const": False}),
            obj(
                available={"const": True}, writable=B, tags=arr(_TAG), note=nullable(S), favourite=B
            ),
        ),
        query={"recording": REC},
    ),
    "GET /edits/corrections": op(
        obj(items=arr(obj(key=KEY, recording=REC, kind=S, freq_hz=I, t=T, count=I)))
    ),
    "POST /edits/selection": op(obj(selection=UUID, items=I), body=obj(items=PICKED)),
    "GET /edits/review": op(
        obj(
            items=arr(
                obj(
                    key=KEY,
                    recording=REC,
                    kind=S,
                    protocol=nullable(S),
                    freq_hz=I,
                    t=T,
                    sample=nullable(I),
                    reason=nullable(S),
                    edits=arr(S),
                )
            )
        )
    ),
    "POST /edits/review": op(
        obj(item=ref("ItemRef"), action=enum("keep", "link")),
        body=either(
            obj(item=ref("ItemRef"), action=enum("keep")),
            obj(item=ref("ItemRef"), action=enum("link"), to=ref("ItemRef")),
        ),
    ),
    "GET /edits/saved-searches": op(obj(searches=arr(ref("SavedSearch")))),
    "POST /edits/saved-searches": op(
        obj(**CHANGE_FIELDS, saved=ref("SavedSearch")),
        body=obj(**_SAVED, optional={"sort": nullable(S)}),
        status=201,
    ),
    "GET /edits/saved-searches/{id}": op(ref("SavedSearch")),
    "DELETE /edits/saved-searches/{id}": op(
        ref("Change"), body=obj(**_SAVED, optional={"sort": nullable(S), "id": UUID})
    ),
    "POST /edits/saved-searches/{id}/rename": op(
        obj(**CHANGE_FIELDS, saved=ref("SavedSearch")),
        body=obj(name=_NAME, previous=obj(**_SAVED, sort=nullable(S), optional={"id": UUID})),
        description=(
            "Send the displayed search as previous, including sort (null if unset). "
            "If supplied, its id must match the address. Only the name changes. Undo through History."
        ),
        responses={
            "404": response(ref("Error"), description="Saved search no longer exists."),
            "409": response(ref("Error"), description="Saved search changed. Read it again."),
        },
    ),
    "GET /jobs": op(
        obj(
            jobs=arr(obj(**JOB_FIELDS, optional={"file": S, "cancellable": B})) | {"maxItems": 100},
            optional={
                "available": B | {"description": "False if the viewer job store is not installed."},
                "writable": B,
                "actions": arr(
                    obj(id=UUID, kind=S, action=enum("pause", "resume", "retry"), version=S)
                ),
            },
        ),
        query={"controls": enum("1")},
        description="Supply controls=1 for available controls and links to kept exports. "
        "The exports route still checks that each file is available and safe to download.",
    ),
    "GET /jobs/{id}": op(ref("Job")),
    "POST /jobs/{id}/cancel": op(ref("Job")),
    "GET /rules": op(obj(rules=arr(ref("Rule")), writable=B)),
    "POST /rules/preview": op(
        ref("RuleResult"),
        body=obj(**_DRAFT, optional=_OPTIONS | {"id": UUID, "token": S}),
    ),
    "POST /rules/save": op(
        ref("RuleResult"),
        body=obj(**_DRAFT, id=UUID, token=S, optional=_OPTIONS),
        description="Repeat your draft with the preview's rule id and token. Preview again on 409.",
    ),
    "DELETE /rules/{id}": op(
        obj(change=UUID),
        body=obj(version=I),
        description="Remove a disabled rule at its displayed version. Undo through History.",
    ),
    "POST /rules/{id}/exclude": op(
        obj(change=UUID),
        body=obj(tag=UUID, item=ref("ItemRef"), version=I),
    ),
    "POST /exports": op(
        ref("Export"),
        status=202,
        body=either(obj(format=_FORMAT, selection=UUID), obj(format=_FORMAT, items=PICKED)),
        description="Start a CSV, JSON, JSONL or PCAPNG export of a frozen selection or named items. "
        "PCAPNG keeps only clear raw frames and records skipped frames in skipped.",
    ),
    "POST /exports/packets": op(
        obj(selection=UUID, items=I),
        body=obj(
            optional={
                "sort": enum("newest", "oldest", "frequency", "strongest"),
                "type": S,
                "check": enum("passed", "failed", "none"),
                "tag": S,
                "symbol_rate": S,
                "tolerance": S,
                "variant": S,
                "address": S,
                "path": S,
                "receiver": S,
                "payload_checked": enum("true", "false", "absent", "unknown"),
                "freq": S,
                "encrypted": enum("true", "false"),
                "protection": enum(*content.TIERS),
                "from": S,
                "to": S,
                "q": S
                | {"description": "Words to find in clear decoded fields, text or protocol."},
                "id": S | {"description": "A whole identity or its value."},
                "snr_min": S | {"description": "Minimum signal-to-noise ratio in dB."},
            }
        )
        | {
            "patternProperties": {
                "^field\\.": S
                | {
                    "description": "Decoder field equality or numeric comparison: name, "
                    "name>=N, name>N, name<=N or name<N."
                }
            }
        },
        description="Freeze every packet that matches the packet filters into a selection for an export.",
    ),
    "GET /exports/{id}": op(ref("Export")),
    "GET /exports/{id}/check": op(ref("Export")),
    "GET /exports/{id}/file": file_ranges(_DOWNLOAD),
}

for _path in ("/changes", "/changes/undo", "/changes/{id}/undo", "/changes/{id}/redo"):
    OPERATIONS[f"POST {_path}"]["parameters"].append(
        {
            "in": "header",
            "name": "Idempotency-Key",
            "required": False,
            "schema": S | {"pattern": "^[A-Za-z0-9._~-]{1,128}$"},
            "description": "Choose a fresh key per write. For 24 hours the same path and JSON "
            "return the original successful status and reply, including any job. Reusing this "
            "key elsewhere in the edit store or with different content gives 409 idempotency_conflict.",
        }
    )
