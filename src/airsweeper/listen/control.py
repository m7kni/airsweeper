"""Control-channel replay from a single 48 kHz cut."""

from datetime import UTC, timedelta

from airsweeper.listen import Batch, dpmr, edacs, nxdn, p25, smartnet
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.recordings import Cut
from airsweeper.listen.sync import receive
from airsweeper.listen_metadata import (
    PacketOnsets,
    packet_identity,
    packet_tolerance,
    partial_event,
)
from airsweeper.listen_store import POSITION_CHECKS


def read(
    iq: IQ,
    cut: Cut,
    hz: int,
    mode: str,
    *,
    extended: bool | None = None,
    receive_channels: range = range(0x1DF),
    transmit_channels: range | None = None,
    partials: bool = False,
) -> Batch:
    reader, check = {
        "dpmr-data": (dpmr.frames, "paired CCH Hamming and CRC7"),
        "nxdn-data": (nxdn.frames, "LICH parity and FACCH CRC"),
        "edacs": (edacs.frames, "BCH and repetition"),
        "smartnet": (smartnet.frames, "OSW parity and CRC10"),
        "p25-data": (p25.frames, "NID BCH"),
    }[mode]
    batch = Batch()
    site_history: nxdn.SiteHistory = {}
    dpmr_slow = dpmr.new_state() if mode == "dpmr-data" else None
    ahead = 3 * RATE if mode in ("p25-data", "nxdn-data") else RATE // 2
    margin = packet_tolerance(RATE, mode) if mode == "nxdn-data" else 0
    prev_edge = PacketOnsets(margin) if margin else None
    position_rows: list[tuple[dict, dict]] = []
    for start in range(0, len(iq), 4 * RATE):
        base = max(0, start - RATE // 2)
        part = iq[base : start + 4 * RATE + ahead]
        if len(part) < RATE // 20:
            prev_edge = None
            continue
        bank = receive(part)
        stop = start + 4 * RATE
        owned = range(start, stop)
        edge = PacketOnsets(margin) if margin else None
        if mode == "nxdn-data":
            rows = nxdn.frames(
                bank,
                site_history=site_history,
                base_sample=base,
                owned=owned,
                partials=partials,
            )
        elif mode == "dpmr-data":
            rows = dpmr.frames(
                bank,
                slow_state=dpmr_slow,
                base_sample=base,
                owned=owned,
                final=stop >= len(iq),
            )
        elif mode == "edacs":
            rows = edacs.frames(bank, extended=extended)
        elif mode == "smartnet":
            rows = smartnet.frames(
                bank, receive_channels=receive_channels, transmit_channels=transmit_channels
            )
        elif mode == "p25-data":
            rows = p25.frames(bank, partials=partials)
        else:
            rows = reader(bank)
        for delay, fields in rows:
            sample = base + round(RATE * delay)
            if sample not in owned:
                continue
            if (
                edge is not None
                and (sample - start < margin or stop - sample <= margin)
                and (key := packet_identity(mode, fields)) is not None
            ):
                if (
                    prev_edge is not None
                    and sample - start < margin
                    and prev_edge.near(key, sample)
                ):
                    continue
                if stop - sample <= margin:
                    edge.add(key, sample)
            if "partial_decode" in fields:
                row = {
                    "utc": (
                        cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)
                    ).isoformat(),
                    "frequency_hz": hz,
                    "sample_offset": cut.first + round(sample * cut.rate / RATE),
                    "mode": mode,
                    "decoder": mode,
                    "decoder_version": {
                        "p25-data": str(p25.VERSION),
                        "nxdn-data": str(nxdn.VERSION),
                    }.get(mode, "1"),
                    "passed": fields["passed"],
                    "partial_decode": fields["partial_decode"],
                    "decoded": fields["decoded"],
                }
                batch.messages.append(partial_event(row))
                continue
            kind, variant = fields["type"], fields.get("variant")
            verdict = check
            if mode == "nxdn-data" and variant == "cac":
                verdict = "LICH parity and CAC CRC16"
            elif mode == "p25-data" and kind == "link-control":
                inner = "Golay" if variant in ("hdu", "tdulc") else "Hamming"
                verdict = f"NID BCH, {inner} and Reed-Solomon"
            elif mode == "dpmr-data":
                verdict = {
                    "header": "paired MI Hamming and CRC8",
                    "end": "paired END Hamming and CRC7",
                }.get(kind, check)
            check_text = (
                "LICH parity and four SACCH CRC6"
                if mode == "nxdn-data" and variant == "sacch"
                else {
                    "data-packet": "LICH parity, block CRC and packet CRC32",
                    "scch": "LICH parity and adjacent SCCH CRC7",
                    "tsbk": "NID BCH and TSBK CRC16",
                    "mac": "DUID, RS parity and MAC CRC16"
                    if variant == "lcch"
                    else "DUID, RS parity and MAC CRC12",
                    "packet": "NID BCH, PDU CRC16 and CRC32",
                }.get(kind, verdict)
            )
            row = {
                "utc": (cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)).isoformat(),
                "frequency_hz": hz,
                "sample_offset": cut.first + round(sample * cut.rate / RATE),
                "mode": mode,
                "decoder": mode,
                "decoder_version": {
                    "p25-data": str(p25.VERSION),
                    "edacs": str(edacs.VERSION),
                    "dpmr-data": str(dpmr.VERSION),
                    "nxdn-data": str(nxdn.VERSION),
                    "smartnet": str(smartnet.VERSION),
                }.get(mode, "1"),
                "decoded": fields,
                "passed": True,
                "check": check_text,
            }
            batch.messages.append(row)
            position_rows.append((row, fields))
        prev_edge = edge
    # A later replay window can flush attached data into an owner row from an earlier
    # window, so publish positions only after every persistent-owner update has finished.
    position_format = {"nxdn-data": "nxdn", "dpmr-data": "dpmr"}.get(mode)
    if position_format in POSITION_CHECKS:
        for row, fields in position_rows:
            if "latitude" not in fields or "longitude" not in fields:
                continue
            batch.positions.append(
                {
                    "utc": row["utc"],
                    "frequency_hz": hz,
                    "sample_offset": row["sample_offset"],
                    "mode": mode,
                    "format": position_format,
                    "decoder": mode,
                    "decoder_version": row["decoder_version"],
                    "passed": True,
                    "check": row["check"],
                    "latitude": fields["latitude"],
                    "longitude": fields["longitude"],
                    **{
                        key: fields[key]
                        for key in (
                            "altitude_m",
                            "speed_kmh",
                            "course_deg",
                            "fix_time",
                            "source",
                            "destination",
                            "parties",
                            "measurements",
                        )
                        if key in fields
                    },
                }
            )
    return batch
