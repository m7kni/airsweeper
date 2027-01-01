"""Summarise checked infrastructure broadcasts, not subscriber or payload data."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, LiteralString, NamedTuple

from airsweeper.viewer.refresh.trunked import field

_DMR = ("dmr", "dmr-tier3")
_TETRA = ("tetra", "tetra-data")
PROTOCOLS = _DMR + _TETRA
_VARIANTS = (
    "Tier III",
    "Hytera Tier III",
    "Capacity Max",
    "Connect Plus",
    "Capacity Plus",
    "Linked Capacity Plus",
    "Hytera XPT",
)
_MODELS = ("tiny", "small", "large", "huge")
_DMR_TYPES = ("CSBK", "MBC header", "short link control")
_TETRA_TYPES = ("sysinfo", "network-broadcast", "access-assign", "sync")
# A TETRA SYSINFO can *announce* that the cell supports encryption. That bit does
# not make this checked broadcast encrypted or license reading any traffic on it.
WHERE: LiteralString = f"""e.checked='passed' AND NOT e.encrypted
    AND {field("protected")} IS DISTINCT FROM 'true'
    AND {field("protected_voice")} IS DISTINCT FROM 'true'
    AND {field("access_label")} IS NULL
    AND ((e.protocol_id IN (SELECT id FROM protocol WHERE name IN ('dmr','dmr-tier3'))
        AND e.frame_type IN ('CSBK','MBC header','short link control')
        AND ({field("site")} IS NOT NULL OR {field("network")} IS NOT NULL
            OR {field("system")} IS NOT NULL OR {field("rest_slot")} IS NOT NULL
            OR {field("neighbours")} IS NOT NULL OR {field("neighbour")} IS NOT NULL))
    OR (e.protocol_id IN (SELECT id FROM protocol WHERE name IN ('tetra','tetra-data'))
        AND e.frame_type IN ('sysinfo','network-broadcast','access-assign','sync')))"""


def _json(name: LiteralString) -> LiteralString:
    return f"coalesce(nullif(e.fields#>'{{decoded,{name}}}','null'),e.fields->'{name}')"


_FIELDS = (
    "variant",
    "model",
    "network",
    "system",
    "site",
    "mcc",
    "mnc",
    "location_area",
    "rest_slot",
    "service",
    "main_carrier",
    "registration_required",
    "registration",
    "access_restricted",
    "air_interface_encryption",
    "access_code_1",
    "access_code_2",
    "neighbour",
    "neighbours",
)


def columns(monthly: bool) -> LiteralString:
    # TETRA carries the network from BSCH into the following broadcasts as a party.
    at = "AND x.t=e.t" if monthly else ""
    pick = ",".join(f"{_json(name)} AS {name}" for name in _FIELDS)
    return f"""e.event_key AS key,r.uid AS recording,e.t,e.freq_hz,e.frame_type,
        (SELECT name FROM protocol WHERE id=e.protocol_id) AS protocol,
        (SELECT min(p.value) FROM event_party x JOIN party p ON p.id=x.party_id
            WHERE x.event_id=e.id {at} AND x.role='network' AND p.scheme='tetra-network'
            HAVING min(p.value)=max(p.value)) AS network_party,
        coalesce({_json("colour_code")},{_json("colour")}) AS colour,{pick}"""


def _code(value: object, maximum: int = 65535) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 13:
        value = int(value)
    return value if type(value) is int and 0 <= value <= maximum else None


def _pick(value: object, choices: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in choices else None


def _network(row: dict[str, Any]) -> tuple[int | None, int | None]:
    mcc, mnc = _code(row["mcc"], 1023), _code(row["mnc"], 16383)
    if None not in (mcc, mnc):
        return mcc, mnc
    a, _, b = (row["network_party"] or "").partition(":")
    return _code(a, 1023), _code(b, 16383)


def _neighbours(row: dict[str, Any]) -> list[dict[str, int | str]] | None:
    raw = row["neighbours"]
    if not isinstance(raw, list):
        if row["neighbour"] is None:
            return None
        raw = [row["neighbour"]]
    found = []
    for entry in raw[:32]:
        if not isinstance(entry, dict):
            entry = {"site": entry}
        site = _code(entry.get("identifier", entry.get("site")))
        if site is None:
            continue
        neighbour: dict[str, int | str] = {"site": site}
        for name in ("network", "rest_slot", "channel", "carrier", "mcc", "mnc", "location_area"):
            if (number := _code(entry.get(name))) is not None:
                neighbour[name] = number
        hz = _code(entry.get("frequency_hz"), 9_999_999_999_999)
        if not hz and row["protocol"] in _TETRA:
            # The optional carrier extension supplies the band, offset, duplex
            # spacing and reverse-operation bits. Only the first two locate the
            # downlink, using the same raster as the reader's SYSINFO measurement.
            extension = _code(entry.get("carrier_extension"), 1023)
            carrier = _code(entry.get("carrier"), 4095)
            if extension is not None and carrier is not None:
                hz = (
                    (extension >> 6) * 100_000_000
                    + carrier * 25_000
                    + (0, 6250, -6250, 12500)[extension >> 4 & 3]
                )
        if hz and hz > 0:
            neighbour["frequency_hz"] = hz
        if model := _pick(entry.get("model"), _MODELS):
            neighbour["model"] = model
        if neighbour not in found:
            found.append(neighbour)
    return found


def _one(found: set[int]) -> int | None:
    return next(iter(found)) if len(found) == 1 else None


class _Dmr(NamedTuple):
    variant: str | None
    model: str | None
    network: int | None
    site: int | None
    colour: int | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> _Dmr:
        return cls(
            _pick(row["variant"], _VARIANTS),
            _pick(row["model"], _MODELS),
            _code(row["network"]),
            _code(row["site"]),
            _code(row["colour"], 15),
        )

    def fits(self, anchor: _Dmr) -> bool:
        return all(
            heard is None or heard == known for heard, known in zip(self, anchor, strict=True)
        )


def summarise(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep evidence local to each observation and take the latest report of each fact."""
    areas: dict[tuple, set[int]] = defaultdict(set)
    colours: dict[tuple, set[int]] = defaultdict(set)
    dmr: dict[tuple, set[_Dmr]] = defaultdict(set)
    # Attach sparse broadcasts only to an unambiguous anchor within their recording.
    for row in rows:
        if row["protocol"] in _DMR:
            heard = _Dmr.from_row(row)
            if heard.site is not None:
                dmr[row["recording"], row["freq_hz"]].add(heard)
        elif row["protocol"] in _TETRA:
            anchor = (row["recording"], row["freq_hz"], *_network(row))
            if row["frame_type"] == "sysinfo" and (area := _code(row["location_area"])) is not None:
                areas[anchor].add(area)
            if row["frame_type"] == "sync" and (colour := _code(row["colour"], 63)) is not None:
                colours[anchor].add(colour)

    sites: dict[tuple, dict[str, Any]] = {}
    for row in rows:
        hz, frame = row["freq_hz"], row["frame_type"]
        facts: dict[str, Any]
        if row["protocol"] in _TETRA:
            if frame not in _TETRA_TYPES or frame == "sync":
                continue
            # An isolated access assignment is not itself a site observation.
            mcc, mnc = _network(row)
            anchor = (row["recording"], hz, mcc, mnc)
            area = _code(row["location_area"])
            if area is None and None not in (mcc, mnc):
                area = _one(areas[anchor])
            if frame == "access-assign" and area is None:
                continue
            colour = _code(row["colour"], 63)
            if colour is None:
                colour = _one(colours[anchor])
            key = ("TETRA", mcc, mnc, area, colour, hz, row["recording"] if area is None else None)
            facts = {
                "mcc": mcc,
                "mnc": mnc,
                "location_area": area,
                "colour": colour,
                "main_carrier": _code(row["main_carrier"], 4095),
            }
            control = frame in ("sysinfo", "network-broadcast")
        else:
            if frame not in _DMR_TYPES:
                continue
            identity = _Dmr.from_row(row)
            system_code = _code(row["system"])
            if identity.site is None and system_code is None:
                # Connect Plus CSBK neighbours, for example, name only adjacent sites.
                anchors = [a for a in dmr[row["recording"], hz] if identity.fits(a)]
                if len(anchors) == 1:
                    [identity] = anchors
            # Without a network, keep observations at one frequency separate.
            key = (
                "DMR",
                identity,
                system_code if identity.site is None else None,
                hz if identity.network is None or identity.site is None else None,
                row["recording"] if identity.site is None else None,
            )
            facts = {
                "variant": identity.variant,
                "model": identity.model,
                "network": identity.network,
                "site": identity.site,
                "system_code": system_code,
                "colour": identity.colour,
                "rest_slot": _code(row["rest_slot"], 31),
            }
            control = row["service"] == "control channel"
        for flag in (
            "registration_required",
            "registration",
            "access_restricted",
            "air_interface_encryption",
        ):
            if isinstance(row[flag], bool):
                facts[flag] = row[flag]
        if (neighbours := _neighbours(row)) is not None:
            facts["neighbours"] = neighbours
        if frame == "access-assign":
            codes = {_code(row[name], 3) for name in ("access_code_1", "access_code_2")}
            facts["access_codes"] = sorted(code for code in codes if code is not None)
        if key not in sites:
            sites[key] = {
                "system": key[0],
                "last_seen": row["t"],
                "control_hz": set(),
                "rest_hz": set(),
                "observed_hz": set(),
                "frames": {},
            }
        result = sites[key]
        for name, value in facts.items():
            if value is not None:
                result.setdefault(name, value)
        if hz > 0:
            result["observed_hz"].add(hz)
            if control:
                result["control_hz"].add(hz)
            if row["service"] == "rest channel":
                result["rest_hz"].add(hz)
        result["frames"].setdefault(
            frame, {"type": frame, "key": row["key"], "recording": row["recording"].hex}
        )

    for result in sites.values():
        for name in ("control_hz", "rest_hz", "observed_hz"):
            result[name] = sorted(result[name])
        result["frames"] = list(result["frames"].values())
        result.setdefault("neighbours", [])
    return list(sites.values())
