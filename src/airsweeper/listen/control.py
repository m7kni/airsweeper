"""Control-channel replay from a single 48 kHz cut."""

from datetime import UTC, timedelta
from functools import partial

from airsweeper.listen import Batch, dpmr, edacs, nxdn, p25, smartnet
from airsweeper.listen.bank import IQ, RATE
from airsweeper.listen.recordings import Cut
from airsweeper.listen.sync import receive


def read(iq: IQ, cut: Cut, hz: int, mode: str) -> Batch:
    reader, check = {
        "dpmr-data": (partial(dpmr.frames, assemble=False), "paired CCH Hamming and CRC7"),
        "nxdn-data": (nxdn.frames, "LICH parity and FACCH CRC"),
        "edacs": (edacs.frames, "BCH and repetition"),
        "smartnet": (smartnet.frames, "OSW parity and CRC10"),
        "p25-data": (p25.frames, "NID BCH"),
    }[mode]
    slow_data = dpmr.SlowData() if mode == "dpmr-data" else None
    batch = Batch()
    site_history: nxdn.SiteHistory = {}
    ahead = 3 * RATE if mode in ("p25-data", "nxdn-data") else RATE // 2
    for start in range(0, len(iq), 4 * RATE):
        base = max(0, start - RATE // 2)
        part = iq[base : start + 4 * RATE + ahead]
        if len(part) < RATE // 20:
            continue
        bank = receive(part)
        owned = range(start, start + 4 * RATE)
        rows = (
            nxdn.frames(bank, site_history=site_history, base_sample=base, owned=owned)
            if mode == "nxdn-data"
            else reader(bank)
        )
        for delay, fields in rows:
            sample = base + round(RATE * delay)
            if sample not in owned:
                continue
            kind, variant = fields["type"], fields.get("variant")
            verdict = check
            if mode == "nxdn-data" and variant == "cac":
                verdict = "LICH parity and CAC CRC16"
            elif mode == "p25-data" and kind == "link-control":
                inner = "Golay" if variant in ("hdu", "tdulc") else "Hamming"
                verdict = f"NID BCH, {inner} and Reed-Solomon"
            elif slow_data is not None:
                slow_data.accept(sample / RATE, fields)
                verdict = {
                    "header": "paired MI Hamming and CRC8",
                    "end": "paired END Hamming and CRC7",
                }.get(kind, check)
            batch.messages.append(
                {
                    "utc": (
                        cut.start.astimezone(UTC) + timedelta(seconds=sample / RATE)
                    ).isoformat(),
                    "frequency_hz": hz,
                    "sample_offset": cut.first + round(sample * cut.rate / RATE),
                    "mode": mode,
                    "decoder": mode,
                    "decoder_version": {
                        "p25-data": "5",
                        "edacs": "2",
                        "nxdn-data": "5",
                        "dpmr-data": str(dpmr.VERSION),
                    }.get(mode, "1"),
                    "decoded": fields,
                    "passed": True,
                    "check": "LICH parity and four SACCH CRC6"
                    if mode == "nxdn-data" and variant == "sacch"
                    else {
                        "data-packet": "LICH parity, block CRC and packet CRC32",
                        "scch": "LICH parity and adjacent SCCH CRC7",
                        "tsbk": "NID BCH and TSBK CRC16",
                        "mac": "DUID, RS parity and MAC CRC16"
                        if variant == "lcch"
                        else "DUID, RS parity and MAC CRC12",
                        "packet": "NID BCH, PDU CRC16 and CRC32",
                    }.get(kind, verdict),
                }
            )
    return batch
