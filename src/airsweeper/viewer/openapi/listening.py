"""Blind questions omit the model names. Only the report identifies answers and sources."""

from airsweeper.viewer.openapi.common import stream
from airsweeper.viewer.openapi.schema import (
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
    nullable,
    obj,
    op,
    ref,
    response,
)

_KIND = enum("transcript", "words", "sound", "ratings")
_SEED = I | {"minimum": 0, "maximum": 4294967295}
_TEST = {
    "id": UUID,
    "name": S,
    "kind": _KIND,
    "made": T,
    "revision": UUID,
    "archived": B,
    "total": I,
    "done": I,
}
_PLACE = I | {"minimum": 1}
_SIMPLE = {"verdict": enum("skip", "same", "none", "no_speech")}
_BEST = {"verdict": enum("best"), "choice": I | {"minimum": 0}}
_RATING = nullable(I | {"minimum": 0, "maximum": 2})
_RATINGS = {"verdict": enum("ratings"), "comfort": _RATING, "clarity": _RATING}
_WORDS = {"verdict": enum("words"), "text": S | {"maxLength": 4000}}
_QUESTION = {"place": _PLACE, "revision": UUID}
_SCORES = {
    "model": S,
    "offered": I,
    "best": I,
    "exact": I,
    "words": I,
    "errors": I,
    "comfort": I,
    "clarity": I,
}
_CONFLICT = {
    "409": response(ref("Error"), description="Reload the current question before answering again.")
}
SCHEMAS = {
    "ListeningTest": obj(**_TEST),
    "ListeningRound": obj(
        place=_PLACE,
        mode=S,
        snr_db=nullable(N),
        key=nullable(KEY),
        recording=nullable(REC),
        source_number=nullable(I),
        choices=arr(
            obj(
                models=arr(S),
                optional={"text": S, "versions": {"type": "object", "additionalProperties": S}},
            )
        ),
        answer=either(
            obj(**_SIMPLE),
            obj(**_BEST, exact=B),
            obj(**_RATINGS),
            obj(**_WORDS, words=I, errors=arr(I)),
        ),
        answered=T,
        reference=S,
    ),
}
OPERATIONS = {
    "GET /listening": op(obj(tests=arr(ref("ListeningTest")), editable=B)),
    "GET /listening/leaderboard": op(
        obj(models=arr(obj(model=S, version=S, words=I, errors=I, decisions=I, wins=I)))
    ),
    "GET /listening/{id}/benchmark": op(
        BINARY, media="application/zip", query={"mode": S, "min_snr": N, "max_snr": N}
    ),
    "POST /listening/pool": op(
        obj(selection=UUID),
        status=201,
        body=either(
            obj(items=PICKED),
            obj(optional={**SEARCH, "marker": nullable(S), "conversations": B}),
        ),
    ),
    "GET /listening/pool/{selection}": op(obj(calls=I, models=arr(S), versions=arr(S))),
    "POST /listening": op(
        obj(id=UUID),
        status=201,
        body=obj(
            selection=UUID,
            kind=_KIND,
            size=I | {"minimum": 1, "maximum": 200},
            optional={
                "name": S | {"maxLength": 100},
                "seed": _SEED,
                "options": arr(S | {"minLength": 1}) | {"maxItems": 9, "uniqueItems": True},
            },
        ),
        description="Choose at least two models for transcript or three versions for sound and ratings.",
    ),
    "GET /listening/{id}": op(
        obj(**_TEST, optional={"place": _PLACE, "available": B, "texts": arr(S)})
    ),
    "POST /listening/{id}/answer": op(
        obj(saved=B),
        body=either(
            obj(**_QUESTION, **_SIMPLE),
            obj(**_QUESTION, **_BEST, optional={"exact": B}),
            obj(**_QUESTION, **_RATINGS),
            obj(**_QUESTION, **_WORDS),
        ),
        description="Places and audio slots start at one. Choices and ratings start at zero. A tied rating is null.",
        responses=_CONFLICT,
    ),
    "POST /listening/{id}/undo": op(obj(saved=B), body=obj(revision=UUID), responses=_CONFLICT),
    **stream("/listening/{id}/{place}/audio/{slot}", "audio/mpeg", "audio/wav"),
    "POST /listening/{id}/promote": op(
        obj(count=I, change=nullable(UUID)),
        body=obj(revision=UUID),
        responses=_CONFLICT,
        description="Create one undoable set of transcript corrections without replacing existing edits.",
    ),
    "GET /listening/{id}/results": op(
        obj(
            **_TEST,
            seed=nullable(_SEED),
            editable=B,
            rounds=arr(ref("ListeningRound")),
            models=arr(obj(**_SCORES)),
            groups=arr(obj(**_SCORES, mode=S, strength=S)),
            verdicts={"type": "object", "additionalProperties": I},
            confidence=arr(S),
        ),
        query={"export": S},
        description="Include export to download the report. Only answered rounds are shown.",
    ),
}
