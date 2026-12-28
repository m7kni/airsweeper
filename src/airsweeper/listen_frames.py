"""Project control filters alongside the worker's JSON, never in place of it."""

import re
from typing import NamedTuple


class FrameColumns(NamedTuple):
    """Extra COPY columns for a frame. A null code means no usable numeric value."""

    slot: int | None
    colour: int | None
    opcode: int | None
    manufacturer: int | None
    grant: bool
    service: str | None


def _code(value: object) -> int | None:
    # Some readers supply decimal text. Never round a float, count a JSON boolean
    # as a slot, or let an outlying code overflow a PostgreSQL smallint.
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 32767 else None


def frame_columns(frame_type: str | None, fields: dict) -> FrameColumns:
    """Project one normalised frame from listen_search, before JSON serialisation.

    Keep both the old flat fields and the nested reader result intact for detail,
    copies and digest comparisons. Follow viewer.refresh.trunked.field and ACTIVITY:
    a null decoded value falls back to the outer one, but zero is authoritative.
    """
    decoded = fields.get("decoded", {})
    if not isinstance(decoded, dict):
        raise TypeError("expected decoded fields")

    def field(name: str):
        value = decoded.get(name)
        return fields.get(name) if value is None else value

    opcode = field("opcode")
    manufacturer = field("manufacturer")
    service = field("service")
    grant = (
        frame_type == "GTC"
        or field("grant") is not None
        or field("grants") is not None
        or (
            frame_type == "tsbk"
            and str(manufacturer) == "0"
            and str(opcode) in ("0", "2", "3", "4")
        )
        or any(
            isinstance(value, str) and re.search(r"\bgrant\b", value, re.IGNORECASE)
            for value in (frame_type, service, field("message"))
        )
    )
    return FrameColumns(
        _code(field("slot")),
        _code(field("colour")),
        _code(opcode),
        _code(manufacturer),
        grant,
        service if isinstance(service, str) else None,
    )
