"""Private single-channel readers. Discovery does not import optional demodulators."""

from importlib import import_module
from importlib.util import find_spec

from airsweeper.packet_protocols import registration

# Explicit offline modes, not harvest readers. Values are the device family and channel rate.
OFFLINE_PICTURE_READERS = {"wefax": ("amateur", 12000)}

_PACKETS = registration()
_FAMILIES = {
    **_PACKETS.reader_families,
    "listen_waveforms": (
        "slotted-fsk",
        "countdown-fsk",
        "repeated-block-fsk",
        "short-sync-fsk",
        "paired-mark-ook",
    ),
    "listen_dme": ("dme",),
    "listen_nav_ident": ("nav-ident",),
}
PACKET_READERS = {
    mode: module
    for module, modes in _FAMILIES.items()
    if find_spec(f"airsweeper.{module}") is not None
    for mode in modes
}
# These can return rows without a check. A burst of qam-10000 has one if its code passes.
MEASUREMENT_READERS = {
    k: v for k, v in PACKET_READERS.items() if k in {"dme", "nav-ident", *_PACKETS.measured}
}
# The file bank cuts narrow channels. Only advertise modes it can carry.
NARROW_MODES = tuple(mode for mode in _PACKETS.narrow_modes if mode in PACKET_READERS)
OFFLINE_PACKET_RATES = {
    mode: rate for mode, rate in _PACKETS.offline_rates.items() if mode in PACKET_READERS
}


def reader(mode: str):
    if mode not in PACKET_READERS:
        raise ValueError("unknown packet mode")
    return import_module(f"airsweeper.{PACKET_READERS[mode]}")


class ReaderError(ValueError):
    """An external process failed. The channel can be retried."""
