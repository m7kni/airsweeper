"""Rates for private packet readers. Keep optional DSP imports out of CLI help."""

from collections import Counter
from functools import partial
from importlib import import_module
from types import SimpleNamespace

from airsweeper.listen_metadata import PacketOnsets, packet_identity, packet_tolerance
from airsweeper.listen_readers import OFFLINE_PICTURE_READERS, PACKET_READERS
from airsweeper.packet_protocols import registration

# fldigi 4.2.10 globals.h modem IDs. Other releases can renumber them.
_FL_PROFILES = (
    "4-125",
    "4-250",
    "4-500",
    "4-1000",
    "4-2000",
    "8-125",
    "8-250",
    "8-500",
    "8-1000",
    "8-2000",
    "16-500",
    "16-1000",
    "16-2000",
    "32-1000",
    "32-2000",
    "64-500",
    "64-1000",
    "64-2000",
)
FLDIGI = {
    **{
        f"8psk{s}": i
        for i, s in enumerate(
            (125, "125fl", "125f", 250, "250fl", "250f", 500, "500f", 1000, "1000f", "1200f"), 77
        )
    },
    **{f"psk{s}r": i for i, s in enumerate((125, 250, 500, 1000), 138)},
    **{
        f"contestia-{s}": i
        for i, s in enumerate((*_FL_PROFILES[:10], "16-250", *_FL_PROFILES[10:]), 3)
    },
    **{f"olivia-{s}": i for i, s in enumerate(_FL_PROFILES, 92)},
    **{f"dominoex{s}": i for i, s in enumerate((4, 5, 8, 11, 16, 22, 44, 88), 23)},
    **{f"mfsk{s}": i for i, s in enumerate((8, 16, 32, 4, 11, 22, 31, 64, 128, "64l", "128l"), 38)},
    **{
        f"mt63-{s}": i
        for i, s in enumerate(("500s", "500l", "1000s", "1000l", "2000s", "2000l"), 53)
    },
    **{f"psk{s}": i for i, s in enumerate((63, "63f", 125, 250, 500, 1000), 60)},
    **{f"qpsk{s}": i for i, s in enumerate((31, 63, 125, 250, 500), 72)},
    **{
        f"thor{s}": i
        for i, s in enumerate(
            (4, 5, 8, 11, 16, 22, 25, 32, 44, 56, "25x4", "50x1", "50x2", 100), 118
        )
    },
    **{f"throb{s}": i for i, s in enumerate((1, 2, 4, "x1", "x2", "x4"), 132)},
}

_DEVICES = {
    family: rates
    for family, rates in registration().device_families.items()
    if rates.keys() <= PACKET_READERS.keys()
}
FAMILIES = {
    **{k: v for k, v in _DEVICES.items() if k == "sigfox"},
    "amateur": {
        **dict.fromkeys(
            (
                *FLDIGI,
                "js8",
                "js8-fast",
                "js8-turbo",
                "js8-slow",
                "js8-ultra",
                "ardop",
                "packet-300",
                "packet-2400",
                "packet-2400-j",
                "packet-4800",
                "cw",
                "cw-fm",
                "rtty",
                "psk31",
                "fst4",
                "fst4w",
                "ft8",
                "ft4",
                "jt4",
                "jt65",
                "jt9",
                "msk144",
                "q65",
                "wspr",
                "sstv",
                "feldhell",
            ),
            48000,
        ),
        **{f"datv-dvbs-{k}": k * 2000 for k in (125, 250, 333, 500, 1000, 2000)},
        "atv-625-am": 8000000,
        "atv-625-fm": 8000000,
        "packet-19200": 96000,
        "packet-38400": 192000,
    },
    **_DEVICES,
}
# Observation readers handle whole cuts rather than packet windows. Keep VOR's
# 9960 Hz subcarrier outside the 48 kHz voice bank's tapered shoulder.
_SIGNALLING = {
    "dme": {"dme": 2000000},
    "nav_ident": {"nav-ident": 64000},
    "dvbt": {"dvbt-tps": 8000000},
}
FAMILIES.update(_SIGNALLING)
DEVICES = {
    mode: (family, rate) for family, rates in FAMILIES.items() for mode, rate in rates.items()
}
LISTEN_DEVICES = DEVICES | OFFLINE_PICTURE_READERS
PACKET_LOOKAHEAD = {"mesh": 10, "sigfox": 3, "pulse_train": 6, "ffsk_sync": 1}
PACKET_LEAD_DIVISOR = 20
# Earlier and later frames can confirm a candidate owned by the current window.
BEACON_CONTEXT = {"msf60": (61, 121), "dcf77": (61, 121), "tdf162": (61, 121), "dgps": (41, 61)}
BEACON_SEAM_S = 0.035  # Much shorter than any two successive beacon frames.
_PACKET_EDGES = frozenset({"e9ca", "knx-rf", "zigbee-subghz", "lorawan", "vdl2", "uat"})
# Readers that accept the recording Context for a recording-level noise bound.
CONTEXT_MODES = frozenset(
    {
        "ble-adv",
        "ieee802154",
        "dect",
        "ermes",
        "wize-ld1200",
        "msf60",
        "dcf77",
        "tdf162",
        "dgps",
        "inmarsat-c",
    }
)


def packets_with_checks(iq, rate, mode, **context):
    """Return standalone packets and available (passed, failed) frame totals."""
    if mode not in ("ramses2", "ffsk-3b28"):
        return packets(iq, rate, mode, **context), None

    family, _ = LISTEN_DEVICES[mode]
    module = import_module("airsweeper.listen_" + family)

    counts = Counter()
    reports = list(_windows(iq, rate, mode, family, module, counts=counts))
    return reports, (counts["passed"], counts["failed"])


def packets(iq, rate, mode, **context):
    family, _ = LISTEN_DEVICES[mode]
    module = import_module("airsweeper.listen_" + family)
    recording = context.get("context")
    if mode == "ble-adv":
        # Whitening depends on the tuned RF channel, not the baseband samples.
        bound = SimpleNamespace(
            NAME=module.NAME,
            VERSION=module.VERSION,
            read=partial(module.read, centre_hz=context.get("hz"), context=recording),
        )
        yield from _windows(iq, rate, mode, family, bound, context=recording)
        return
    # Mode S keeps address evidence and CPR halves across its own bounded windows.
    if family in ("amateur", "sondes", "space", "modes"):
        options = (
            {k: v for k, v in context.items() if k != "context"} if family == "amateur" else {}
        )
        if mode in ("lrpt", "hrpt") and context.get("work"):
            options = {"output": context["work"]}
        if mode == "iridium" and context.get("hz"):
            options = {"centre": context["hz"]}
            if "band_width" in context:
                options["band_width"] = context["band_width"]
        if mode == "inmarsat-c" and recording is not None:
            options = {"context": recording}
    elif mode == "nav-ident":
        options = {"centre_hz": context.get("hz")}
    elif family in _SIGNALLING:
        options = {}
    elif mode == "mains-energy":
        # The reader owns its bounded demodulation windows but charges the
        # original recording, not the window, for a decoded result.
        options = {"context": context.get("mains_context") or recording}
    elif mode == "enocean" and context.get("eep_context") is not None:
        options = {"eep_context": context["eep_context"]}
    else:
        yield from _windows(
            iq,
            rate,
            mode,
            family,
            module,
            partials=context.get("partials", False),
            context=recording,
        )
        return
    version = module.BAND_VERSION if "band_width" in options else module.VERSION
    for delay, check, data in module.read(iq, rate, mode, **options):
        yield delay, check, data, module.NAME, version


def _windows(
    iq, rate, mode, family, module, *, counts=None, soft=None, partials=False, context=None
):
    # Bound working memory on long captures. Assign a frame to the window
    # containing its onset, including when it ends in the next window.
    step = rate * (8 if family in PACKET_LOOKAHEAD else 1)
    pad = rate * PACKET_LOOKAHEAD.get(family, 1)
    lead = rate // PACKET_LEAD_DIVISOR
    beacon = mode in BEACON_CONTEXT
    last = -rate
    margin = packet_tolerance(rate, mode) if mode in _PACKET_EDGES else 0
    prev_edge = PacketOnsets(margin) if margin else None
    if beacon:
        before, after = BEACON_CONTEXT[mode]
        step, lead, pad = 60 * rate, before * rate, after * rate
    elif mode == "si443x":
        step, lead, pad = rate * 8, rate * 6, rate * 6
    elif mode in ("e9ca", "x3d", "toyota-tpms"):
        # Burst readers set gain and timing locally. Bound the worst case
        # (an uninterrupted carrier) without restarting every second.
        step, lead, pad = rate * 8, rate, rate
    for pos in range(0, len(iq), step):
        start = max(0, pos - lead)
        part = iq[start : pos + step + pad]
        if counts is not None:
            # Failed trials can have no row. Count them at the reader, where
            # their onsets are still available, not from the retained reports.
            owned = (pos - start, min(pos + step, len(iq)) - start)
            rows, (passed, failed) = module.read_counted(part, rate, mode, owned=owned)
            counts.update(passed=passed, failed=failed)
        else:
            options: dict = {"owned": (pos - start, pos + step - start)} if family == "mesh" else {}
            if soft is not None:
                options["soft"] = soft
            if partials and mode == "sensor-rtl433":
                options["partials"] = True
            if context is not None and mode in CONTEXT_MODES:
                options["context"] = context
            rows = module.read(part, rate, mode, **options)
        stop = min(pos + step, len(iq))
        edge = PacketOnsets(margin) if margin else None
        for delay, check, data in rows:
            at = start + round(delay * rate)
            if pos <= at < stop:
                if beacon:
                    if at - last <= BEACON_SEAM_S * rate:
                        continue
                    last = at
                elif (
                    check
                    and edge is not None
                    and (at - pos < margin or stop - at <= margin)
                    and (key := packet_identity(mode, data)) is not None
                ):
                    if prev_edge is not None and at - pos < margin and prev_edge.near(key, at):
                        continue
                    if stop - at <= margin:
                        edge.add(key, at)
                yield at / rate, check, data, module.NAME, module.VERSION
        prev_edge = edge
