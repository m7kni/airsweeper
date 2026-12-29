"""Invented encrypted items with a value in every place that the search copy has for one."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from airsweeper.viewer.fields import KNOWN

FILL = Path(__file__).parents[2] / "src/airsweeper/listen_fill.sql"
KINDS = ("call", "message", "frame", "signal")
# Written by hand: what everybody can hear of an encrypted item, and some of what nobody may see.
OPEN = frozenset(
    """source destination talkgroup group slot colour type service manufacturer algorithm key_id
    blocks packet_format frequency_hz duration_s width_hz snr_db level_db symbol_rate modulation
    decoder time_basis protected network""".split()  # noqa: SIM905
)
SECRET = frozenset(
    """text said transcript message payload body data frame_hex data_hex raw measurements status
    latitude longitude altitude_m speed_kmh course_deg temperature_C battery_ok moisture words
    register_high arguments field_1 action code button counter undecoded alternatives readings
    something_new""".split()  # noqa: SIM905
)
# What the tables themselves hold of the content.
STORED = ("SAID", "5ec2e7", "77.125", "11.0625", "33.0625", "4321.5", "765.5", "234.5")


def _names() -> set[str]:
    """Every field that the importer reads, that a filter knows, and some that nobody knows yet."""
    read = set(re.findall(r"f->>?'(\w+)'", FILL.read_text()))
    assert {"measurements", "parties", "speed_kmh", "line_hz"} <= read
    return (read | KNOWN | OPEN | SECRET) - {"parties", "protected"}


def marks(place: str) -> dict[str, str]:
    """A value of its own for each field."""
    return {name: f"<{place} {name}>" for name in _names()}


def fill(pg: Any, key: str, kind: str) -> None:
    """Put a value in every place of this item. No reader would, so nothing is left to luck."""
    fields: dict[str, Any] = {
        **marks("top"),
        "decoded": marks("decoded"),
        "facts": marks("facts"),
        # The form that listen_metadata.normalise() lets through.
        "measurements": [{"name": "<reading name>", "unit": "<reading unit>", "value": 77.125}],
        "parties": [
            {"scheme": "example", "role": "sender", "value": "EX-1", "said": "<party said>"}
        ],
        "service": {"type": "<open in open>", "text": "<secret in open>"},
        "header": {"type": "<open in secret>"},
        "addresses": ["<open list>", {"words": "<secret in list>"}],
    }
    [(event,)] = pg.execute(
        """UPDATE radio.event SET kind=%s,encrypted=true,raw='\\x5ec2e7',fields=%s,frame_type='example'
        WHERE event_key=%s RETURNING id""",
        (kind, json.dumps(fields), key),
    ).fetchall()
    for table in ("call", "position", "measurement", "document", "signal_shape"):
        pg.execute(f"DELETE FROM radio.{table} WHERE event_id=%s", (event,))
    values = {"id": event, "key": key}
    for statement in (
        """INSERT INTO radio.call(event_id,status,slot,colour,observed_encrypted,
            observed_available,restricted) VALUES(%(id)s,'encrypted',2,7,true,false,true)""",
        """INSERT INTO radio.position(event_id,t,geog,altitude_m,speed_kmh,course_deg,format)
            SELECT id,t,ST_SetSRID(ST_MakePoint(11.0625,33.0625),4326)::geography,4321.5,765.5,234.5,
            'example' FROM radio.event WHERE id=%(id)s""",
        """INSERT INTO radio.measurement(event_id,t,name,value,unit)
            SELECT id,t,'temperature',77.125,'C' FROM radio.event WHERE id=%(id)s""",
        """INSERT INTO radio.document(event_id,part,t,freq_hz,text,text_hash)
            SELECT id,part,t,freq_hz,'SAID '||part,uid FROM radio.event,
            unnest(ARRAY['message','transcript']) part WHERE id=%(id)s""",
        """INSERT INTO radio.signal_shape(event_id,modulation,symbol_rate,detail)
            VALUES(%(id)s,'example',4800,'{"text":"SAID in detail"}')""",
    ):
        pg.execute(statement, values)


def told(reply: Any) -> set[str]:
    """The marks that are anywhere in a reply or a file."""
    return set(re.findall("<[^<>]+>", json.dumps(reply)))


def check(shown: set[str], text: str) -> None:
    """The marks are the open ones and no secret one, and nothing of the tables is in the text."""
    assert not shown & {
        *("<reading name>", "<reading unit>", "<party said>"),
        *("<secret in open>", "<open in secret>", "<secret in list>"),
    }
    for name in SECRET:
        assert not {f"<{place} {name}>" for place in ("top", "decoded", "facts")} & shown, name
    for one in STORED:
        assert one not in text, one
