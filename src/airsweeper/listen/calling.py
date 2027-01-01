"""Date private MDC1200 and FleetSync messages from the shared burst reader."""

from datetime import timedelta

from airsweeper.calling import AUDIO, bursts
from airsweeper.listen.bank import RATE


def _parties(mode, fields):
    if mode == "mdc1200":
        # The PTT ID opcode names the sender. The other unit/opcode
        # combinations do not necessarily identify the transmitting radio.
        if fields["opcode"] == 1:
            yield {"scheme": mode, "role": "sender", "value": str(fields["unit"])}
    elif fields["fleet"] is not None:
        for key, role in (("source", "sender"), ("destination", "receiver")):
            if fields[key] is not None:
                yield {"scheme": mode, "role": role, "value": f"{fields['fleet']}/{fields[key]}"}


def messages(iq, cut, hz):
    """Private checked messages on the original clock, once across chunk boundaries."""
    step = 4 * RATE
    guard = RATE // 4
    for first in range(0, len(iq), step):
        base = max(first - guard, 0)
        data = iq[base : first + step + guard]
        for at, _, mode, check, fields in bursts(data, RATE):
            sample = max(0, base + at * (RATE // AUDIO))
            if first <= sample < first + step:
                if parties := list(_parties(mode, fields)):
                    fields = {**fields, "parties": parties}
                yield {
                    "mode": mode,
                    "decoder": "fm-calling",
                    "decoder_version": 2,
                    "utc": (cut.start + timedelta(seconds=sample / RATE)).isoformat(),
                    "frequency_hz": hz,
                    "sample_offset": cut.first + round(sample * cut.rate / RATE),
                    "passed": True,
                    "check": check,
                    "decoded": fields,
                }
