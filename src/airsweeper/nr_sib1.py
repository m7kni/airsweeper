"""One clean NR SI-RNTI allocation, not a blind search or an error corrector.

TS 38.214 clause 5.1.2 (default allocation A, row 2), clause 5.1.3
(MCS table 1 and the small transport block size table):
12 resource blocks, seven data symbols, MCS 0 gives 240 transport bits.
TS 38.212 clauses 5.1, 5.2.2, 5.3.2, 5.4.2 and 7.2: CRC16, BG2,
Z = 32, RV 0, one layer. Only used by the optional station reader.
"""

import numpy as np
from numpy.typing import NDArray

# TS 38.212 V17.2.0 table 5.3.2-3: column and cyclic shift reduced
# modulo 32, lifting set 0 only. Omit the empty submatrices.
# fmt: off
GRAPH = (
    ((0, 9), (1, 21), (2, 12), (3, 26), (6, 29), (9, 13), (10, 0), (11, 0)),
    ((0, 7), (3, 6), (4, 29), (5, 29), (6, 2), (7, 28), (8, 0), (9, 28), (11, 0), (12, 0)),
    ((0, 17), (1, 18), (3, 12), (4, 20), (8, 16), (10, 1), (12, 0), (13, 0)),
    ((1, 8), (2, 26), (4, 30), (5, 8), (6, 17), (7, 22), (8, 18), (9, 0), (10, 0), (13, 0)),
    ((0, 19), (1, 22), (11, 7), (14, 0)),
    ((0, 7), (1, 9), (5, 2), (7, 31), (11, 7), (15, 0)),
    ((0, 27), (5, 4), (7, 13), (9, 28), (11, 30), (16, 0)),
    ((1, 1), (5, 19), (7, 12), (11, 3), (13, 20), (17, 0)),
    ((0, 14), (1, 30), (12, 6), (18, 0)),
    ((1, 11), (8, 13), (10, 29), (11, 23), (19, 0)),
    ((0, 11), (1, 25), (6, 0), (7, 21), (20, 0)),
    ((0, 11), (7, 12), (9, 18), (13, 24), (21, 0)),
    ((1, 31), (3, 15), (11, 14), (22, 0)),
    ((0, 19), (1, 2), (8, 6), (13, 30), (23, 0)),
    ((1, 19), (6, 17), (11, 3), (13, 8), (24, 0)),
    ((0, 19), (10, 15), (11, 21), (25, 0)),
    ((1, 11), (9, 14), (11, 8), (12, 18), (26, 0)),
    ((1, 30), (5, 28), (11, 18), (12, 0), (27, 0)),
    ((0, 28), (6, 2), (7, 18), (28, 0)),
    ((0, 23), (1, 20), (10, 25), (29, 0)),
    ((1, 26), (4, 9), (11, 29), (30, 0)),
    ((0, 12), (8, 10), (13, 18), (31, 0)),
    ((1, 30), (2, 31), (32, 0)),
    ((0, 23), (3, 11), (5, 14), (33, 0)),
    ((1, 14), (2, 11), (9, 8), (34, 0)),
    ((0, 4), (5, 28), (35, 0)),
    ((2, 29), (7, 15), (12, 0), (13, 26), (36, 0)),
    ((0, 8), (6, 23), (37, 0)),
    ((1, 2), (2, 5), (5, 7), (38, 0)),
    ((0, 18), (4, 28), (39, 0)),
    ((2, 7), (5, 16), (7, 9), (9, 20), (40, 0)),
    ((1, 10), (13, 1), (41, 0)),
    ((0, 18), (5, 12), (12, 6), (42, 0)),
    ((2, 4), (7, 4), (10, 11), (43, 0)),
    ((0, 19), (12, 21), (13, 4), (44, 0)),
    ((1, 25), (5, 8), (11, 31), (45, 0)),
    ((0, 12), (2, 6), (7, 26), (46, 0)),
    ((10, 27), (13, 23), (47, 0)),
    ((1, 31), (5, 2), (11, 6), (48, 0)),
    ((0, 15), (7, 12), (12, 2), (49, 0)),
    ((2, 0), (10, 11), (13, 24), (50, 0)),
    ((1, 1), (5, 5), (11, 22), (51, 0)),
)
# fmt: on


def transport(bits: NDArray[np.int8]) -> str | None:
    """Check every repetition, parity equation and the transport checksum."""
    # Undo QPSK bit interleaving. Skip 64 filler bits, not transmitted.
    circular = bits.reshape(-1, 2).T.ravel()
    if not np.array_equal(circular[1536:], circular[:480]):
        return None
    word = np.zeros((52, 32), dtype=np.int8)
    word[2:8] = circular[:192].reshape(6, 32)
    word[10:] = circular[192:1536].reshape(42, 32)
    # The first two columns are punctured. Rows 25 and 31 each involve
    # just one of them, so no iterative decoder is needed on a clean block.
    for row in (GRAPH[25], GRAPH[31]):
        (first, shift), (second, a), (third, b) = row
        word[first] = np.roll(word[second], shift - a) ^ np.roll(word[third], shift - b)
    for row in GRAPH:
        check = np.zeros(32, dtype=np.int8)
        for col, shift in row:
            check ^= np.roll(word[col], -shift)
        if check.any():
            return None
    data = word[:8].ravel()
    remainder = 0
    for bit in data:
        remainder = (remainder << 1) | int(bit)
        if remainder & 0x10000:
            remainder ^= 0x11021
    return "".join(map(str, data[:240])) if not remainder else None


def fields(bits: str) -> dict[str, int | str] | None:
    """TS 38.331 clause 6.2.2, minimal unaligned PER SIB1 with one PLMN."""
    # c1/SIB1, no optional SIB1 fields, one PLMN-IdentityInfo with TAC,
    # no RAN area code, one PLMN-Identity including MCC, two-digit MNC.
    if bits[:27] != "01" + "0" * 18 + "10" + "00001" or bits[39] != "0":
        return None
    digits = [int(bits[i : i + 4], 2) for i in (27, 31, 35, 40, 44)]
    if max(digits) > 9 or bits[108] != "1" or "1" in bits[109:]:
        return None
    return {
        "plmn": "".join(map(str, digits)),
        "tac": int(bits[48:72], 2),
        "cell_id": int(bits[72:108], 2),
    }
