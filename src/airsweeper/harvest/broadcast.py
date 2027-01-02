"""Checked public broadcast observations. Never write audio, raw frames or traffic."""

from __future__ import annotations

from dataclasses import dataclass, field

from airsweeper.channel import Channel
from airsweeper.detectors.base import Context
from airsweeper.detectors.broadcast import BroadcastFm, RdsChecks, Service
from airsweeper.listen_dab_metadata import search_dab_broadcast
from airsweeper.listen_gsm_broadcast import search_gsm_broadcast
from airsweeper.model import Certainty, Evidence
from airsweeper.sigmf import Meta

from . import events

# Prefer the RDS-specific reader when a plan asks for both FM aliases.
FM_READERS = ("metadata-rds", "metadata-wfm")
READERS = frozenset((*FM_READERS, "metadata-dab", "metadata-gsm"))
RDS_CHECK = "RDS block checks and offset sequence"
DAB_CHECK = "DAB FIB CRC"
GSM_SCH_CHECK = "GSM SCH parity"
GSM_CHECK = "GSM SCH parity and SI3 Fire code"
_FM = BroadcastFm()


@dataclass
class Reading:
    """Observations and independent check counts from one protected channel window."""

    observations: list[events.Event] = field(default_factory=list)
    found: list[Evidence] = field(default_factory=list)
    counts: tuple[int, int] | None = None


def _checked(
    meta: Meta,
    channel: Channel,
    name: str,
    evidence: Evidence,
    delay: float,
    check: str,
    fields: dict,
) -> events.Event:
    item = events.metadata(meta, channel, name, evidence)
    item[1].update(events.stamp(meta, channel, evidence.type, name, delay))
    # Declarations use index zero, including when they share the checked onset.
    item[1].update(fields, classification="checked", event_index=1, passed=True, check=check)
    return item


def read(meta: Meta, channel: Channel, name: str, context: Context) -> Reading:
    """Return only checked public fields. The caller keeps the whole passband protected."""
    result = Reading()
    if name in FM_READERS:
        service: Service = {}
        counts = RdsChecks()
        for evidence in _FM.examine(
            channel,
            context,
            service=service,
            checks=counts,
            public_fields=True,
            include_text=True,
        ):
            if evidence.type == "wfm":
                # The legacy detector may still report the measured pilot, but
                # only the public metadata reader owns the checked RDS result.
                result.found.append(evidence)
            elif evidence.certainty == Certainty.DECODED and (pi := service.get("pi")):
                result.found.append(evidence)
                fields = dict(service, blocks=evidence.facts["rds_blocks"])
                fields["parties"] = [{"scheme": "rds-pi", "role": "sender", "value": pi}]
                result.observations.append(
                    _checked(meta, channel, name, evidence, 0, RDS_CHECK, fields)
                )
        result.counts = counts.counts
        return result

    # Process each continuous section on its own so no decoder can join bursts over a gap.
    for piece, span in zip(channel.pieces, channel.times, strict=True):
        samples = channel.iq[piece]
        if name == "metadata-dab":
            checked = search_dab_broadcast(samples, channel.rate_hz)
            mode, check = "dab", DAB_CHECK
        elif name == "metadata-gsm":
            checked = search_gsm_broadcast(samples, channel.rate_hz, channel.centre_hz)
            mode, check = "gsm", GSM_CHECK
        else:
            raise ValueError(f"not a broadcast reader: {name}")
        if checked is None:
            continue
        delay, info = checked
        fields = dict(info)
        if mode == "gsm":
            if all(k in fields for k in ("mcc", "mnc", "lac", "cell_id")):
                cell = "/".join(str(fields[k]) for k in ("mcc", "mnc", "lac", "cell_id"))
                fields["parties"] = [{"scheme": "gsm-cell", "role": "sender", "value": cell}]
                check, count = GSM_CHECK, 2  # SCH and BCCH are independently checked
            else:
                check, count = GSM_SCH_CHECK, 1
        else:
            if "eid" in fields:
                fields["parties"] = [
                    {"scheme": "dab-eid", "role": "sender", "value": f"{fields['eid']:04X}"}
                ]
            check = DAB_CHECK
            count = fields["fic_blocks"]
            assert isinstance(count, int)
        delay += span.start - channel.times[0].start
        evidence = Evidence(mode, Certainty.DECODED)
        result.observations.append(_checked(meta, channel, name, evidence, delay, check, fields))
        result.found.append(evidence)
        result.counts = (count + (result.counts or (0, 0))[0], 0)
    return result
