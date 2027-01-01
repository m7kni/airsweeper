"""The plain names of the types. Every screen and every reply takes them from here."""

from __future__ import annotations

import re
from functools import cache

from airsweeper import taxonomy

# Types that the list of signal types does not have under the decoder's own name.
_TITLES = {
    "airband-am": "Airband AM",
    "am": "AM voice",
    "dcs": "Digital squelch code (DCS)",
    "dmr-lrrp": "DMR location report",
    "fm": "FM voice",
    "marine-fm": "Marine FM",
    "mpt": "MPT 1327 signalling",
    "nfm": "Narrow FM voice",
    "nxdn-data": "NXDN data",
    "nxdn48": "NXDN 4800",
    "nxdn96": "NXDN 9600",
    "pocsag-512-batch": "POCSAG pager batch",
    "sensor-rtl433": "Sensor",
    "short-fm": "Short FM",
    "tetra": "TETRA",
    "tyre-rtl433": "Tyre pressure sensor",
    "unknown": "Unknown signal",
}


@cache
def title(name: str | None) -> str:
    """The plain name of a type."""
    if not name:
        return "Unknown type"
    known = taxonomy.load()
    if name in _TITLES or name in known:
        return _TITLES.get(name) or known[name].label
    first, *rest = re.split("[-_ ]+", name)
    return " ".join([first.upper() if len(first) < 5 else first.capitalize(), *rest])
