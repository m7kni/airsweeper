"""Rates for private packet readers. Keep optional DSP imports out of CLI help."""

from collections import Counter
from importlib import import_module

from airsweeper.listen_readers import OFFLINE_PICTURE_READERS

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

FAMILIES = {
    "sigfox": {"sigfox": 250000},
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
    "sondes": dict.fromkeys(("rs41", "dfm", "m10", "m20"), 48000),
    "space": {
        "lrpt": 1000000,
        "hrpt": 6000000,
        "orbcomm": 48000,
        "inmarsat-c": 12000,
        "iridium": 1000000,
        "sat-telemetry": 96000,
    },
    "satellite": {"beacon-406": 48000, "beacon-homing": 48000},
    "srd": {
        "fhss-23000": 100000,
        "e9ca": 100000,
        "cc-76800": 250000,
        "cc-50000": 250000,
        "si443x": 250000,
        "paired-fsk": 250000,
        "paired-2400": 250000,
        "v23-kermit": 48000,
        "manchester-7812": 250000,
    },
    "pulses": {
        "repeated-ppm": 250000,
        "fsk-30000": 250000,
        "fsk-2504": 500000,
        "polled-20000": 100000,
    },
    "pulse_train": {"pulse-12": 25000},
    "ffsk_sync": {"ffsk-3b28": 24000},
    "mesh": {"lora": 500000, "lorawan": 500000, "meshtastic": 500000, "meshcore": 250000},
    "qam_packet": {"qam-10000": 25000},
    "enocean": {"enocean": 500000},
    "meters": {
        "mbus-2400": 48000,
        "mbus-n-b": 48000,
        "wmbus": 500000,
        "knx-rf": 500000,
        "wize-ld1200": 48000,
        "zigbee-subghz": 500000,
    },
    "sensors": {
        "telemetry-crc8": 150000,
        "toyota-tpms": 500000,
        "sensor-rtl433": 1000000,
        "tyre-rtl433": 1000000,
        "eurochron": 250000,
    },
    "sgb": {"beacon-406-sgb": 153600},
    "modes": {"ads-b": 4_000_000, "mode-s": 4_000_000},
    "uat": {"uat": 2_500_000},
    "home": {"ramses2": 500000, "zwave": 250000, "x3d": 500000},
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


def packets_with_checks(iq, rate, mode, **context):
    """Return standalone packets and available (passed, failed) frame totals."""
    if mode != "ramses2":
        return packets(iq, rate, mode, **context), None

    from airsweeper import listen_home

    counts = Counter()
    reports = list(_windows(iq, rate, mode, "home", listen_home, counts=counts))
    return reports, (counts["passed"], counts["failed"])


def packets(iq, rate, mode, **context):
    family, _ = LISTEN_DEVICES[mode]
    module = import_module("airsweeper.listen_" + family)
    # Mode S keeps address evidence and CPR halves across its own bounded windows.
    if family in ("amateur", "sondes", "space", "modes"):
        options = context if family == "amateur" else {}
        if mode in ("lrpt", "hrpt") and context.get("work"):
            options = {"output": context["work"]}
        if mode == "iridium" and context.get("hz"):
            options = {"centre": context["hz"]}
    elif family in _SIGNALLING:
        options = {}
    else:
        yield from _windows(iq, rate, mode, family, module)
        return
    for delay, check, data in module.read(iq, rate, mode, **options):
        yield delay, check, data, module.NAME, module.VERSION


def _windows(iq, rate, mode, family, module, *, counts=None):
    # Bound working memory on long captures. Assign a frame to the window
    # containing its onset, including when it ends in the next window.
    step = rate * (8 if family in PACKET_LOOKAHEAD else 1)
    pad = rate * PACKET_LOOKAHEAD.get(family, 1)
    lead = rate // PACKET_LEAD_DIVISOR
    if mode in ("e9ca", "x3d", "toyota-tpms"):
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
            options = {"owned": (pos - start, pos + step - start)} if family == "mesh" else {}
            rows = module.read(part, rate, mode, **options)
        for delay, check, data in rows:
            at = start + round(delay * rate)
            if pos <= at < min(pos + step, len(iq)):
                yield at / rate, check, data, module.NAME, module.VERSION
