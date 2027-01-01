"""Read ERMES public System Information, ETS 300 133-4 (1997) §§5.2, 5.3, 6, 8.

Only the three system words following sync are sliced. Subscriber addresses
and message blocks are deliberately not read or exported.
"""

from itertools import combinations

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.paging import Ermes, _Frequency
from airsweeper.model import Candidate, Span

NAME = "ermes"
VERSION = 1
MODES = ("ermes",)
RATE = 50_000
_BAUD = Ermes.BAUD
_SYNC = np.array([int(x) * 3 for x in Ermes.START], dtype=np.uint8)
_GRAY = np.array([0, 1, 3, 2], dtype=np.uint8)
_WEIGHTS = 1 << np.arange(29, -1, -1)


def _syndrome(word: int) -> int:
    for place in range(17, -1, -1):
        if word & (1 << (place + 12)):
            word ^= 0x1ACD << place
    return word


def _repairs() -> dict[int, tuple[int, int]]:
    # The shortened code has distance six; all error syndromes in this
    # table are distinct, and three errors cannot alias a repair.
    repairs = {0: (0, 0)}
    for bit in range(30):
        mask = 1 << bit
        repairs[_syndrome(mask)] = (mask, 1)
    for left, right in combinations(range(30), 2):
        mask = (1 << left) | (1 << right)
        repairs[_syndrome(mask)] = (mask, 2)
    return repairs


_REPAIRS = _repairs()


def _system(words) -> dict | None:
    parts: list[int] = []
    corrected = 0
    exact = 0
    for coded in words:
        word = int(coded)
        repair = _REPAIRS.get(_syndrome(word))
        if repair is None:
            return None
        mask, errors = repair
        exact += errors == 0
        corrected += errors
        parts.append((word ^ mask) >> 12)
    if not exact:
        return None
    si = (parts[0] << 18) | parts[1]
    ssi = parts[2]
    country, cycle, subsequence = si >> 29, (si >> 7) & 63, (si >> 4) & 7
    kind = ssi >> 14
    if country > 99 or cycle >= 60 or subsequence >= 5 or kind > 12:
        return None
    row = {
        "certainty": "measured",
        "country_code": country,
        "operator_code": (si >> 26) & 7,
        "paging_area": (si >> 20) & 63,
        "external_traffic": bool(si & (1 << 19)),
        "border_area": bool(si & (1 << 18)),
        "frequency_subset": (si >> 13) & 31,
        "cycle": cycle,
        "subsequence": subsequence,
        "batch": si & 15,
        "corrected_bits": corrected,
    }
    if kind == 0:
        zone = (ssi >> 11) & 7
        hour = (ssi >> 6) & 31
        day = (ssi >> 1) & 31
        if hour >= 24 or day == 0 or ssi & 1:
            return None
        row["zone"] = zone
    return row


def read(iq, rate, mode):
    """Return checked ERMES system words without entering a subscriber partition."""
    if mode not in MODES or rate < 16_000:
        raise ValueError("expected ERMES at 16 kS/s or more")
    x = np.asarray(iq, dtype=np.complex64)
    seconds = len(x) / rate
    if seconds < 75 / _BAUD:
        return
    subject = Channel(Candidate(-1, -6500, 6500, 0, 0, 0, 0, ()), rate, x, (Span(0, seconds),), 0)
    frequency = _Frequency(subject)
    symbol = rate / _BAUD
    for hit in frequency.search(Ermes.START, _BAUD, 0.85):
        if not frequency.holds(hit.at, 75, _BAUD):
            continue
        soft = frequency.after(hit, hit.at, 75, _BAUD)
        levels = np.digitize(soft, [-2 / 3, 0, 2 / 3])
        # Demand the whole 30-symbol two-level sync, not just its correlation.
        if not np.array_equal(levels[:30], _SYNC):
            continue
        dibits = _GRAY[levels[30:]]
        bits = np.column_stack((dibits >> 1, dibits & 1))
        row = _system(bits.reshape(3, 30) @ _WEIGHTS)
        if row is not None:
            yield (hit.at - symbol / 2) / rate, "ERMES BCH(30,18)", row
