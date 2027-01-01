"""Read the owner's private review. Only the normal name edit can give anything a name."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from airsweeper.listen_search import private
from airsweeper.viewer import ids
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.paging import stamp


def _text(value: Any, limit: int = 500) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > limit
        or not value.isprintable()
    ):
        raise ValueError(f"expected one line of up to {limit} characters")
    return value.strip()


def _number(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("expected a non-negative whole number")
    return value


def _channel(value: Any) -> str:
    if not isinstance(value, dict) or set(value) != {"protocol", "hz"}:
        raise ValueError("a channel needs protocol and hz")
    protocol = _text(value["protocol"], 64)
    hz = _number(value["hz"])
    if not hz or not re.fullmatch("[a-z0-9][a-z0-9_.-]*", protocol):
        raise ValueError("check the protocol and frequency in Hz")
    return str(ids.Identity("channel", str(hz), protocol))


def _subject(row: dict) -> str:
    if "channel" in row and "identity" not in row:
        return _channel(row["channel"])
    if "identity" in row and "channel" not in row and "tunings" not in row:
        text = _text(row["identity"], 400)
        try:
            who = ids.Identity.parse(text)
        except Problem as error:
            raise ValueError("expected scheme:network:value") from error
        if (
            who.scheme != "channel"
            and str(who) == text
            and all(part.isprintable() for part in (who.scheme, who.network, who.value))
        ):
            return text
    raise ValueError("give one channel or one public identity")


def _reasons(values: Any) -> list[str]:
    if not isinstance(values, list) or not 1 <= len(values) <= 32:
        raise ValueError("give 1 to 32 reasons on each side")
    return [_text(value) for value in values]


def _candidate(data: Any) -> dict:
    allowed = {"name", "source", "version", "for", "against", "context_only"}
    if not isinstance(data, dict) or "name" not in data or data.keys() - allowed:
        raise ValueError("check the candidate fields")
    context = data.get("context_only", False)
    if not isinstance(context, bool):
        raise TypeError("context_only must be true or false")
    return {
        "name": None if data["name"] is None else _text(data["name"], 120),
        "source": _text(data.get("source"), 200),
        "version": _text(data.get("version"), 80),
        "for": _reasons(data.get("for")),
        "against": _reasons(data.get("against")),
        "context_only": context or data["name"] is None,
    }


def _fingerprint(subject: str, proposal: dict) -> str:
    """A new rank, source label, version or ordering of the same reasons changes no evidence."""

    def normal(text: str) -> str:
        return " ".join(unicodedata.normalize("NFC", text).casefold().split())

    parts = [subject, normal(proposal["name"] or "")]
    evidence = [sorted({normal(s) for s in proposal[side]}) for side in ("for", "against")]
    return hashlib.sha256(json.dumps([parts, evidence]).encode()).hexdigest()


def read(path: Path) -> tuple[list[tuple], list[tuple]]:
    """Validate the whole file before writing anything. Errors never quote its contents."""
    if path.lstat().st_size > 32 * 1024 * 1024:
        raise ValueError("the suggestions file exceeds 32 MiB")
    try:
        text = private(path)
    except ValueError as error:
        raise ValueError("use a private suggestions file you own (chmod 600)") from error
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise ValueError("the suggestions file must be valid JSON") from error
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "suggestions"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(data["suggestions"], list)
        or not data["suggestions"]
    ):
        raise ValueError("expected version 1 and a non-empty suggestions list")
    targets, choices = [], []
    seen = set()
    imported_at = stamp(datetime.now(UTC))
    for index, row in enumerate(data["suggestions"], 1):
        try:
            keys = {"identity", "channel", "uses", "frames", "tunings", "candidates"}
            if not isinstance(row, dict) or row.keys() - keys:
                raise ValueError("check the target fields")
            subject = _subject(row)
            if subject in seen:
                raise ValueError("duplicate target")
            seen.add(subject)
            tunings = row.get("tunings", [])
            if not isinstance(tunings, list):
                raise TypeError("tunings must be a list")
            targets.append(
                (
                    subject,
                    _number(row.get("uses")),
                    _number(row.get("frames", 0)),
                    [_channel(tuning) for tuning in tunings],
                )
            )
            candidates = row.get("candidates")
            if not isinstance(candidates, list):
                raise TypeError("candidates must be a list")
            for priority, raw in enumerate(candidates):
                proposal = _candidate(raw)
                choices.append(
                    (
                        subject,
                        priority,
                        _fingerprint(subject, proposal),
                        Jsonb(proposal | {"imported_at": imported_at}),
                    )
                )
        except (ValueError, TypeError) as error:
            raise ValueError(f"suggestion {index}: {error}") from error
    return targets, choices


def load(dsn: str, path: Path) -> str:
    """Replace only the lists in this file, keeping both earlier decisions and unrelated lists."""
    targets, choices = read(path)
    with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '60s'")
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", (store._LOCK,))
        cursor.execute(
            "DELETE FROM viewer.name_target WHERE subject=ANY(%s)", ([t[0] for t in targets],)
        )
        cursor.executemany(
            "INSERT INTO viewer.name_target(subject,uses,frames,tunings) VALUES(%s,%s,%s,%s)",
            targets,
        )
        cursor.executemany(
            "INSERT INTO viewer.name_candidate(subject,priority,fingerprint,proposal) VALUES(%s,%s,%s,%s)",
            choices,
        )
    return f"imported {len(choices)} candidates for {len(targets)} targets. No names changed."
