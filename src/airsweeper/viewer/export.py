"""Write a frozen list of items to a CSV, JSON, JSONL or PCAPNG file, as a background job.

The list decides which items are in the file, and each of its places gives one row. What a row says is
read when it is written. An item that has gone since still has its row, which says so.

Everything passes _row(), so no caller can skip its rules: nothing of the content of an encrypted
item, no stored place and no row number of the database. Audio and samples are links to the
services that check who may have them, never bytes.

An item can turn out to be encrypted after its row was written. So a third file, with one byte for
each place of the list, says which rows were written without content or have since been redacted.
Before a download, the viewer redacts only the rows that changed. Items that have gone do not stop it.

A job reads the rows in batches. JSON is written as it is read. The columns of a CSV file are only
known at the end, so its rows wait in a file beside it and are written in a second pass. The sizes
are saved with the job, and each step first cuts the files back to them. So a worker that died in a
step leaves nothing behind in a file that another one goes on with.
"""

from __future__ import annotations

import asyncio
import csv
import fcntl
import io
import json
import math
import os
import re
import shutil
import stat
import struct
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from airsweeper import listen_conversations
from airsweeper.viewer import content, jobs, receptions, refresh
from airsweeper.viewer import settings as config
from airsweeper.viewer.db import Database
from airsweeper.viewer.edits import store
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.files import AUDIBLE
from airsweeper.viewer.ids import Identity
from airsweeper.viewer.names import title
from airsweeper.viewer.paging import stamp
from airsweeper.viewer.query.match import names
from airsweeper.viewer.settings import Settings

FORMATS = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json",
    "jsonl": "application/x-ndjson",
    "pcapng": "application/x-pcapng",
}
KIND = "export"
BATCH = 1000  # items in one step, which must end well before the lease of the job
MOST_ITEMS = 2_000_000
MOST_NAMED = 10_000  # items given one by one
MOST_OPEN = 5  # exports that wait or run
MOST_COLUMNS = 2000
MOST_BYTES = 8 << 30  # for one file
SPARE_BYTES = 1 << 30  # what an export leaves free on the disk
REWRITE_SUFFIX = ".rewrite"  # temporary copies made while redacting an export
KEEP = timedelta(hours=24)
_LOCK = 319000423
_USUAL_LIMIT = 4  # seconds, for a type without a limit of its own, as in listen_conversations

# The columns that every CSV file has, in this order. docs/viewer/export.md explains each. Any other
# column starts with the name of one of the groups that differ from item to item, such as "fields.".
COLUMNS = tuple(
    """key state moved_to time seconds kind type type_title family frame_type freq_hz bandwidth_hz
    snr_db level_db checked encrypted protection header_only sample_start
    position.latitude position.longitude position.altitude_m position.speed_kmh position.course_deg
    position.format position.time position.sender.id position.sender.scheme position.sender.value
    position.sender.name
    identities
    call.status call.slot call.colour call.audio_seconds
    conversation.key conversation.version conversation.reason conversation.uncertain
    conversation.start conversation.end conversation.ordinal conversation.speaker
    conversation.gap_seconds conversation.limit_seconds conversation.copy_of
    signal.modulation signal.symbol_rate signal.deviation_hz signal.sync signal.layout
    signal.frame_bits signal.repeat_seconds signal.occupied_hz signal.line_hz signal.evidence
    signal.group signal.group_note
    tags favourite note
    recording.uid recording.radio recording.stage recording.start recording.seconds
    recording.centre_hz recording.rate_hz
    decoder.name decoder.version decoder.source_key decoder.copied decoder.rows decoder.runs
    raw_hex
    links.item links.audio links.clips links.spectrum links.receptions""".split()  # noqa: SIM905 - easier to read
)

_HERE = """WITH listed AS MATERIALIZED (
        SELECT place,key,recording FROM viewer.selection_item
        WHERE selection=%(selection)s AND place>%(after)s ORDER BY place LIMIT %(most)s),
    here AS MATERIALIZED (
        SELECT l.place,l.key AS listed,l.recording AS listed_in,coalesce(e.id,m.id) AS id,
            e.id IS NULL AND m.id IS NOT NULL AS moved
        FROM listed l LEFT JOIN recording r ON r.uid=l.recording
        LEFT JOIN {keyed}
        LEFT JOIN LATERAL (
            SELECT o.id FROM (SELECT k.item FROM viewer.known_key k
                WHERE k.key=l.key AND k.recording=l.recording
                ORDER BY k.link IS NOT NULL,k.link DESC LIMIT 1) k
            JOIN viewer.item i ON i.id=k.item JOIN recording q ON q.uid=i.recording
            CROSS JOIN LATERAL (SELECT id FROM event WHERE recording_id=q.id
                AND uid=left(i.key,32)::uuid AND event_key=i.key OFFSET 0) o) m ON e.id IS NULL)
""".replace("{keyed}", store.KEYED_EVENT.format(w="l"))
_READ = """SELECT h.place,h.listed,h.listed_in,h.moved,e.id IS NOT NULL AS present,e.event_key AS key,
        e.t,e.seconds,e.kind::text AS kind,p.name AS type,p.title,p.family,e.frame_type,e.freq_hz,
        e.bandwidth_hz,e.snr_db,e.level_db,e.checked::text AS checked,
        {encrypted} AS encrypted,{protection} AS protection,{header_only} AS header_only,
        {key_source} AS key_source,e.sample_start,
        e.fields,encode(e.raw,'hex') AS raw,
        c.event_id IS NOT NULL AS called,c.status,c.slot,c.colour,c.mp3,c.audio_seconds,
        r.uid AS recording,r.path,r.radio,r.stage,r.start,r.seconds AS recording_seconds,
        r.centre_hz,r.rate,r.setup,
        d.name AS decoder,d.version AS decoder_version,b.source_key,b.copied,b.rows,
        o.event_id IS NOT NULL AS placed,ST_Y(o.geog::geometry) AS latitude,
        ST_X(o.geog::geometry) AS longitude,o.altitude_m,o.speed_kmh,o.course_deg,o.format,
        o.t AS position_t,w.scheme AS sender_scheme,w.value AS sender_value,
        CASE WHEN s.event_id IS NOT NULL THEN to_jsonb(s)-'event_id'-'group_id' END AS signal,
        g.label AS group_label,g.note AS group_note,
        (SELECT jsonb_agg(jsonb_build_object('scheme',a.scheme,'value',a.value,'role',a.role,
                'first_heard',a.first_t,'last_heard',a.last_t)
                ORDER BY a.role NOT IN ('sender','source'),a.role,a.scheme,a.value)
            FROM (SELECT x.role,q.scheme,q.value,min(q.first_t) AS first_t,max(q.last_t) AS last_t
                FROM event_party x JOIN party q ON q.id=x.party_id WHERE x.event_id=e.id
                GROUP BY x.role,q.scheme,q.value) a) AS who,
        (SELECT jsonb_object_agg(m.name,jsonb_build_object('value',m.value,'unit',m.unit,
                'scheme',q.scheme,'whose',q.value))
            FROM measurement m LEFT JOIN party q ON q.id=m.party_id
            WHERE m.event_id=e.id) AS measurements,
        (SELECT jsonb_object_agg(t.part,t.text) FROM document t WHERE t.event_id=e.id) AS texts,
        ARRAY(SELECT DISTINCT y.name FROM viewer.item_tag y
            WHERE y.key=e.event_key AND y.recording=r.uid ORDER BY 1) AS tags,
        EXISTS(SELECT FROM viewer.favourite y
            WHERE y.key=e.event_key AND y.recording=r.uid) AS favourite,
        (SELECT y.text FROM viewer.note y WHERE y.key=e.event_key AND y.recording=r.uid) AS note,
        (SELECT jsonb_object_agg(y.field,jsonb_build_object('value',y.value,'at',y.at))
            FROM viewer.correction y WHERE y.key=e.event_key AND y.recording=r.uid) AS corrections,
        {transcripts} AS transcripts,{conversation} AS conversation,{runs} AS runs,
        {spectrum} AS spectrum,receipts.items AS receptions
    FROM here h LEFT JOIN LATERAL (SELECT * FROM event WHERE id=h.id OFFSET 0) e ON true
    LEFT JOIN recording r ON r.id=e.recording_id
    LEFT JOIN protocol p ON p.id=e.protocol_id LEFT JOIN decoder d ON d.id=e.decoder_id
    LEFT JOIN batch b ON b.recording_id=e.recording_id AND b.decoder_id=e.decoder_id
    LEFT JOIN call c ON c.event_id=e.id LEFT JOIN position o ON o.event_id=e.id
    LEFT JOIN party w ON w.id=o.party_id
    LEFT JOIN signal_shape s ON s.event_id=e.id LEFT JOIN signal_group g ON g.id=s.group_id
    LEFT JOIN ({receptions}) receipts ON receipts.call=h.id
    ORDER BY h.place"""
_TRANSCRIPTS = """(SELECT jsonb_object_agg(t.model,jsonb_build_object('version',t.version,
        'state',t.state,'language',t.language,'text',t.text,'score',t.score,'failure',t.failure,
        'segments',t.segments)) FROM transcript t WHERE t.event_key=e.event_key)"""
_CONVERSATION = """(SELECT jsonb_build_object('key',v.id,'version',v.version,'reason',v.reason,
        'uncertain',v.uncertain<>0,'start',v.start_utc,'end',v.end_utc,'ordinal',n.ordinal,
        'speaker',n.speaker,'gap_seconds',n.gap_seconds,'limit_seconds',(SELECT u.seconds
            FROM conversation_limits u WHERE u.mode=p.name),'copy_of',(SELECT f.event_key
            FROM event f WHERE f.id=n.copy_of))
    FROM conversation_members n JOIN conversations v ON v.id=n.conversation WHERE n.call=e.id)"""
# The settings of a run stay out. They can name files, and the version of the program tells the same.
_RUNS = """(SELECT jsonb_agg(jsonb_build_object('program',z.details->>'program',
        'version',z.details->>'version','started',z.details->>'started','ended',z.details->>'ended',
        'result',z.details->>'result') ORDER BY z.source,z.run_id)
    FROM import_run z WHERE z.source IN ({sources}))"""
_SPECTRUM = """EXISTS(SELECT FROM viewer_derived.spectrum a JOIN viewer_derived.clip_set k
    ON k.id=a.set_id WHERE k.recording=r.uid AND k.published AND a.state='available')"""


async def _query(conn: AsyncConnection) -> str:
    """The statement that reads a batch. One statement is one moment, so a row is never half old."""
    there = await refresh.existing(
        conn,
        *("radio.transcript", "radio.conversation_members", "radio.conversation_limits"),
        *("radio.import_run", "radio.import_source", "radio.harvest_source"),
        *("viewer_derived.spectrum", "viewer_derived.clip_set"),
        "viewer_derived.reception",
        "viewer.reception_choice",
    )
    grouped = {"radio.conversation_members", "radio.conversation_limits"} <= there
    sources = []
    if "radio.import_source" in there:
        sources.append("SELECT source FROM import_source WHERE uid=e.uid")
    if "radio.harvest_source" in there:
        sources.append("SELECT source FROM harvest_source WHERE recording_id=e.recording_id")
    runs = "radio.import_run" in there and sources
    drawn = {"viewer_derived.spectrum", "viewer_derived.clip_set"} <= there
    copies = "SELECT NULL::bigint AS call,NULL::jsonb AS items WHERE false"
    if {"viewer_derived.reception", "viewer.reception_choice"} <= there:
        copies = await receptions.exported(conn)
    return _HERE + (
        _READ.replace("{encrypted}", content.ENCRYPTED)
        .replace("{protection}", content.protection_sql(content.ENCRYPTED))
        .replace("{header_only}", content.header_only_sql(content.ENCRYPTED))
        .replace("{key_source}", content.KEY_SOURCE)
        .replace("{transcripts}", _TRANSCRIPTS if "radio.transcript" in there else "NULL")
        .replace("{conversation}", _CONVERSATION if grouped else "NULL")
        .replace("{runs}", _RUNS.replace("{sources}", " UNION ".join(sources)) if runs else "NULL")
        .replace("{spectrum}", _SPECTRUM if drawn else "false")
        .replace("{receptions}", copies)
    )


# ---- One row


def _time(value: Any) -> str | None:
    """In UTC. A program that writes no zone means UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return stamp(value if value.tzinfo else value.replace(tzinfo=UTC))


def _stored(row: dict[str, Any], prefixes: Iterable[str]) -> re.Pattern[str] | None:
    """What finds the stored places of this item, whole or inside a longer text."""
    found = {prefix.rstrip("/") for prefix in prefixes}
    for place in (row["path"], row["mp3"], *content.stored_names(row["fields"])):
        if place and ("/" in place or "." in place):  # any other name can be a word of a message
            folder, _, name = place.rpartition("/")
            found |= {place, folder} | ({name} if "." in name else set())
    found = {one for one in found if len(one) > 1}
    if not found:
        return None
    longest = sorted(found, key=len, reverse=True)
    # A name inside a longer word, such as 1.iq in 21.iqs, is another thing.
    return re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, longest))})(?!\w)(?:/[^\s\"'<>|]*)?")


def _clean(value: Any, places: re.Pattern[str] | None) -> Any:
    """A value that JSON can hold, without any stored place."""
    if isinstance(value, dict):
        return {_clean(name, places): _clean(one, places) for name, one in value.items()}
    if isinstance(value, list):
        return [_clean(one, places) for one in value]
    if isinstance(value, str):
        return places.sub("[stored file]", value) if places else value
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _fields(value: Any, encrypted: bool, path: tuple[str, ...] = ()) -> Any:
    """Every field of the decoder, apart from names of files and what an encrypted item says."""
    if isinstance(value, dict):
        return {
            name: _fields(one, encrypted, (*path, name))
            for name, one in value.items()
            if name.lower() not in content.STORED_FIELDS
            and (not encrypted or content.shows((*path, name), one))
        }
    if isinstance(value, list):
        return [
            _fields(one, encrypted, path)
            for one in value
            if not encrypted or content.shows(path, one)
        ]
    return None if encrypted and not content.shows(path, value) else value


def _placeless(value: Any) -> Any:
    """The settings of a receiver without the places of its files."""
    if isinstance(value, dict):
        return {name: _placeless(one) for name, one in value.items()}
    if isinstance(value, list):
        return [_placeless(one) for one in value]
    return None if isinstance(value, str) and re.search(r"(^|[\s=:])~?/\w", value) else value


def _who(scheme: str | None, value: str | None, named: dict[str, str]) -> dict[str, Any] | None:
    if scheme is None or value is None:
        return None
    who = str(Identity(scheme, value))
    return {"id": who, "scheme": scheme, "value": value, "name": named.get(who)}


def _original(found: dict[str, Any], field: str) -> Any:
    """What the decoder said in a field that the owner corrected, as the row has it."""
    name = field.removeprefix("field.").removeprefix("decoded.")
    if name == "text":
        return (found["texts"] or {}).get("message")
    if name == "type":
        return found["type_title"]
    own = found["fields"] if isinstance(found["fields"], dict) else {}
    for level in (own, own.get("decoded"), own.get("facts")):
        value: Any = level
        for step in name.split("."):
            value = value.get(step) if isinstance(value, dict) else None
        if value is not None:
            return value
    for part in (found, found["call"], found["signal"], found["position"]):
        if part and name in part and not isinstance(part[name], dict):
            return part[name]
    return None


def _corrections(found: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    hidden, made = found["encrypted"], {}
    for field, one in given.items():
        path = tuple(field.removeprefix("field.").split("."))
        if not hidden or content.shows(path, one["value"]):
            made[field] = {
                "original": _fields(_original(found, field), hidden, path),
                "corrected": _fields(one["value"], hidden, path),
                "at": _time(one["at"]),
            }
    return made


def _links(row: dict[str, Any], base: str) -> dict[str, Any]:
    """Addresses of this viewer. The services behind them decide what may be had."""
    key, uid = row["key"], row["recording"].hex  # both have only the letters a to f and digits
    item, within = f"{base}/api/v1/items/{key}", f"recording={uid}"
    heard = row["called"] and row["mp3"] and row["type"] in AUDIBLE and not row["encrypted"]
    return {
        "item": f"{base}/#/search?{within}&routine=yes&item={key}&rec={uid}",
        "audio": f"{item}/audio?{within}" if heard else None,
        "receptions": row["receptions"],
        "clips": None if row["encrypted"] else f"{item}/clips?{within}",
        "spectrum": f"{base}/api/v1/recordings/{uid}/spectrum" if row["spectrum"] else None,
    }


def _row(
    row: dict[str, Any], base: str, named: dict[str, str], prefixes: Iterable[str]
) -> dict[str, Any]:
    """One item as the file holds it. This is the only place that decides what may be in a file."""
    found: dict[str, Any] = {"key": row["listed"], "state": "present", "moved_to": None}
    if not row["present"]:
        return found | {"state": "gone", "recording": {"uid": row["listed_in"].hex}}
    if row["moved"]:
        found |= {"state": "moved", "moved_to": row["key"]}
    hidden = row["encrypted"]
    kind = row["type"] or ""
    texts = row["texts"] or {}
    joined = texts.pop("transcript", None)
    heard = row["transcripts"]
    if joined and not heard:  # an earlier release kept one text for all models
        heard = {"all": {"state": "done", "text": joined}}
    talk = row["conversation"]
    if talk:
        if talk["limit_seconds"] is None:
            talk["limit_seconds"] = listen_conversations.GAPS.get(kind, _USUAL_LIMIT)
        talk |= {name: _time(talk[name]) for name in ("start", "end")}
    found |= {
        "time": stamp(row["t"]),
        **{name: row[name] for name in ("seconds", "kind", "type")},
        "type_title": row["title"] or title(row["type"]),
        **{name: row[name] for name in ("family", "frame_type", "freq_hz", "bandwidth_hz")},
        **{name: row[name] for name in ("snr_db", "level_db", "checked", "encrypted")},
        "protection": row["protection"],
        "header_only": bool(row["header_only"]),
        **({"key_source": row["key_source"]} if row["key_source"] is not None else {}),
        "sample_start": row["sample_start"],
        "position": {
            **{name: row[name] for name in ("latitude", "longitude", "altitude_m", "speed_kmh")},
            "course_deg": row["course_deg"],
            "format": row["format"],
            "time": stamp(row["position_t"]),
            "sender": _who(row["sender_scheme"], row["sender_value"], named),
        }
        if row["placed"] and not hidden
        else None,
        "identities": [
            {
                **(_who(one["scheme"], one["value"], named) or {}),
                "role": one["role"],
                "first_heard": _time(one["first_heard"]),
                "last_heard": _time(one["last_heard"]),
            }
            for one in row["who"] or []
        ],
        "measurements": {
            name: {
                "value": one["value"],
                "unit": one["unit"],
                "of": _who(one["scheme"], one["whose"], named),
            }
            for name, one in (row["measurements"] or {}).items()
        },
        "texts": texts,
        "transcripts": heard or {},
        "call": {name: row[name] for name in ("status", "slot", "colour", "audio_seconds")}
        if row["called"]
        else None,
        "conversation": talk,
        "signal": {
            **row["signal"],
            "detail": _fields(row["signal"]["detail"], hidden, ("detail",)),
            "group": row["group_label"],
            "group_note": row["group_note"],
        }
        if row["signal"]
        else None,
        "fields": _fields(row["fields"], hidden),
        "raw_hex": row["raw"],
        "tags": row["tags"],
        "favourite": row["favourite"],
        "note": row["note"],
        "recording": {
            "uid": row["recording"].hex,
            **{name: row[name] for name in ("radio", "stage")},
            "start": stamp(row["start"]),
            "seconds": row["recording_seconds"],
            "centre_hz": row["centre_hz"],
            "rate_hz": row["rate"],
            "setup": _placeless(row["setup"]),
        },
        "decoder": {
            "name": row["decoder"],
            "version": row["decoder_version"],
            "source_key": row["source_key"],
            "copied": _time(row["copied"]),
            "rows": row["rows"],
            "runs": [
                one | {name: _time(one[name]) for name in ("started", "ended")}
                for one in row["runs"] or []
            ],
        },
    }
    if hidden:
        found = content.without(found)
    if partial := content.partial_decode(row["fields"], ()):
        # Keep the warning beside the original fields, including for a protected body.
        # Never turn an unverified sender or reading into an attributed export column.
        found["fields"]["partial_decode"] = partial
        found.update(identities=[], position=None, measurements={})
    found["corrections"] = _corrections(found, row["corrections"] or {})
    return _clean(found, _stored(row, prefixes)) | {"links": _links(row, base)}


def _redacted(row: dict[str, Any]) -> dict[str, Any]:
    """Remove one newly protected row from an already-written export row."""
    found = dict(row)
    fields = found.get("fields")
    found["fields"] = _fields(fields, True)
    if partial := content.partial_decode(fields, ()):
        found["fields"]["partial_decode"] = partial
    if isinstance(signal := found.get("signal"), dict):
        found["signal"] = signal | {"detail": _fields(signal.get("detail"), True, ("detail",))}
    found["corrections"] = {}
    links = dict(found.get("links") or {})
    links.update(audio=None, clips=None)
    found = content.without(found) | {
        "encrypted": True,
        "protection": "encrypted",
        "header_only": content.header_only(fields, True),
        "links": links,
    }
    return found


# ---- CSV


@lru_cache(MOST_COLUMNS)
def _step(name: str) -> str:
    """A name inside a column name. A dot in it is written \\. so that it is not read as a level."""
    return name.replace("\\", "\\\\").replace(".", "\\.")


def flat(row: dict[str, Any]) -> dict[str, Any]:
    """The cells of one row by column: a level for each dot, and a list as JSON text."""
    cells: dict[str, Any] = {}

    def add(name: str, value: Any) -> None:
        if isinstance(value, dict):
            for inner, one in value.items():
                add(f"{name}.{_step(inner)}" if name else _step(inner), one)
        elif isinstance(value, list):
            cells[name] = json.dumps(value, ensure_ascii=False, allow_nan=False)
        elif isinstance(value, bool):
            cells[name] = "true" if value else "false"
        elif value is not None:
            cells[name] = value

    add("", row)
    roles: dict[str, list[str]] = {}
    for one in row.get("identities") or []:
        roles.setdefault(one["role"], []).append(one["id"])
    # An identity has no space in it, because its parts are percent-encoded.
    return cells | {f"identities.{_step(role)}": " ".join(who) for role, who in roles.items()}


# What starts a formula, in the usual and in the full width form, and the apostrophe itself.
_FORMULA = (
    *"=+-@'|%",
    "\N{FULLWIDTH EQUALS SIGN}",
    "\N{FULLWIDTH PLUS SIGN}",
    "\N{FULLWIDTH HYPHEN-MINUS}",
    "\N{FULLWIDTH COMMERCIAL AT}",
)


def safe(cell: Any) -> Any:
    """Text that a spreadsheet would run gets an apostrophe in front, and so does text that has one.

    So one apostrophe can always be taken off again. A number is never text here.
    """
    if isinstance(cell, str) and cell.lstrip()[:1] in _FORMULA:
        return "'" + cell
    return "'" + cell if isinstance(cell, str) and cell[:1] in tuple("\t\r\n") else cell


def _csv(rows: Iterable[Sequence[Any]]) -> bytes:
    text = io.StringIO(newline="")
    # Text has quotes, and a number or an empty cell has none. So "" and nothing stay apart.
    writer = csv.writer(text, quoting=csv.QUOTE_STRINGS, lineterminator="\r\n")
    writer.writerows([safe(cell) for cell in row] for row in rows)
    return text.getvalue().encode()


# ---- Files


def folder(settings: Settings) -> Path:
    """The private folder with the exports, made when needed."""
    copies = settings.copies
    if not copies:
        raise Problem("exports_off", "No folder for exports is set up on this viewer.", 409)
    if config._overlapping(copies, settings.roots):
        raise Problem("copies_not_private", "The folder for exports must be separate.", 500)
    try:
        _private(copies)
        path = copies / "exports"
        path.mkdir(0o700, exist_ok=True)
        _private(path)
    except OSError:  # its own text holds the path
        raise Problem("exports_offline", "The folder for exports cannot be used.", 503) from None
    return path


def _private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Problem("copies_not_private", "The folder for exports must be private.", 500)


def path(settings: Settings, number: UUID, format_: str) -> Path:
    return folder(settings) / f"{number}.{format_}"


def withheld(settings: Settings, number: UUID) -> Path:
    """One byte per row: 1 if content was withheld when written or redacted before download."""
    return folder(settings) / f"{number}.withheld"


def _reserve(folder: Path, extra: int) -> None:
    """Refuse to write "extra" bytes when the disk would be left below its export reserve."""
    if shutil.disk_usage(folder).free < extra + SPARE_BYTES:
        raise Problem("disk_full", "The disk for exports is nearly full.", 503, retry=True)


def _put(place: Path, size: int, data: bytes) -> int:
    """Write after the first "size" bytes, which were saved with the job. Gives the new size."""
    if size + len(data) > MOST_BYTES:
        raise Problem("too_large", f"A file can have up to {MOST_BYTES >> 30} GiB.")
    _reserve(place.parent, len(data))
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(place, flags, 0o600), "r+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)  # a worker that was thought dead may still write
        if os.fstat(file.fileno()).st_size < size:
            raise Problem("file_changed", "The file of this export was changed or removed.")
        file.truncate(size)
        file.seek(size)
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    return size + len(data)


def _note(settings: Settings, number: UUID, size: int, without: bytes) -> None:
    _put(withheld(settings, number), size, without)


def _kept(settings: Settings, number: UUID, format_: str) -> tuple[bytes, int]:
    """The notes of what was withheld, and the size of the file itself."""
    here = folder(settings)
    notes = (here / f"{number}.withheld").read_bytes()
    return notes, (here / f"{number}.{format_}").lstat().st_size


def _lines(place: Path, start: int, most: int) -> tuple[list[dict[str, Any]], int]:
    with place.open("rb") as file:
        file.seek(start)
        found = [line for _, line in zip(range(most), file, strict=False)]
        return [json.loads(line) for line in found], file.tell()


async def _disk[T](work: Callable[..., T], *given: Any) -> T:
    """Work on files in a thread. folder(), path() and withheld() are such work too: they wait up to
    a second for a root that does not answer, so async code never calls them itself.
    """
    try:
        return await asyncio.to_thread(work, *given)
    except OSError:
        raise Problem("disk_error", "The folder for exports cannot be written.") from None


# ---- The job


@jobs.handler(KIND, "slow")
async def _export(conn: AsyncConnection, job: jobs.Job) -> bool:
    assert jobs.settings
    spec = job.spec
    here = await _disk(folder, jobs.settings)
    done = here / f"{job.id}.{spec['format']}"
    part, rows = here / f"{job.id}.part", here / f"{job.id}.rows"
    if await _disk(done.exists):  # the step that ended the file was not saved
        await _disk(os.replace, done, part)
    # "size" and "waiting" are the sizes of the two files, and "read" how far the second pass is.
    at: dict[str, Any] = job.result or {"size": 0, "waiting": 0, "read": 0, "columns": []}
    job.result = at
    if spec["format"] == "json":
        ended = await _write_json(conn, job, at, part)
    elif spec["format"] == "jsonl":
        ended = await _write_jsonl(conn, job, at, part)
    elif spec["format"] == "pcapng":
        ended = await _write_pcapng(conn, job, at, part)
    elif not at.get("listed"):
        await _write_waiting(conn, job, at, rows)
        return False
    else:
        ended = await _write_csv(job, at, part, rows)
    if ended:
        # Each row also has one byte in the file of withheld content.
        left = jobs.settings.export_limit_bytes - at["size"] - spec["items"]
        if left < 0:
            raise Problem("too_large", "This file exceeds the limit for finished exports.")
        # The name of a whole file comes last of all.
        await _disk(os.replace, part, done)
        await _trim(conn, here, left)
        job.result = {"size": at["size"], "skipped": at.get("skipped", 0)}
    return ended


async def _next(conn: AsyncConnection, job: jobs.Job) -> list[dict[str, Any]]:
    """The next items of the list, and nothing after the last one."""
    assert jobs.settings
    await conn.execute("SET LOCAL jit=off")
    named = await names(conn)
    prefixes = [root.prefix for root in jobs.settings.roots.values()]
    values = {"selection": job.spec["selection"], "after": job.place, "most": BATCH}
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute((await _query(conn)).encode(), values)
        found = await cursor.fetchall()
    # The places count from 1 without a gap, and the file of withheld() relies on it.
    places = [row["place"] for row in found]
    if places != list(range(job.progress + 1, job.progress + 1 + len(found))) or (
        not found and job.progress != job.spec["items"]
    ):
        raise Problem("list_changed", "The fixed list of this export is not whole any more.")
    if found:
        without = bytes(not row["present"] or row["encrypted"] for row in found)
        await _disk(_note, jobs.settings, job.id, job.progress, without)
        job.place = places[-1]
    job.progress += len(found)
    base = job.spec["base"]
    # In a thread, so that the quick jobs beside this one go on.
    return await asyncio.to_thread(lambda: [_row(row, base, named, prefixes) for row in found])


POSITION_MEDIA = {
    "geojson": "application/geo+json",
    "kml": "application/vnd.google-earth.kml+xml",
    "gpx": "application/gpx+xml",
}


def _decimal(n: float) -> str:
    # GPX uses XML Schema decimal, which does not accept scientific notation.
    return format(Decimal(str(n)), "f")


def positions(points: list[dict[str, Any]], kind: str) -> bytes:
    """Export fixes, not interpolated tracks, receiver locations or sender identities."""
    if kind == "gpx":
        root = ET.Element(
            "gpx", xmlns="http://www.topografix.com/GPX/1/1", version="1.1", creator="airsweeper"
        )
    else:
        root = ET.Element("kml", xmlns="http://www.opengis.net/kml/2.2")
        document = ET.SubElement(root, "Document")
    features = []
    for point in points:
        lon, lat, height = point["longitude"], point["latitude"], point["altitude_m"]
        coordinates = [lon, lat]
        if height is not None:
            coordinates.append(height)
        if kind == "geojson":
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": coordinates},
                    "properties": {
                        k: point[k]
                        for k in (
                            "t",
                            "speed_kmh",
                            "course_deg",
                            "snr_db",
                            "accuracy_m",
                            "cell_minutes",
                        )
                    },
                }
            )
        elif kind == "kml":
            place = ET.SubElement(document, "Placemark")
            ET.SubElement(ET.SubElement(place, "TimeStamp"), "when").text = point["t"]
            node = ET.SubElement(place, "Point")
            if height is not None:
                ET.SubElement(node, "altitudeMode").text = "absolute"
            ET.SubElement(node, "coordinates").text = ",".join(map(str, coordinates))
        else:
            node = ET.SubElement(root, "wpt", lat=_decimal(lat), lon=_decimal(lon))
            if height is not None:
                ET.SubElement(node, "ele").text = _decimal(height)
            ET.SubElement(node, "time").text = point["t"]
    if kind == "geojson":
        return _json({"type": "FeatureCollection", "features": features}).encode()
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


async def _write_json(conn: AsyncConnection, job: jobs.Job, at: dict[str, Any], part: Path) -> bool:
    first = not job.progress
    found = await _next(conn, job)
    text = await asyncio.to_thread(lambda: ",\n".join(map(_json, found)))
    if first:
        about = {"version": 1, "made": stamp(datetime.now(UTC)), "items": job.spec["items"]}
        text = f'{{"export":{_json(about)},\n"items":[\n{text}'
    elif found:
        text = ",\n" + text
    else:
        text = "\n]}\n"
    at["size"] = await _disk(_put, part, at["size"], text.encode())
    return not found


async def _write_jsonl(
    conn: AsyncConnection, job: jobs.Job, at: dict[str, Any], part: Path
) -> bool:
    """One JSON object per line, with no wrapper, so jq and line tools can read it."""
    found = await _next(conn, job)
    text = await asyncio.to_thread(lambda: "".join(f"{_json(row)}\n" for row in found))
    if text:
        at["size"] = await _disk(_put, part, at["size"], text.encode())
    return not found


# ---- PCAPNG

# Standard libpcap link types for the protocols whose stored raw bytes map cleanly.
_PCAPNG_LINKS = (
    (251, "ble-ll", "Bluetooth LE Link Layer (LINKTYPE_BLUETOOTH_LE_LL)"),
    (195, "ieee802154", "IEEE 802.15.4 with FCS (LINKTYPE_IEEE802_15_4_WITHFCS)"),
    (230, "ieee802154-nofcs", "IEEE 802.15.4 without FCS (LINKTYPE_IEEE802_15_4_NOFCS)"),
    (261, "zwave", "Z-Wave R1/R2 (LINKTYPE_ZWAVE_R1_R2)"),
    (270, "loratap", "LoRaTap (LINKTYPE_LORATAP)"),
    (3, "ax25", "AX.25 (LINKTYPE_AX25)"),
    (101, "gsmtap", "GSMTAP over UDP port 4729 (LINKTYPE_RAW)"),
)
_PCAPNG_INDEX = {linktype: index for index, (linktype, _, _) in enumerate(_PCAPNG_LINKS)}
_PROTOCOL_LINKS = {
    "ble-adv": 251,
    "ieee802154": 195,
    "zigbee-subghz": 230,
    "zwave": 261,
    "zwave_r2": 261,
    "zwave-r2": 261,
    "lora": 270,
    "lorawan": 270,
    "meshtastic": 270,
    "meshcore": 270,
    "aprs": 3,
    "ax25": 3,
    "fx25": 3,
    "il2p": 3,
    "gsm": 101,
    "tetra": 101,
    "tetra-lip": 101,
    "tetra-bsch": 101,
    "dmr": 101,
    "dmr-data": 101,
    "dect": 101,
}
# GSMTAP has standard types for GSM Um and TETRA V+D. DMR and DECT have no
# assigned GSMTAP type; their frames keep a GSMTAP header with type zero so the
# bytes still open as GSMTAP on port 4729 without pretending to be another mode.
_GSMTAP_TYPES = {"gsm": 0x01, "tetra": 0x05, "tetra-lip": 0x05, "tetra-bsch": 0x05}
# Wireshark drops GSMTAP TETRA frames with subtype zero, so map the reader's
# variant (or its PDU type when an older row lacks one) to the assigned subtype.
_GSMTAP_TETRA_SUBTYPES = {
    "bsch": 0x01,
    "aach": 0x02,
    "sch-hu": 0x03,
    "sch-hd": 0x04,
    "sch-f": 0x05,
    "bnch": 0x06,
    "stch": 0x07,
    "tch-f": 0x08,
    "sch": 0x05,
}
_GSMTAP_TETRA_TYPES = {
    "sync": "bsch",
    "access-assign": "aach",
    "sysinfo": "sch-hd",
}
# LINKTYPE_BLUETOOTH_LE_LL starts with the advertising access address. The built-in
# reader stores only the dewhitened PDU and CRC, while other inputs may already carry it.
_BLE_ACCESS_ADDRESS = bytes.fromhex("d6be898e")


def _link_type(protocol: str | None) -> int | None:
    name = (protocol or "").lower()
    if name in _PROTOCOL_LINKS:
        return _PROTOCOL_LINKS[name]
    if name.startswith("packet-"):
        return 3
    return None


def _pcapng_option(code: int, value: bytes) -> bytes:
    return struct.pack("<HH", code, len(value)) + value + b"\0" * (-len(value) % 4)


def _pcapng_options(options: list[tuple[int, bytes]]) -> bytes:
    return b"".join(_pcapng_option(code, value) for code, value in options) + struct.pack(
        "<HH", 0, 0
    )


def _pcapng_block(kind: int, body: bytes) -> bytes:
    body += b"\0" * (-len(body) % 4)
    total = 12 + len(body)
    return struct.pack("<II", kind, total) + body + struct.pack("<I", total)


def _pcapng_header() -> bytes:
    section = struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1)
    section += _pcapng_options([(4, b"airsweeper"), (1, b"Exported by the airsweeper viewer")])
    blocks = [_pcapng_block(0x0A0D0D0A, section)]
    for linktype, name, description in _PCAPNG_LINKS:
        body = struct.pack("<HHI", linktype, 0, 0)
        body += _pcapng_options([(2, name.encode()), (3, description.encode()), (9, bytes((6,)))])
        blocks.append(_pcapng_block(1, body))
    return b"".join(blocks)


def _ip_checksum(header: bytes) -> int:
    total = sum(struct.unpack(f"!{len(header) // 2}H", header))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def _gsmtap_subtype(protocol: str, row: dict[str, Any]) -> int:
    """The GSMTAP TETRA channel subtype for one row, or zero for other protocols."""
    name = (protocol or "").lower()
    if _GSMTAP_TYPES.get(name) != 0x05:
        return 0
    variant = _field_text(row, "variant", "channel_type", "subtype")
    key = str(variant or "").lower().replace("/", "-").replace("_", "-")
    if key in _GSMTAP_TETRA_SUBTYPES:
        return _GSMTAP_TETRA_SUBTYPES[key]
    kind = str(_field_text(row, "type") or "").lower()
    if kind in _GSMTAP_TETRA_TYPES:
        return _GSMTAP_TETRA_SUBTYPES[_GSMTAP_TETRA_TYPES[kind]]
    if name == "tetra-bsch":
        return _GSMTAP_TETRA_SUBTYPES["bsch"]
    # Older rows without a variant still decode as SCH/F, the common TETRA block.
    return _GSMTAP_TETRA_SUBTYPES["sch-f"]


def _gsmtap(protocol: str, raw: bytes, subtype: int = 0) -> bytes:
    """Wrap raw protocol bytes in IPv4/UDP/GSMTAP to port 4729, as Wireshark reads it."""
    name = (protocol or "").lower()
    gsmtap = (
        struct.pack(
            ">BBBBHbbIBBBB",
            2,  # version
            4,  # header length in 4-byte words, 16 bytes
            _GSMTAP_TYPES.get(name, 0),
            0,  # timeslot
            0,  # ARFCN
            0,  # signal dBm unknown
            0,  # SNR unknown
            0,  # frame number
            subtype,
            0,  # antenna
            0,  # sub slot
            0,  # reserved
        )
        + raw
    )
    udp_length = 8 + len(gsmtap)
    udp = struct.pack("!HHHH", 4729, 4729, udp_length, 0)
    total = 20 + udp_length
    ip = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, total, 0, 0, 64, 17, 0, b"\x7f\0\0\x01", b"\x7f\0\0\x01"
    )
    ip = ip[:10] + struct.pack("!H", _ip_checksum(ip)) + ip[12:]
    return ip + udp + gsmtap


def _field_number(row: dict[str, Any], *names: str) -> float | None:
    """A numeric decoder field, looking in the row fields and their decoded/facts levels."""
    raw_fields = row.get("fields")
    fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
    for level in (fields, fields.get("decoded"), fields.get("facts")):
        if not isinstance(level, dict):
            continue
        for name in names:
            value = level.get(name)
            if value is None or isinstance(value, bool):
                continue
            if isinstance(value, int | float) and math.isfinite(value):
                return float(value)
            if isinstance(value, str):
                try:
                    number = float(value)
                except ValueError:
                    continue
                if math.isfinite(number):
                    return number
    return None


def _field_text(row: dict[str, Any], *names: str) -> Any:
    raw_fields = row.get("fields")
    fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
    for level in (fields, fields.get("decoded"), fields.get("facts")):
        if not isinstance(level, dict):
            continue
        for name in names:
            if level.get(name) is not None:
                return level[name]
    return None


def _loratap(row: dict[str, Any], raw: bytes) -> bytes | None:
    """Prefix payload bytes with a LoRaTap version 0 header, or None if no frequency is known."""
    frequency = row.get("freq_hz")
    if not isinstance(frequency, int | float) or isinstance(frequency, bool):
        frequency = _field_number(row, "frequency_hz", "freq_hz")
    if frequency is None or not (0 < frequency <= 0xFFFFFFFF):
        return None
    frequency = round(frequency)
    bandwidth_hz = row.get("bandwidth_hz")
    if not isinstance(bandwidth_hz, int | float) or isinstance(bandwidth_hz, bool):
        bandwidth_hz = _field_number(row, "bandwidth_hz", "bandwidth")
    bandwidth = 0
    if bandwidth_hz is not None and bandwidth_hz > 0:
        steps = round(bandwidth_hz / 125_000)
        if 0 <= steps <= 255:
            bandwidth = steps
    factor = _field_number(row, "factor", "spreading_factor", "sf")
    if factor is None and bandwidth_hz and bandwidth_hz > 0:
        symbol_rate = _field_number(row, "symbol_rate")
        if symbol_rate is not None and symbol_rate > 0:
            factor = round(math.log2(bandwidth_hz / symbol_rate))
    spreading = int(factor) if factor is not None and 5 <= int(factor) <= 12 else 0
    snr = row.get("snr_db")
    if not isinstance(snr, int | float) or isinstance(snr, bool):
        snr = _field_number(row, "snr_db", "snr")
    snr_byte = 0
    if snr is not None and math.isfinite(snr):
        snr_byte = max(-128, min(127, round(snr * 4))) & 0xFF
    sync = _field_text(row, "sync", "sync_word")
    sync_byte = None
    if isinstance(sync, int) and not isinstance(sync, bool) and 0 <= sync <= 255:
        sync_byte = sync
    elif isinstance(sync, str):
        try:
            parsed = int(sync, 0)
        except ValueError:
            parsed = None
        if parsed is not None and 0 <= parsed <= 255:
            sync_byte = parsed
    if sync_byte is None:
        sync_byte = 0x34 if (row.get("type") or "").lower() == "lorawan" else 0x12
    # Version 0 has no coding-rate field: that was added in LoRaTap version 1.
    header = struct.pack(
        ">BBHIBBBBBBB",
        0,  # version
        0,  # padding
        15,  # header length in bytes
        frequency,
        bandwidth,
        spreading,
        255,  # packet RSSI unknown
        255,  # max RSSI unknown
        255,  # current RSSI unknown
        snr_byte,
        sync_byte,
    )
    return header + raw


def _pcapng_packet(row: dict[str, Any]) -> tuple[int, bytes] | None:
    """The link type and bytes of one clear row, or None when it has no usable raw frame."""
    if row.get("state") != "present" or row.get("encrypted"):
        return None
    raw_hex = row.get("raw_hex")
    if (
        not isinstance(raw_hex, str)
        or not raw_hex
        or len(raw_hex) % 2
        or not re.fullmatch(r"[0-9a-fA-F]+", raw_hex)
    ):
        return None
    linktype = _link_type(row.get("type"))
    if linktype is None:
        return None
    raw = bytes.fromhex(raw_hex)
    if linktype == 101:
        protocol = str(row.get("type") or "")
        raw = _gsmtap(protocol, raw, _gsmtap_subtype(protocol, row))
    elif linktype == 251 and not raw.startswith(_BLE_ACCESS_ADDRESS):
        raw = _BLE_ACCESS_ADDRESS + raw
    elif linktype == 270:
        wrapped = _loratap(row, raw)
        if wrapped is None:
            return None
        raw = wrapped
    return linktype, raw


def _pcapng_time(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta = when.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    micros = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if micros < 0:
        return None
    return (micros >> 32) & 0xFFFFFFFF, micros & 0xFFFFFFFF


def _pcapng_epb(linktype: int, when: Any, data: bytes) -> bytes | None:
    stamp_ = _pcapng_time(when)
    if stamp_ is None:
        return None
    interface = _PCAPNG_INDEX[linktype]
    body = struct.pack("<IIIII", interface, stamp_[0], stamp_[1], len(data), len(data)) + data
    return _pcapng_block(6, body)


async def _write_pcapng(
    conn: AsyncConnection, job: jobs.Job, at: dict[str, Any], part: Path
) -> bool:
    """Write SHB and IDB blocks, then one Enhanced Packet Block for each clear raw frame."""
    found = await _next(conn, job)
    at.setdefault("skipped", 0)
    started = at.setdefault("started", False)

    def encode() -> tuple[bytes, int]:
        chunks = []
        skipped = 0
        if not started:
            chunks.append(_pcapng_header())
        for row in found:
            packet = _pcapng_packet(row)
            if packet is None:
                skipped += 1
                continue
            linktype, data = packet
            block = _pcapng_epb(linktype, row.get("time"), data)
            if block is None:
                skipped += 1
                continue
            chunks.append(block)
        return b"".join(chunks), skipped

    data, skipped = await asyncio.to_thread(encode)
    at["started"] = True
    at["skipped"] += skipped
    if data:
        at["size"] = await _disk(_put, part, at["size"], data)
    return not found


async def _write_waiting(
    conn: AsyncConnection, job: jobs.Job, at: dict[str, Any], rows: Path
) -> None:
    found = await _next(conn, job)
    if not found:
        at["listed"] = True
        at["columns"] = [*COLUMNS, *sorted(at["columns"])]
        return

    def lines() -> tuple[set[str], bytes]:
        fields = set(at["columns"]).union(*map(flat, found)).difference(COLUMNS)
        return fields, "".join(f"{_json(row)}\n" for row in found).encode()

    more, text = await asyncio.to_thread(lines)
    if len(more) + len(COLUMNS) > MOST_COLUMNS:
        message = f"These items have more than {MOST_COLUMNS:,} different fields, which is too many for a table. Export them as JSON, or one type at a time."
        raise Problem("too_many_columns", message)
    at["columns"] = sorted(more)
    at["waiting"] = await _disk(_put, rows, at["waiting"], text)


async def _write_csv(job: jobs.Job, at: dict[str, Any], part: Path, rows: Path) -> bool:
    columns = at["columns"]
    found, end = await _disk(_lines, rows, at["read"], BATCH)

    def table() -> bytes:
        rows = [[cells.get(name) for name in columns] for cells in map(flat, found)]
        return _csv(rows if at["size"] else [columns, *rows])

    at["size"] = await _disk(_put, part, at["size"], await asyncio.to_thread(table))
    at["read"] = end
    job.progress += len(found)
    if job.progress < job.spec["items"] * 2:
        if not found:
            raise Problem("file_changed", "The file of this export was changed or removed.")
        return False
    return True  # tidy() removes the other file, which a repeat of this step would need


# ---- Asking for one, and what it says


async def start(
    conn: AsyncConnection, settings: Settings, format_: Any, selection: UUID, base: str
) -> UUID:
    """Export every item of a frozen list."""
    if format_ not in tuple(FORMATS):  # which also takes a value that has no hash
        raise Problem("bad_format", f"The format is {', '.join(FORMATS)}.")
    await asyncio.to_thread(folder, settings)
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    row = await (
        await conn.execute(
            """SELECT items,(SELECT count(*) FROM viewer.job WHERE kind=%s
                AND state IN ('waiting','running'))
            FROM viewer.selection WHERE id=%s FOR SHARE""",
            (KIND, selection),
        )
    ).fetchone()
    if not row:
        raise Problem("no_selection", "There is no such list of items.", 404)
    items, waiting = row
    if not items:
        raise Problem("nothing_to_do", "There is no item in this list.", 409)
    if items > MOST_ITEMS:
        message = f"This list has {items:,} items, and a file can have up to {MOST_ITEMS:,}. Choose a shorter time or more filters."
        raise Problem("too_many", message, 409)
    if waiting >= MOST_OPEN:
        message = "Other exports are still being written. Try again when one is done."
        raise Problem("exports_busy", message, 503, retry=True)
    spec = {"format": format_, "selection": str(selection), "items": items, "base": base}
    return await jobs.add(conn, KIND, spec, items * (2 if format_ == "csv" else 1))


def named_items(given: Any) -> list[tuple[str, UUID]]:
    """Validate a bounded selection and remove repeated references in order."""
    if not isinstance(given, list) or not 0 < len(given) <= MOST_NAMED:
        raise Problem("bad_items", f"Give from 1 to {MOST_NAMED:,} items, or a selection.")
    wanted = []
    for one in given:
        key, uid = (one.get("key"), one.get("recording")) if isinstance(one, dict) else (None, None)
        if not (
            isinstance(key, str)
            and isinstance(uid, str)
            and re.fullmatch("[0-9a-f]{64}", key)
            and re.fullmatch("[0-9a-f]{32}", uid)
        ):
            raise Problem("bad_items", "An item has its whole key and its recording.")
        wanted.append((key, UUID(uid)))
    return list(dict.fromkeys(wanted))


async def fix(conn: AsyncConnection, given: Any) -> UUID:
    """Write down a list of items that were chosen one by one, the newest first."""
    wanted = named_items(given)
    row = await (
        await conn.execute(
            f"""WITH made AS (INSERT INTO viewer.selection(items) VALUES(%s) RETURNING id),
            put AS (INSERT INTO viewer.selection_item(selection,place,key,recording)
                SELECT made.id,row_number() OVER (ORDER BY e.t DESC NULLS LAST,e.uid DESC,w.n),
                    w.key,w.recording
                FROM made,unnest(%s::text[],%s::uuid[]) WITH ORDINALITY w(key,recording,n)
                LEFT JOIN recording r ON r.uid=w.recording
                LEFT JOIN {store.KEYED_EVENT.format(w="w")})
            SELECT id FROM made""",
            (len(wanted), [key for key, _ in wanted], [uid for _, uid in wanted]),
        )
    ).fetchone()
    assert row
    return row[0]


async def _found(conn: AsyncConnection, number: UUID) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(
            """SELECT *,finished+%s AS until,now() AS now FROM viewer.job
            WHERE id=%s AND kind=%s""",
            (KEEP, number, KIND),
        )
        if row := await cursor.fetchone():
            return row
    raise Problem("no_export", "There is no such export.", 404)


def _items(n: int) -> str:
    return f"{n:,} {'item' if n == 1 else 'items'}"


async def show(conn: AsyncConnection, number: UUID) -> dict[str, Any]:
    """The state of one export. Only one that is done and still kept has a "file"."""
    row = await _found(conn, number)
    spec, state = row["spec"], row["state"]
    items = spec["items"]
    written = max(0, row["progress"] - (items if spec["format"] == "csv" else 0))
    stopped = f"{written:,} of {items:,} rows were written, and there is no file."
    message = None
    if state == "done" and row["until"] <= row["now"]:
        state, message = "expired", "This file was removed after a day. Export the items again."
    elif state == "done" and row["result"].get("expired"):
        state, message = (
            "expired",
            "The viewer made room for newer exports. Export the items again.",
        )
    elif state == "failed":
        message = f"The export failed. {row['error']} {stopped}"
    elif state == "cancelled":
        message = f"The export was stopped. {stopped}"
    done = state == "done"
    when = row["made"].astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return {
        "id": str(number),
        "state": state,
        "format": spec["format"],
        "items": items,
        "written": written,
        "share": row["progress"] / row["total"],
        "message": message,
        "made": stamp(row["made"]),
        "until": stamp(row["until"]) if done else None,
        "bytes": row["result"]["size"] if done else None,
        "skipped": row["result"].get("skipped", 0) if done else 0,
        "name": f"airsweeper-{_items(items).replace(' ', '-').replace(',', '')}-{when}.{spec['format']}",
        "file": f"/api/v1/exports/{number}/file" if done else None,
    }


_CSV_CLEAR = frozenset(
    """key state moved_to time seconds kind type type_title family frame_type freq_hz bandwidth_hz
    snr_db level_db checked encrypted sample_start tags favourite note links.item links.spectrum
    links.receptions""".split()  # noqa: SIM905 - easier to read
)


def _column_parts(name: str) -> tuple[str, ...]:
    """Read a flattened field name, including its escaped dots and backslashes."""
    parts, part, escaped = [], [], False
    for char in name:
        if escaped:
            part.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ".":
            parts.append("".join(part))
            part = []
        else:
            part.append(char)
    if escaped:
        part.append("\\")
    parts.append("".join(part))
    return tuple(parts)


def _csv_clear(name: str) -> bool:
    if name in _CSV_CLEAR:
        return True
    if name.startswith("fields."):
        path = _column_parts(name[7:])
        if path[:1] == ("partial_decode",):
            return len(path) == 2 and path[1] in {"reason", "corrected", "fields"}
        return content.shows(path, None)
    if name.startswith("signal.detail."):
        return False
    return name.startswith(
        (
            "identities",
            "call.",
            "conversation.",
            "signal.",
            "recording.",
            "decoder.",
        )
    )


_CHUNK = 1 << 16
_SPACES = b" " * _CHUNK


def _spaces(target, count: int) -> None:
    """Write whitespace in bounded pieces so padding never becomes one large value."""
    while count >= _CHUNK:
        target.write(_SPACES)
        count -= _CHUNK
    if count:
        target.write(_SPACES[:count])


def _write_json_row(target, line: bytes) -> None:
    row = _redacted(json.loads(line.rstrip(bytes((13, 10, 44)))))
    ending = b"," if line.rstrip(bytes((13, 10))).endswith(b",") else b""
    ending += b"\n" if line.endswith(b"\n") else b""
    target.write(_json(row).encode() + ending)


def _rewrite_jsonl(source, target, changed: set[int]) -> set[int]:
    """Rewrite changed JSONL rows in place, padding each with spaces to keep the file size."""
    seen = set()
    place = 0
    for line in source:
        place += 1
        if place not in changed:
            target.write(line)
            continue
        seen.add(place)
        ending = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
        body = line[: len(line) - len(ending)] if ending else line
        row = _redacted(json.loads(body))
        made = _json(row).encode()
        if len(made) > len(body):
            raise Problem("file_changed", "The file of this export was changed.")
        target.write(made + b" " * (len(body) - len(made)) + ending)
    return seen


def _rewrite_json(source, target, changed: set[int]) -> set[int]:
    """Rewrite changed rows; return which of the changed places were present."""
    seen = set()
    place = 0
    marker = b'{"key":'
    mode = "prefix"
    prefix = bytearray()
    row = bytearray()
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        pos = 0
        while pos < len(chunk):
            if mode == "prefix":
                need = len(marker) - len(prefix)
                take = min(need, len(chunk) - pos)
                piece = chunk[pos : pos + take]
                newline = piece.find(b"\n")
                if newline != -1:
                    prefix.extend(piece[: newline + 1])
                    target.write(prefix)
                    prefix.clear()
                    pos += newline + 1
                    continue
                prefix.extend(piece)
                pos += take
                if len(prefix) < len(marker):
                    continue
                if bytes(prefix) == marker:
                    place += 1
                    if place in changed:
                        seen.add(place)
                        row = bytearray(prefix)
                        mode = "buffer"
                    else:
                        target.write(prefix)
                        mode = "stream"
                else:
                    target.write(prefix)
                    mode = "stream"
                prefix.clear()
            elif mode == "stream":
                newline = chunk.find(b"\n", pos)
                if newline == -1:
                    target.write(chunk[pos:])
                    pos = len(chunk)
                else:
                    target.write(chunk[pos : newline + 1])
                    pos = newline + 1
                    mode = "prefix"
            else:
                newline = chunk.find(b"\n", pos)
                if newline == -1:
                    row.extend(chunk[pos:])
                    pos = len(chunk)
                else:
                    row.extend(chunk[pos : newline + 1])
                    pos = newline + 1
                    _write_json_row(target, bytes(row))
                    row.clear()
                    mode = "prefix"
    if mode == "prefix" and prefix:
        target.write(prefix)
    elif mode == "buffer" and row:
        _write_json_row(target, bytes(row))
    return seen


def _csv_cells(raw: bytes) -> list[str | None]:
    """Read a CSV header without the default field limit of csv.reader."""
    cells: list[str | None] = []
    field = bytearray()
    quoted = False
    was_quoted = False
    at_start = True
    end = len(raw)
    while end and raw[end - 1] in (10, 13):
        end -= 1
    pos = 0
    while pos < end:
        byte = raw[pos]
        if quoted:
            if byte == 34:
                if pos + 1 < end and raw[pos + 1] == 34:
                    field.append(34)
                    pos += 2
                    continue
                quoted = False
                pos += 1
                continue
            field.append(byte)
            pos += 1
        elif at_start and byte == 34:
            quoted = True
            was_quoted = True
            at_start = False
            pos += 1
        elif byte == 44:
            cells.append(field.decode() if was_quoted or field else None)
            field.clear()
            was_quoted = False
            at_start = True
            pos += 1
        else:
            field.append(byte)
            at_start = False
            pos += 1
    cells.append(field.decode() if was_quoted or field else None)
    return cells


def _csv_header(source) -> tuple[bytes, list[str | None]]:
    raw = bytearray()
    quoted = False
    while True:
        line = source.readline()
        if not line:
            break
        raw.extend(line)
        if line.count(b'"') % 2:
            quoted = not quoted
        if not quoted:
            break
    if not raw or quoted:
        raise Problem("file_changed", "The file of this export was changed.")
    return bytes(raw), _csv_cells(bytes(raw))


def _csv_field_action(header: list[str | None], field: int) -> str:
    if field >= len(header):
        raise Problem("file_changed", "The file of this export was changed.")
    name = header[field]
    if name == "encrypted":
        return "true"
    return "copy" if name is not None and _csv_clear(name) else "skip"


def _rewrite_csv(source, target, changed: set[int]) -> set[int]:
    """Rewrite changed rows; return which of the changed places were present."""
    header_raw, header = _csv_header(source)
    target.write(header_raw)
    seen = set()
    place = 0
    at_start = True
    row_changed = False
    in_quotes = False
    field = 0
    action = "skip"
    pending_cr = False
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        pos = 0
        while pos < len(chunk):
            if at_start:
                place += 1
                row_changed = place in changed
                if row_changed:
                    seen.add(place)
                in_quotes = False
                field = 0
                action = _csv_field_action(header, 0) if row_changed else "skip"
                pending_cr = False
                if row_changed and action == "true":
                    target.write(b'"true"')
                at_start = False
            if not row_changed:
                if in_quotes:
                    quote = chunk.find(b'"', pos)
                    if quote == -1:
                        target.write(chunk[pos:])
                        pos = len(chunk)
                    else:
                        target.write(chunk[pos : quote + 1])
                        in_quotes = False
                        pos = quote + 1
                else:
                    quote = chunk.find(b'"', pos)
                    newline = chunk.find(b"\n", pos)
                    if newline != -1 and (quote == -1 or newline < quote):
                        target.write(chunk[pos : newline + 1])
                        pos = newline + 1
                        at_start = True
                    elif quote != -1:
                        target.write(chunk[pos : quote + 1])
                        in_quotes = True
                        pos = quote + 1
                    else:
                        target.write(chunk[pos:])
                        pos = len(chunk)
                continue
            if in_quotes:
                quote = chunk.find(b'"', pos)
                if quote == -1:
                    if action == "copy":
                        target.write(chunk[pos:])
                    pos = len(chunk)
                else:
                    if action == "copy":
                        target.write(chunk[pos : quote + 1])
                    in_quotes = False
                    pos = quote + 1
                continue
            if pending_cr:
                if chunk[pos] == 10:
                    target.write(b"\r\n")
                    pos += 1
                    at_start = True
                    pending_cr = False
                    continue
                if action == "copy":
                    target.write(b"\r")
                pending_cr = False
                continue
            marks = (
                chunk.find(b'"', pos),
                chunk.find(b",", pos),
                chunk.find(b"\n", pos),
                chunk.find(b"\r", pos),
            )
            found = [one for one in marks if one != -1]
            if not found:
                if action == "copy":
                    target.write(chunk[pos:])
                pos = len(chunk)
                continue
            at = min(found)
            if action == "copy":
                target.write(chunk[pos:at])
            byte = chunk[at]
            pos = at + 1
            if byte == 34:
                if action == "copy":
                    target.write(b'"')
                in_quotes = True
            elif byte == 44:
                target.write(b",")
                field += 1
                action = _csv_field_action(header, field)
                if action == "true":
                    target.write(b'"true"')
            elif byte == 13:
                pending_cr = True
            else:
                target.write(b"\n")
                at_start = True
    if pending_cr and row_changed and action == "copy":
        target.write(b"\r")
    return seen


def _pad_csv(source, target, padding: int, changed: set[int]) -> None:
    """Add spaces inside the JSON list cell of each newly redacted row."""
    header_raw, header = _csv_header(source)
    target.write(header_raw)
    tags = header.index("tags")
    places = sorted(changed)
    base, extra = divmod(padding, len(places))
    shares = dict.fromkeys(places, base)
    for place in places[:extra]:
        shares[place] += 1
    place = 0
    at_start = True
    shared = False
    pad = 0
    injected = False
    in_quotes = False
    field = 0
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        pos = 0
        while pos < len(chunk):
            if at_start:
                place += 1
                pad = shares.get(place, 0)
                shared = pad > 0
                injected = not shared
                in_quotes = False
                field = 0
                at_start = False
            if injected:
                if in_quotes:
                    quote = chunk.find(b'"', pos)
                    if quote == -1:
                        target.write(chunk[pos:])
                        pos = len(chunk)
                    else:
                        target.write(chunk[pos : quote + 1])
                        in_quotes = False
                        pos = quote + 1
                else:
                    quote = chunk.find(b'"', pos)
                    newline = chunk.find(b"\n", pos)
                    if newline != -1 and (quote == -1 or newline < quote):
                        target.write(chunk[pos : newline + 1])
                        pos = newline + 1
                        at_start = True
                    elif quote != -1:
                        target.write(chunk[pos : quote + 1])
                        in_quotes = True
                        pos = quote + 1
                    else:
                        target.write(chunk[pos:])
                        pos = len(chunk)
                continue
            if in_quotes:
                quote = chunk.find(b'"', pos)
                if quote == -1:
                    target.write(chunk[pos:])
                    pos = len(chunk)
                else:
                    target.write(chunk[pos : quote + 1])
                    in_quotes = False
                    pos = quote + 1
                continue
            if field == tags:
                if pos == len(chunk):
                    break
                if chunk[pos] != 34:
                    raise Problem("file_changed", "The file of this export was changed.")
                target.write(b'"')
                _spaces(target, pad)
                in_quotes = True
                injected = True
                pos += 1
                continue
            marks = (chunk.find(b'"', pos), chunk.find(b",", pos), chunk.find(b"\n", pos))
            found = [one for one in marks if one != -1]
            if not found:
                target.write(chunk[pos:])
                pos = len(chunk)
                continue
            at = min(found)
            target.write(chunk[pos : at + 1])
            byte = chunk[at]
            pos = at + 1
            if byte == 34:
                in_quotes = True
            elif byte == 44:
                field += 1
            else:
                raise Problem("file_changed", "The file of this export was changed.")


def _redact(
    settings: Settings, number: UUID, format_: str, changed: set[int], expected: int
) -> None:
    """Redact changed rows in place without changing the file's recorded size."""
    here = folder(settings)
    target = path(settings, number, format_)
    notes_path = withheld(settings, number)
    lock_path = here / f"{number}.redact"
    with os.fdopen(
        os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        notes = bytearray(notes_path.read_bytes())
        changed = {place for place in changed if 0 < place <= len(notes) and not notes[place - 1]}
        if not changed:
            return
        info = target.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected:
            raise Problem("file_changed", "The file of this export was changed.")
        # JSON pads its rewritten copy in place; CSV writes a padded copy beside it.
        _reserve(here, expected * (2 if format_ == "csv" else 1))
        fd, raw_name = tempfile.mkstemp(prefix=f"{number}.", suffix=REWRITE_SUFFIX, dir=here)
        raw = Path(raw_name)
        final = None
        manifest = None
        try:
            source_fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
            if format_ == "json":
                with os.fdopen(source_fd, "rb") as source, os.fdopen(fd, "wb") as output:
                    seen = _rewrite_json(source, output, changed)
                    output.flush()
                    os.fsync(output.fileno())
            elif format_ == "jsonl":
                with os.fdopen(source_fd, "rb") as source, os.fdopen(fd, "wb") as output:
                    seen = _rewrite_jsonl(source, output, changed)
                    output.flush()
                    os.fsync(output.fileno())
            else:
                with os.fdopen(source_fd, "rb") as source, os.fdopen(fd, "wb") as output:
                    seen = _rewrite_csv(source, output, changed)
                    output.flush()
                    os.fsync(output.fileno())
            if not changed <= seen:
                raise Problem(
                    "list_changed", "The fixed list of this export is not whole any more."
                )
            padding = expected - raw.stat().st_size
            if padding < 0:
                raise Problem("file_changed", "The file of this export was changed.")
            if format_ == "json":
                _reserve(here, padding)
                with raw.open("r+b") as output:
                    output.seek(0, os.SEEK_END)
                    end = output.tell()
                    newline = False
                    if end:
                        output.seek(-1, os.SEEK_END)
                        newline = output.read(1) == b"\n"
                    if newline:
                        output.seek(-1, os.SEEK_END)
                        output.truncate()
                    _spaces(output, padding)
                    if newline:
                        output.write(b"\n")
                    output.flush()
                    os.fsync(output.fileno())
                if raw.stat().st_size != expected:
                    raise Problem("file_changed", "The file of this export was changed.")
                os.replace(raw, target)
            elif padding:
                _reserve(here, expected)
                fd, final_name = tempfile.mkstemp(
                    prefix=f"{number}.", suffix=REWRITE_SUFFIX, dir=here
                )
                final = Path(final_name)
                with raw.open("rb") as source, os.fdopen(fd, "wb") as output:
                    _pad_csv(source, output, padding, changed)
                    output.flush()
                    os.fsync(output.fileno())
                if final.stat().st_size != expected:
                    raise Problem("file_changed", "The file of this export was changed.")
                os.replace(final, target)
            else:
                os.replace(raw, target)
            for place in changed:
                notes[place - 1] = 1
            _reserve(here, len(notes))
            fd, manifest_name = tempfile.mkstemp(
                prefix=f"{number}.", suffix=REWRITE_SUFFIX, dir=here
            )
            manifest = Path(manifest_name)
            with os.fdopen(fd, "wb") as output:
                output.write(bytes(notes))
                output.flush()
                os.fsync(output.fileno())
            os.replace(manifest, notes_path)
        finally:
            raw.unlink(missing_ok=True)
            if final is not None:
                final.unlink(missing_ok=True)
            if manifest is not None:
                manifest.unlink(missing_ok=True)


async def ready(conn: AsyncConnection, settings: Settings, number: UUID) -> dict[str, Any]:
    """show() for a file that may be sent now, or the reason why not."""
    found = await show(conn, number)
    if found["state"] in ("waiting", "running"):
        raise Problem("not_finished", "This export is not finished.", 409, retry=True)
    if not found["file"]:
        raise Problem("no_file", str(found["message"]), 410)
    row = await _found(conn, number)
    # An item can turn out to be encrypted after it was written, for example by a better decoder.
    try:
        without, size = await asyncio.to_thread(_kept, settings, number, found["format"])
    except OSError:
        raise Problem("no_file", "The file of this export is no longer there.", 410) from None
    if size != found["bytes"] or len(without) != found["items"]:
        raise Problem("file_changed", "The file of this export was changed.", 409)
    await conn.execute("SET LOCAL jit=off")
    now = await conn.execute(
        f"""{_HERE} SELECT h.place FROM here h
        CROSS JOIN LATERAL (SELECT * FROM event WHERE id=h.id OFFSET 0) e
        LEFT JOIN call c ON c.event_id=e.id
        WHERE {content.ENCRYPTED}
            AND get_byte(%(without)s::bytea,h.place::int-1)=0""",
        {
            "selection": row["spec"]["selection"],
            "after": 0,
            "most": MOST_ITEMS,
            "without": without,
        },
    )
    changed = {place for (place,) in await now.fetchall()}
    if changed:
        if found["format"] == "pcapng":
            # A packet block cannot be shortened in place without moving every later block.
            # Refuse it instead of ever sending bytes that have become withheld.
            raise Problem(
                "no_file",
                "An item turned out to be encrypted. Export the items again.",
                410,
            )
        await _disk(_redact, settings, number, found["format"], changed, found["bytes"])
    return found


# ---- Cleaning up


async def _trim(conn: AsyncConnection, here: Path, budget: int) -> None:
    """Keep the newest finished exports that fit. Serialise workers until the job commits."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))
    rows = await conn.execute(
        """WITH kept AS (
            SELECT id,sum((result->>'size')::bigint + (spec->>'items')::bigint)
                OVER (ORDER BY finished DESC,seq DESC) AS bytes
            FROM viewer.job WHERE kind=%s AND state='done'
                AND finished>now()-%s AND result->>'expired' IS NULL)
        UPDATE viewer.job j SET result=j.result || '{"expired":true}'::jsonb
        FROM kept k WHERE j.id=k.id AND k.bytes>%s RETURNING j.id""",
        (KIND, KEEP, budget),
    )
    expired = await rows.fetchall()

    def remove() -> None:
        for (number,) in expired:
            for suffix in (*FORMATS, "withheld", "rows", "redact"):
                (here / f"{number}.{suffix}").unlink(missing_ok=True)

    if expired:
        await _disk(remove)


@jobs.every(60)
async def tidy(db: Database) -> None:
    """Remove the files of exports that failed, were stopped or are a day old, and their lists."""
    if not jobs.settings or not jobs.settings.copies:
        return
    here = await _disk(folder, jobs.settings)
    # In this order, because an export that starts meanwhile must not lose its file.
    files = await _disk(lambda: list(here.iterdir()))
    async with db.edit(60) as conn:
        if not await refresh.existing(conn, "viewer.job"):
            return
        await _trim(conn, here, jobs.settings.export_limit_bytes)
        rows = await conn.execute(
            """SELECT id,state='done' FROM viewer.job WHERE kind=%s
            AND (state IN ('waiting','running') OR state='done'
                AND result->>'expired' IS NULL AND finished>now()-%s)""",
            (KIND, KEEP),
        )
        wanted = {str(number): done async for number, done in rows}

    def remove() -> None:
        for file in files:
            number, _, kind = file.name.partition(".")
            if number in wanted and not (
                wanted[number] and (kind in ("part", "rows") or kind.endswith(REWRITE_SUFFIX))
            ):
                continue
            if kind.endswith(REWRITE_SUFFIX):
                try:
                    fd = os.open(here / f"{number}.redact", os.O_RDWR | os.O_NOFOLLOW, 0o600)
                except FileNotFoundError:
                    file.unlink(missing_ok=True)
                    continue
                except OSError:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    continue
                try:
                    file.unlink(missing_ok=True)
                finally:
                    os.close(fd)
                continue
            file.unlink(missing_ok=True)

    await _disk(remove)
    async with db.edit(60) as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))  # start() needs its list
        # A list that a change was made from belongs to the history of that change. One that nothing
        # was made from, because its dialog was closed, goes after a day too.
        await conn.execute(
            """DELETE FROM viewer.selection s
            WHERE NOT EXISTS(SELECT FROM viewer.change_set c WHERE c.selection=s.id)
                AND NOT EXISTS(SELECT FROM viewer.job j WHERE j.kind=%(kind)s
                    AND j.spec->>'selection'=s.id::text AND (j.state IN ('waiting','running')
                        OR j.state='done' AND j.result->>'expired' IS NULL
                            AND j.finished>now()-%(keep)s))
                AND (s.made<now()-%(keep)s OR EXISTS(SELECT FROM viewer.job j
                    WHERE j.kind=%(kind)s AND j.spec->>'selection'=s.id::text))""",
            {"kind": KIND, "keep": KEEP},
        )
