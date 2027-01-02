"""What an item may show, in the detail panel, exports and picture gallery.

An encrypted item says when, where on the dial, how strong, from whom to whom and of what type it
was. These are the names of what may be shown, and everything else is withheld. So a field that a
new decoder brings stays away until somebody adds its name here.

A name is right for this list if it is still in the clear, or measured, when the content is
encrypted. Readings, positions, words, status codes, bytes and whatever is made from them are not.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from typing import Any

from airsweeper import listen_conversations

# Match the stored audio length first, including for older recordings.
SHORT_WARNING = listen_conversations.SHORT_WARNING
SHORT_CALL = "coalesce(c.audio_seconds,e.seconds)<=%(_short_seconds)s::real"
SHORT_PARAMS = {"_short_seconds": listen_conversations.SHORT_SECONDS}


def too_short(row: dict[str, Any]) -> bool:
    """Apply the same limit to the call and the individual models' readings."""
    seconds = row["audio_seconds"]
    if seconds is None:
        seconds = row["seconds"]
    return seconds is not None and seconds <= listen_conversations.SHORT_SECONDS


# A decoded obfuscated, scrambled, RAS or default-key row is open over the air, not encrypted.
WEAK = """(coalesce(e.fields->>'protection',e.fields#>>'{decoded,protection}','')
        IN ('obfuscated','scrambled')
    OR coalesce(e.fields->>'key_source',e.fields#>>'{decoded,key_source}','')
        IN ('default','published')
    OR coalesce(e.fields->>'default_key',e.fields#>>'{decoded,default_key}','false')='true'
    OR coalesce(e.fields->>'algorithm',e.fields#>>'{decoded,algorithm}','')
        IN ('basic','Hytera basic'))"""
# A message can also have only a protected body. The fields of the decoder say so, and not the
# column. Written so that the indexes of the search copy find such messages among millions.
MARKED = f"""(e.encrypted OR (NOT {WEAK} AND (e.fields @> '{{"protected":true}}'
    OR e.fields @> '{{"decoded":{{"protected":true}}}}')))"""
# For a statement with parameters, on event e and call c.
ENCRYPTED = f"coalesce({MARKED} OR c.status LIKE 'encrypted%%',false)"

# Fields of a decoder.
FIELDS = frozenset(
    """
    source source_id destination destination_id sender receiver target talkgroup group address
    address_type addresses id parties
    utc start_utc onset_utc seconds duration_s time_basis time_window_s timing sample_offset
    sample_start length_samples event_index metadata_only
    frequency_hz freq_hz control_hz mhz width_hz bandwidth_hz channel rf_channel main_carrier
    ctcss_hz dcs_code
    snr snr_db level_db dbfs
    system system_id system_code network site model manufacturer medium version colour colour_code
    color nac ran mcc mnc location_area slot grant_slot rest_slot feature_set call_id
    type subtype frame_type message_type call_type pdu_type slot_type kind mode protocol variant
    service service_options opcode function sap extended_sap packet_format blocks sequence priority
    emergency
    encrypted protected cipher_type algorithm key_id encryption_mode air_interface_encryption
    protection key_source default_key privacy_evidence access_restricted access_label
    payload_state payload_skipped
    check passed checked certainty crc corrected_bits corrected_words phase_corrected_bits
    phase_corrected_words address_corrected payload_checked payload_crc_present
    modulation symbol_rate deviation_hz occupied_hz line_hz sync layout frame_bits repeat_seconds
    group_id factor coding_rate profile_hint
    decoder decoder_version radio
    """.split()  # noqa: SIM905 - easier to read
)
# Columns of the tables, which have one meaning each. "status" is that of the call, and in a field
# it can be all that a message says.
COLUMNS = FIELDS | {"t", "status", "signal_group", "group_note", "evidence"}
# The parts of an item, as the panel and the export call them.
PARTS = frozenset(
    """
    key recording kind type type_title family encrypted reason state moved_to
    time seconds freq_hz bandwidth_hz snr_db level_db frame_type checked sample_start
    identities call conversation signal heard source decoder runs
    fields corrections tags favourite note
    """.split()  # noqa: SIM905
)
STORED = "It names a stored file."  # instead of a text that does
STORED_FIELDS = frozenset(("file", "recording", "image"))
_PARTY = frozenset(("scheme", "value", "role"))
_AROUND = ("decoded", "facts")  # a decoder's fields can lie in one of these
PARTIAL_REASONS = ("check_failed", "repeat_only", "no_check", "truncated")
DMR_PRIVACY_EVIDENCE = (
    "EMB indication",
    "PI header",
    "terminator LC",
    "embedded LC",
    "voice LC header",
    "decoder event",
    "clear copy",
    "encrypted copy",
    "stored clear copy",
)


def call_metadata(row: dict[str, Any], protocol: str | None) -> dict[str, Any]:
    """Project only typed observations, obeying the same field redaction as item details."""
    stored = row["fields"]
    if not isinstance(stored, dict):
        return {}
    found: dict[str, Any] = {}
    for level in (stored, stored.get("decoded")):
        if not isinstance(level, dict):
            continue
        tone, code = level.get("ctcss_hz"), level.get("dcs_code")
        peak, evidence = level.get("audio_peak_dbfs"), level.get("privacy_evidence")
        if type(tone) in (int, float) and 0 < tone < 1_000:
            found.setdefault("ctcss_hz", tone)
        if isinstance(code, str) and re.fullmatch(r"[0-7]{3}", code):
            found.setdefault("dcs_code", code)
        if type(peak) in (int, float) and -100 <= peak <= 0:
            found.setdefault("audio_peak_dbfs", peak)
        if protocol == "dmr" and isinstance(evidence, str) and evidence in DMR_PRIVACY_EVIDENCE:
            found.setdefault("privacy_evidence", evidence)
    return (
        {name: value for name, value in found.items() if shows((name,), value)}
        if row["encrypted"]
        else found
    )


def _access_code(value: Any, limit: int) -> int | None:
    if type(value) is int and 0 <= value <= limit:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):
        number = int(value)
        if 0 <= number <= limit:
            return number
    return None


def call_access(fields: Any) -> dict[str, Any]:
    """Access codes and network identity from typed decoder fields, obeying field redaction."""
    if not isinstance(fields, dict):
        return {}
    levels = [level for level in (fields, fields.get("decoded")) if isinstance(level, dict)]
    found: dict[str, Any] = {}
    for name, limit in (("ran", 1023), ("nac", 4095)):
        for level in levels:
            value = _access_code(level.get(name), limit)
            if value is not None and shows((name,), value):
                found[name] = value
                break
    for level in levels:
        for name in ("network", "system"):
            value = level.get(name)
            if isinstance(value, str | int) and not isinstance(value, bool):
                text = str(value).strip()
                if text and len(text) <= 60 and shows((name,), text):
                    found["network"] = text
                    break
        if "network" in found:
            break
    if "network" not in found:
        for level in levels:
            mcc, mnc = level.get("mcc"), level.get("mnc")
            if all(isinstance(v, str | int) and not isinstance(v, bool) for v in (mcc, mnc)):
                text = f"{mcc}:{mnc}"
                if (
                    len(text) <= 60
                    and shows(("mcc",), mcc)
                    and shows(("mnc",), mnc)
                    and shows(("network",), text)
                ):
                    found["network"] = text
                    break
    return found


def partial_decode(fields: Any, places: Sequence[str]) -> dict[str, Any] | None:
    """Return only the marker metadata, never arbitrary content from a protected row."""
    marker = fields.get("partial_decode") if isinstance(fields, dict) else None
    if not isinstance(marker, dict) or marker.get("reason") not in PARTIAL_REASONS:
        return None
    kept = {"reason": marker["reason"]}
    count = marker.get("corrected")
    if type(count) is int and count >= 0:
        kept["corrected"] = count
    names = marker.get("fields")
    decoded = fields.get("decoded")
    if (
        isinstance(decoded, dict)
        and isinstance(names, list)
        and names
        and all(
            isinstance(name, str)
            and name.strip()
            and name in decoded
            and not any(place in name for place in places)
            for name in names
        )
    ):
        kept["fields"] = names
    return kept


def stored_names(fields: Any) -> Iterator[str]:
    """The stored file references of an item, even if repeated under another field later."""
    if isinstance(fields, dict):
        for level in (fields, *(fields.get(name) for name in _AROUND)):
            if isinstance(level, dict):
                for name, value in level.items():
                    if name.lower() in STORED_FIELDS and isinstance(value, str) and value:
                        yield value


def stored_places(path: str | None, mp3: str | None, fields: Any) -> list[str]:
    """What no text of an item may hold: its whole places, and a name if it looks like a file's."""
    places = [place for place in (path, mp3, *stored_names(fields)) if place]
    names = [name for place in places if "." in (name := place.rsplit("/", 1)[-1])]
    return [place for place in places if "/" in place] + names


def words(row: dict[str, Any], text: str | None) -> str | None:
    """A text of an item, or what stands for one that names a stored file. The row says which."""
    places = stored_places(row["path"], row["mp3"], row["fields"])
    return STORED if text and any(place in text for place in places) else text


def shows(path: Sequence[str], value: Any, allowed: frozenset[str] = FIELDS) -> bool:
    """Whether an encrypted item may show this value. "path" has each name on the way to it.

    Each of them must be allowed, so nothing passes inside a list or an object. For one of those the
    answer only says whether to look inside, and each value in it is asked about by itself.
    """
    names = [name.lower() for name in path]
    inside = isinstance(value, dict | list)
    if names and names[0] in _AROUND:
        names = names[1:]
        if not names:
            return isinstance(value, dict)
    if names and names[0] == "parties":
        return _PARTY.issuperset(names[1:]) and (inside or len(names) == 2)
    return bool(names) and allowed.issuperset(names)


def without(parts: dict[str, Any]) -> dict[str, Any]:
    """The parts of an encrypted item, with nothing in those that it may not show."""
    return {
        name: value if name in PARTS else type(value)() if isinstance(value, dict | list) else None
        for name, value in parts.items()
    }
