"""Date private MDC1200 and FleetSync messages from the shared burst reader."""

from datetime import timedelta

from airsweeper.calling import AUDIO, LOOKAHEAD, bursts
from airsweeper.listen.bank import RATE


def _parties(mode, fields):
    if mode == "mdc1200":
        # Documented 0x35/0x89 Call Alert and Selective Call double packets
        # name sender (block 2) and receiver (block 1). Single packets name the
        # sending unit across their opcodes; other double-packet combinations
        # do not settle roles.
        if "second_opcode" not in fields:
            yield {"scheme": mode, "role": "sender", "value": str(fields["unit"])}
        elif fields.get("source") is not None and fields.get("destination") is not None:
            yield {"scheme": mode, "role": "sender", "value": str(fields["source"])}
            yield {"scheme": mode, "role": "receiver", "value": str(fields["destination"])}
    else:
        from_fleet = fields["fleet"]
        to_fleet = fields.get("destination_fleet", from_fleet)
        if from_fleet is not None and fields["source"] is not None:
            yield {"scheme": mode, "role": "sender", "value": f"{from_fleet}/{fields['source']}"}
        if to_fleet is not None and fields["destination"] is not None:
            yield {
                "scheme": mode,
                "role": "receiver",
                "value": f"{to_fleet}/{fields['destination']}",
            }


def messages(iq, cut, hz):
    """Private checked messages on the original clock, once across chunk boundaries."""
    step = 4 * RATE
    lookahead = round(LOOKAHEAD * RATE)
    for first in range(0, len(iq), step):
        base = max(first - RATE // 4, 0)
        data = iq[base : first + step + lookahead]
        for at, _, mode, check, fields in bursts(data, RATE):
            sample = max(0, base + at * (RATE // AUDIO))
            if first <= sample < first + step:
                if parties := list(_parties(mode, fields)):
                    fields = {**fields, "parties": parties}
                yield {
                    "mode": mode,
                    "decoder": "fm-calling",
                    "decoder_version": 4,
                    "utc": (cut.start + timedelta(seconds=sample / RATE)).isoformat(),
                    "frequency_hz": hz,
                    "sample_offset": cut.first + round(sample * cut.rate / RATE),
                    "passed": True,
                    "check": check,
                    "decoded": fields,
                }
