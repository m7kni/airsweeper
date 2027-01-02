"""Read ERMES System Information and checked address/message framing.

ETSI ETS 300 133-4 (1997) clauses 5.2 to 5.5, 6.2 to 6.5, 7 and 8 specify the
3125 baud 4-PAM/4-FSK sync, shortened BCH(30,18) code (generator polynomial
0x1ACD / 15315 octal, distance 6), System Information words, Address Partition
and Address Partition Terminator (0x24E188E4, coset syndrome 0x9BB at distance
6 from every BCH codeword), 9-codeword interleaved Message Partition codeblocks
and Message Delimiter (0x3579FBBB, same coset 0x9BB, distance 14 from APT),
and the 36-bit fixed message header.

A recording-level noise bound promotes a checked batch to decoded only when
the whole recording's false-pass probability stays below one in a million.
"""

from itertools import combinations

import numpy as np

from airsweeper.channel import Channel
from airsweeper.detectors.paging import Ermes, _Frequency
from airsweeper.listen_noise import label
from airsweeper.model import Candidate, Span

NAME = "ermes"
VERSION = 5
MODES = ("ermes",)
RATE = 50_000
_BAUD = Ermes.BAUD
_SYNC = np.array([int(x) * 3 for x in Ermes.START], dtype=np.uint8)
_GRAY = np.array([0, 1, 3, 2], dtype=np.uint8)
_WEIGHTS = 1 << np.arange(29, -1, -1)
# ETS 300 133-4 clauses 6.4 and 6.5.4: both lie in BCH coset 0x9BB (Hamming
# distance 6 from every valid BCH(30,18) codeword and 14 from each other).
_APT = 0x24E188E4
_MD = 0x3579FBBB
_CATEGORIES = ("tone", "numeric", "alphanumeric", "transparent")
# ETS 300 133-4 message body alphabets: 4-bit numeric and 7-bit alphanumeric.
_NUMERIC = "0123456789/ U-.%"
_ALPHA = "@?$??????? ?? ??            ????"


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


def _special_errors(word: int, target: int) -> int | None:
    errors = (word ^ target).bit_count()
    return errors if errors <= 2 else None


def _pack_18(words: list[int]) -> str:
    bits = 0
    for word in words:
        bits = (bits << 18) | word
    pad = (-18 * len(words)) % 8
    return (bits << pad).to_bytes((18 * len(words) + pad) // 8, "big").hex()


def _system(words) -> tuple[dict, list[int]] | None:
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
    row: dict = {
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
    return row, parts


def _parse_address_partition(words: list[int]) -> tuple[int, list[int], int, int] | None:
    """Parse address partition ending in >=1 APT on a 5 + 9*k codeword boundary."""
    addresses: list[int] = []
    apt_count = 0
    corrected = 0
    in_apt = False
    for index, coded in enumerate(words):
        apt_err = _special_errors(coded, _APT)
        if apt_err is not None:
            in_apt = True
            apt_count += 1
            corrected += apt_err
        elif in_apt:
            return None
        else:
            repair = _REPAIRS.get(_syndrome(coded))
            if repair is None:
                return None
            mask, errors = repair
            addresses.append((coded ^ mask) >> 12)
            corrected += errors
        count = index + 1
        if in_apt and count >= 5 and (count - 5) % 9 == 0:
            return count, addresses, apt_count, corrected
    return None


def _message_text(words: list[int], category: str) -> str | None:
    bits = "".join(f"{word:018b}" for word in words[2:])
    if category == "numeric":
        width, table = 4, _NUMERIC
    elif category == "alphanumeric":
        width, table = 7, None
    else:
        return None
    chars = []
    for start in range(0, len(bits) - width + 1, width):
        value = int(bits[start : start + width], 2)
        if table is not None:
            chars.append(table[value])
        elif value < len(_ALPHA):
            chars.append(_ALPHA[value])
        else:
            chars.append(chr(value))
    return "".join(chars)


def _parse_message_frame(words: list[int]) -> dict:
    # ETS 300 133-4 clause 6.5.1: 36-bit fixed message header (MSB first).
    header = (words[0] << 18) | words[1]
    local_address = (header >> 14) & 0x3FFFFF
    external = bool((header >> 8) & 1)
    additional_info = bool((header >> 7) & 1)
    vif = header & 0x7F
    item: dict = {
        "local_address": local_address,
        "initial_address": local_address >> 4,
        "batch": local_address & 0xF,
        "message_number": (header >> 9) & 0x1F,
        "external": external,
        "additional_info": additional_info,
        "codewords": len(words),
        "data_bits": (len(words) - 2) * 18,
        "frame_hex": _pack_18(words),
    }
    if not additional_info:
        category = _CATEGORIES[(vif >> 4) & 3]
        item["category"] = category
        item["urgent"] = bool((vif >> 3) & 1)
        item["alert"] = vif & 7
        if (text := _message_text(words, category)) is not None:
            item["text"] = text
    else:
        item["ait"] = (vif >> 4) & 7
        item["ain"] = vif & 0xF
    return item


def _parse_message_partition(bits) -> tuple[int, int, list[dict], int]:
    """De-interleave 9-codeword codeblocks and frame MD-bounded checked messages."""
    blocks = len(bits) // 270
    if not blocks:
        return 0, 0, [], 0
    # Clause 7.2: 9 codewords written by row and transmitted column by column.
    raw_words = (
        bits[: blocks * 270].reshape(blocks, 30, 9).transpose(0, 2, 1).reshape(-1, 30) @ _WEIGHTS
    )
    delimiters = 0
    corrected = 0
    messages: list[dict] = []
    current: list[int] | None = None
    for coded in raw_words.tolist():
        md_err = _special_errors(coded, _MD)
        if md_err is not None:
            delimiters += 1
            corrected += md_err
            if current is not None and len(current) >= 2:
                messages.append(_parse_message_frame(current))
            current = []
            continue
        if current is None:
            continue
        repair = _REPAIRS.get(_syndrome(coded))
        if repair is None:
            current = None  # Erasure invalidates this message frame.
            continue
        mask, errors = repair
        corrected += errors
        current.append((coded ^ mask) >> 12)
    if current is not None and len(current) >= 2:
        messages.append(_parse_message_frame(current))
    return blocks, delimiters, messages, corrected


def read(iq, rate, mode, context=None):
    """Read checked ERMES system information and address/message framing."""
    if mode not in MODES or rate < 16_000:
        raise ValueError("expected ERMES at 16 kS/s or more")
    x = np.asarray(iq, dtype=np.complex64)
    seconds = len(x) / rate
    # The batch BCH checks, fixed message header and delimiters are counted
    # conservatively as 48 effective bits over the whole recording.
    certainty = label(
        context,
        seconds=seconds,
        bits=48.0,
        trials_per_second=50_000.0,
    )
    if seconds < 75 / _BAUD:
        return
    subject = Channel(Candidate(-1, -6500, 6500, 0, 0, 0, 0, ()), rate, x, (Span(0, seconds),), 0)
    frequency = _Frequency(subject)
    symbol = rate / _BAUD
    for hit in frequency.search(Ermes.START, _BAUD, 0.85):
        if not frequency.holds(hit.at, 75, _BAUD):
            continue
        soft_si = frequency.after(hit, hit.at, 75, _BAUD)
        levels_si = np.digitize(soft_si, [-2 / 3, 0, 2 / 3])
        # Demand the whole 30-symbol two-level sync, not just its correlation.
        if not np.array_equal(levels_si[:30], _SYNC):
            continue
        dibits_si = _GRAY[levels_si[30:]]
        bits_si = np.column_stack((dibits_si >> 1, dibits_si & 1))
        parsed_si = _system(bits_si.reshape(3, 30) @ _WEIGHTS)
        if parsed_si is None:
            continue
        row, si_words = parsed_si
        total_words = 190 if row["batch"] == 15 else 154
        available_words = min(total_words, int((frequency.sum.size - 1 - hit.at) // (15 * symbol)))
        on_air_words = available_words
        if available_words >= 10:
            # Stop before the first word with sustained silence, not a single
            # low sample. Look across word boundaries for runs of half a symbol.
            sync_amp = float(np.median(np.abs(x[int(hit.at) : int(hit.at + 30 * symbol)])))
            word_edges = (hit.at + 15 * symbol * np.arange(5, available_words + 1)).astype(np.intp)
            quiet = np.abs(x[word_edges[0] : word_edges[-1]]) < 0.15 * sync_amp
            changes = np.flatnonzero(np.diff(quiet, prepend=False, append=False))
            starts, stops = changes[::2], changes[1::2]
            sustained = starts[stops - starts >= symbol / 2]
            if sustained.size:
                silence_at = word_edges[0] + sustained[0]
                on_air_words = 5 + int(np.searchsorted(word_edges[1:], silence_at, side="right"))
        if on_air_words >= 10:
            soft_rest = frequency.after(hit, hit.at + 75 * symbol, (on_air_words - 5) * 15, _BAUD)
            dibits_rest = _GRAY[np.digitize(soft_rest, [-2 / 3, 0, 2 / 3])]
            bits_rest = np.column_stack((dibits_rest >> 1, dibits_rest & 1)).reshape(-1)
            rest_words = (bits_rest.reshape(-1, 30) @ _WEIGHTS).tolist()
            addr = _parse_address_partition(rest_words)
            if addr is not None:
                addr_len, addresses, apt_count, addr_err = addr
                row["addresses"] = addresses
                row["address_partition_words"] = addr_len
                row["apt_count"] = apt_count
                row["corrected_bits"] += addr_err
                row["frame_hex"] = _pack_18(si_words + addresses)
                blocks, delimiters, messages, msg_err = _parse_message_partition(
                    bits_rest[addr_len * 30 :]
                )
                if blocks:
                    row["codeblocks"] = blocks
                    row["delimiters"] = delimiters
                    row["corrected_bits"] += msg_err
                if messages:
                    row["messages"] = messages
                    text = " ".join(m["text"] for m in messages if m.get("text")).strip()
                    if text:
                        row["text"] = text
        row["certainty"] = certainty
        yield (hit.at - symbol / 2) / rate, "ERMES BCH(30,18)", row
