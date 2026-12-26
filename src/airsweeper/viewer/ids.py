"""Public identifiers. A database row number changes on a reload, so none ever leaves the server.

- An item is its event_key: 64 hexadecimal digits. The first 32 are its short key.
- A recording is its uid: 32 hexadecimal digits.
- An identity is scheme:network:value. The network is empty where it is not known.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote
from uuid import UUID

from psycopg import AsyncConnection

from airsweeper.viewer.errors import Problem


def item(text: str) -> str:
    """Check a full or short item key."""
    if not re.fullmatch("[0-9a-f]{32}|[0-9a-f]{64}", text):
        raise Problem("bad_item", "An item key has 32 or 64 hexadecimal digits.")
    return text


def recording(text: str) -> UUID:
    if not re.fullmatch("[0-9a-f]{32}", text):
        raise Problem("bad_recording", "A recording identifier has 32 hexadecimal digits.")
    return UUID(text)


@dataclass(frozen=True, slots=True)
class Identity:
    """A radio, group, pager or device. Part of a URL path needs one more round of quoting."""

    scheme: str
    value: str
    network: str = ""

    def __str__(self) -> str:
        return ":".join(quote(part, safe="") for part in (self.scheme, self.network, self.value))

    @classmethod
    def parse(cls, text: str) -> Identity:
        parts = [unquote(part) for part in text.split(":")]
        if len(parts) != 3 or not parts[0] or not parts[2]:
            raise Problem("bad_identity", "An identity is written as scheme:network:value.")
        return cls(parts[0], parts[2], parts[1])


async def find(conn: AsyncConnection, key: str, within: str = "") -> dict[str, Any]:
    """Every item with this full or short key, optionally in one recording.

    One key can exist in two recordings. "several" then says that the reader must choose.
    """
    key = item(key)
    rows = await conn.execute(
        """SELECT e.event_key,r.uid FROM event e JOIN recording r ON r.id=e.recording_id
        WHERE e.uid=%(short)s AND (%(full)s::text IS NULL OR e.event_key=%(full)s)
            AND (%(within)s::uuid IS NULL OR r.uid=%(within)s)
        ORDER BY r.uid""",
        {
            "short": key[:32],
            "full": key if len(key) == 64 else None,
            "within": recording(within) if within else None,
        },
    )
    items = [{"key": found, "recording": uid.hex} async for found, uid in rows]
    return {"items": items, "several": len(items) > 1}
