"""Shared read positions for the owner's searches."""

from airsweeper.viewer.openapi.schema import (
    KEY,
    REC,
    SEARCH,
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

_NAME = S | {"minLength": 1, "maxLength": 120}
_MATCH = {"key": KEY, "rec": REC}
SCHEMAS = {
    "FollowReport": obj(
        loading=B,
        refreshed=nullable(T),
        name=_NAME,
        marker=S,
        marked=nullable(T),
        last=nullable(T),
        new=I,
        calls=I,
        late=I,
        participants=arr(obj(id=S, scheme=S, value=S, name=nullable(S))) | {"maxItems": 12},
        total_participants=I,
        week=arr(obj(date=S | {"format": "date"}, count=I)) | {"minItems": 7, "maxItems": 7},
        unseen_calls=I,
        audible_calls=I,
        queue=arr(obj(**_MATCH)) | {"maxItems": 100},
        items=arr(obj(**_MATCH, kind=S, t=T, late=B)) | {"maxItems": 20},
    ),
}

OPERATIONS = {
    "GET /follows": op(obj(follows=arr(obj(id=UUID, name=_NAME)) | {"maxItems": 50})),
    "POST /follows": op(
        obj(id=UUID),
        status=201,
        body=obj(name=_NAME, optional=SEARCH | {"filter": either(ref("Filter"), S)}),
        description="Supply a non-empty search. The owner can follow up to 50 searches.",
    ),
    "GET /follows/{id}": op(
        ref("FollowReport"),
        description="Reading leaves the shared position unchanged. Late imports predate the last mark. "
        "Use rec as the recording parameter for playback.",
    ),
    "POST /follows/{id}/seen": op(
        obj(marked=T),
        body=obj(marker=S),
        responses={
            "409": response(ref("Error"), description="Stale snapshot. Refresh the report."),
            "410": response(ref("Error"), description="Expired marker. Refresh the report."),
        },
    ),
    "DELETE /follows/{id}": op(obj()),
}
