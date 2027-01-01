"""Invented P2 modulation from ETSI EN 302 755 V1.4.1, with no service IQ."""

from dataclasses import asdict

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import dvbt2_l1
from airsweeper.synth.base import crc
from tests.detectors.test_ofdm_metadata import _p1_fixture

_RATE = 9_142_857


def _codeword(info: bytes) -> np.ndarray:
    """Independent bitwise transmitter for the Table 40/42 test word."""
    # The product of the 12 short-frame generators in Table 7(b).
    polynomial = 0x14062DBEA9869B262CD23A39069528FE7D7D11905A5
    data = np.unpackbits(np.frombuffer(info, dtype=np.uint8))
    check = crc(data, 0x04C11DB7, 32, 0xFFFFFFFF).to_bytes(4, "big")
    words = np.unpackbits(np.frombuffer(info + check, dtype=np.uint8)).tolist()
    remainder = crc(np.array(words + [0] * 2872, "u1"), polynomial ^ (1 << 168), 168, 0)
    bch = np.unpackbits(np.frombuffer(remainder.to_bytes(21, "big"), dtype=np.uint8)).tolist()
    padded = words + [0] * 2872 + bch
    parity = [0] * 12960
    for i, bit in enumerate(padded):
        if bit:
            columns = (
                (6295, 9626, 304, 7695, 4839, 4936, 1660, 144, 11203, 5567, 6347, 12557)
                if i < 360
                else (9840, 12726, 4977)
            )
            for column in columns:
                parity[(column + (i % 360) * 36) % 12960] ^= 1
    for i in range(1, len(parity)):
        parity[i] ^= parity[i - 1]
    order = (
        27,
        13,
        29,
        32,
        5,
        0,
        11,
        21,
        33,
        20,
        25,
        28,
        18,
        35,
        8,
        3,
        9,
        31,
        22,
        24,
        7,
        14,
        17,
        4,
        2,
        26,
        16,
        34,
        19,
        10,
        12,
        23,
        1,
        6,
        30,
        15,
    )
    for group in order[:31]:
        parity[group::36] = [-1] * 360
    parity[order[31] : 328 * 36 : 36] = [-1] * 328
    return np.array(words + bch + [value for value in parity if value >= 0], dtype=np.uint8)


def _interleave(cells, odd):
    # ETSI Table 53(b). Route each input register bit to its destination,
    # assigning X[H(p)] to carrier p for 2K (opposite of even 32K).
    destinations = (3, 2, 7, 0, 1, 5, 8, 4, 9, 6) if odd else (0, 7, 5, 1, 8, 2, 6, 9, 3, 4)
    registers = [[0] * 10, [0] * 10, [0] * 9 + [1]]
    for i in range(3, 2048):
        prev = registers[i - 1]
        registers.append([prev[9] ^ prev[6], *prev[:-1]])
    addresses = []
    for i, row in enumerate(registers):
        h = 1024 * (i % 2) + sum(b * 2**j for b, j in zip(row, destinations, strict=True))
        if h < len(cells):
            addresses.append(h)
    return cells[addresses]


def _post_vector(modulation: int, *, scramble: bool, damage: str) -> tuple[int, np.ndarray]:
    # One PLP, one RF, no auxiliaries or extensions. Build the configurable
    # and dynamic lists from the field widths in Figures 27 and 28.
    def bits(fields):
        return [int(c) for value, width in fields for c in f"{value:0{width}b}"]

    config = bits([(1, 15), (1, 8), (0, 4), (0, 8), (0, 3), (0, 32)])
    config += bits(
        [
            (41, 8),
            (1, 3),
            (3, 5),
            (0, 20),
            (1, 3),
            (2, 3),
            (1, 1),
            (0, 2),
            (7, 10),
            (1, 8),
            (0, 26),
            (0, 32),
        ]
    )
    dynamic = bits([(0, 71), (41, 8), (0, 22), (5, 10), (0, 16)])
    info = config + dynamic
    assert len(info) == 318
    message = np.array(info + bits([(crc(np.array(info), 0x04C11DB7, 32, 0xFFFFFFFF), 32)]), "u1")
    if scramble:
        register = [int(c) for c in "000000010101001"]
        for i in range(len(message)):
            register.append(register[i] ^ register[i + 1])
        message ^= np.asarray(register[15:], dtype="u1")
    size = len(message)
    assert size == 350  # Only groups 0 and 19 contain unshortened inputs.
    poly = 0x4062DBEA9869B262CD23A39069528FE7D7D11905A5
    bch = crc(np.pad(message, (0, 7032 - size)), poly, 168)
    parity = np.zeros(9000, "u1")
    for i in np.flatnonzero(message):
        parity[(np.array([20, 712, 2386, 6354, 4061, 1062, 5045, 5158]) + 25 * i) % 9000] ^= 1
    for i in range(168):
        if bch >> (167 - i) & 1:
            parity[(np.array([14, 7411, 3450]) + 25 * (192 + i)) % 9000] ^= 1
    for i in range(1, len(parity)):
        parity[i] ^= parity[i - 1]
    # Puncture to the next allowed multiple of cells for 8 P2 symbols.
    width = (1, 2, 4, 6)[modulation]
    align = 8 * width
    n = 9000 + size + 168 - ((7032 - size) * 6 // 5)
    n = -(-n // align) * align
    keep = np.ones(9000, bool)
    remaining = 9000 + size + 168 - n
    tail = {
        0: [0, 21, 19, 7, 11],
        1: [0, 21, 19, 7, 11],
        2: [21, 10, 19, 11, 3],
        3: [14, 9, 11, 22],
    }[modulation]
    groups, rest = divmod(remaining, 360)
    # For this length, precisely 20 or 21 groups are fully punctured.
    assert groups == 22
    if modulation == 3:
        tail = tail[-3:]
    assert len(tail) >= 3
    kept_groups = tail[-3:]
    keep[:] = False
    for g in kept_groups[1:]:
        keep[g::25] = True
    keep[kept_groups[0] + rest * 25 :: 25] = True
    coded = np.r_[message, bits([(bch, 168)]), parity[keep]].astype("u1")
    assert len(coded) == n
    if damage == "post":
        coded[-3] ^= 1
    if modulation >= 2:
        matrix = coded.reshape(2 * width, -1).T
        demux = (7, 1, 4, 2, 5, 3, 6, 0) if width == 4 else (11, 7, 3, 10, 6, 2, 9, 5, 1, 8, 4, 0)
        words = matrix[:, np.argsort(demux)].reshape(-1, width)
    else:
        words = coded.reshape(-1, width)
    levels = 1 - 2 * words[:, : min(2, width)].astype(float)
    if modulation == 2:
        levels *= 3 - 2 * words[:, 2:4].astype(float)
    elif modulation == 3:
        index = 2 * words[:, 2:4] + words[:, 4:6]
        levels *= np.array([7, 5, 1, 3])[index]
    levels /= np.sqrt((1, 2, 10, 42)[modulation])
    return len(info), levels[:, 0] + (1j * levels[:, 1] if width > 1 else 0j)


def _signal(damage: str = "", *, miso=False, post: int | None = None):
    rng = np.random.default_rng(271)
    header = bytearray.fromhex("00 00 10 00 00 20 00 10 00 00 12 34 23 45 34 56 01 00 70 20 00")
    if miso:
        header[1] |= 0x10
    if damage == "s2":
        header[1] ^= 1  # A valid FEC word that disagrees with this frame's P1.
    if damage == "guard":
        header[2] ^= 0x10
    post_cells = np.empty(0, complex)
    if post is not None:
        scrambled = post % 2 == 1
        length, post_cells = _post_vector(post, scramble=scrambled, damage=damage)
        header[3] = post << 4
        header[4:9] = ((len(post_cells) << 22) | (length << 4)).to_bytes(5, "big")
        header[20] |= 0x20 if scrambled else 0
    bits = _codeword(bytes(header))
    if damage in ("crc", "bch", "ldpc"):
        bits[{"crc": 184, "bch": 361, "ldpc": 1491}[damage]] ^= 1
    reserved = {
        113,
        124,
        262,
        467,
        479,
        727,
        803,
        862,
        910,
        946,
        980,
        1201,
        1322,
        1342,
        1396,
        1397,
        1562,
        1565,
    }
    pilots = set(range(0, 1705, 3))
    if miso:
        pilots |= {1, 2, 1702, 1703} | {k + (1 if k % 3 == 1 else -1) for k in reserved}
    data = sorted(set(range(1705)) - pilots - reserved)
    pilots = sorted(pilots - reserved)
    p1 = _p1_fixture(
        "47127421481D7B2E" if miso else "124721741D482E7B",
        "121D4748212E747B1D1248472E217B7412E247B721D174841DED48B82EDE7B8B",
    )
    out = [np.zeros(277), p1 * 6]
    frame = np.unpackbits(np.array([0x4D], dtype=np.uint8))
    for row in range(8):
        symbols = np.zeros(2048, complex)
        cells = rng.choice([1.0, -1.0], len(data)).astype(complex)
        cells[:230] = 1 - 2 * bits[row::8].astype(float)
        cells[230 : 230 + len(post_cells) // 8] = post_cells[row::8]
        cells = _interleave(cells, bool(row % 2))
        if miso:
            # Two simultaneously received groups with independent flat gains.
            tx2 = np.column_stack((-cells[1::2].conj(), cells[::2].conj())).ravel()
            cells += tx2 * (0.3 + 0.2j)
        symbols[np.asarray(data) - 852] = cells
        signs = 1 - 2 * (ofdm_reference()[pilots] ^ frame[row]).astype(float)
        if miso:
            signs = signs * (1 + np.where(np.asarray(pilots) % 6 == 3, -1, 1) * (0.3 + 0.2j))
        symbols[np.asarray(pilots) - 852] = signs * np.sqrt(31) / 5
        iq = np.fft.ifft(symbols)
        out.extend((iq[-128:], iq))
    wave = np.concatenate(out)
    # A non-integer CFO and arbitrary delay exercise the P1 estimate and P2 refinement.
    return (wave * np.exp(2j * np.pi * np.arange(len(wave)) * 0.0015)).astype("c8")


def ofdm_reference(count=1705):
    state = [1] * 11
    for j in range(count - 11):
        state.append(state[j] ^ state[j + 2])
    return np.array(state, dtype=np.uint8)


@pytest.mark.parametrize("miso", [False, True])
def test_l1_pre_metadata(miso):
    result = dvbt2_l1.search(_signal(miso=miso), _RATE, bandwidth_mhz=8)
    assert result is not None
    assert asdict(result) == {
        "cell_id": 0x1234,
        "network_id": 0x2345,
        "t2_system_id": 0x3456,
        "fft": "2k",
        "guard": "1/16",
        "bandwidth_mhz": 8,
        "extended_carriers": False,
        "p1_s1": "001" if miso else "000",
        "p1_s2": "0000",
        "plps": None,
    }


@pytest.mark.parametrize("modulation", range(4))
def test_l1_post_configurable_and_dynamic_plp(modulation):
    result = dvbt2_l1.search(_signal(post=modulation), _RATE, bandwidth_mhz=8)
    assert result is not None and result.plps is not None
    assert [asdict(plp) for plp in result.plps] == [
        {
            "plp_id": 41,
            "plp_type": 1,
            "payload_type": "ts",
            "code_rate": "3/5",
            "modulation": "64qam",
            "fec_type": "16k",
            "rotation": True,
            "blocks": 5,
        }
    ]


def test_damaged_l1_post_does_not_publish_plps():
    result = dvbt2_l1.search(_signal("post", post=1), _RATE, bandwidth_mhz=8)
    assert result is not None and result.plps is None


def test_l1_pre_extended_32k_from_different_sampling_rate():
    # Annex H table H.1. Active carriers are centred in the FFT; in extended
    # 32K the extra 288 on each side are pilots and shift the reserved tones.
    tones = (
        np.fromstring(
            "104 106 107 109 110 112 113 115 118 121 124 127 130 133 136 139 142 145 148 151 154 157 "
            "160 163 166 169 172 175 178 181 184 187 190 193 196 199 202 205 208 211 404 452 455 467 "
            "509 539 568 650 749 1001 1087 1286 1637 1823 1835 1841 1889 1898 1901 2111 2225 2252 "
            "2279 2309 2315 2428 2452 2497 2519 3109 3154 3160 3170 3193 3214 3298 3331 3346 3388 "
            "3397 3404 3416 3466 3491 3500 3572 4181 4411 4594 4970 5042 5069 5081 5086 5095 5104 "
            "5320 5465 5491 6193 6541 6778 6853 6928 6934 7030 7198 7351 7712 7826 7922 8194 8347 "
            "8350 8435 8518 8671 8861 8887 9199 9980 10031 10240 10519 10537 10573 10589 11078 11278 "
            "11324 11489 11642 12034 12107 12184 12295 12635 12643 12941 12995 13001 13133 13172 "
            "13246 13514 13522 13939 14362 14720 14926 15338 15524 15565 15662 15775 16358 16613 "
            "16688 16760 17003 17267 17596 17705 18157 18272 18715 18994 19249 19348 20221 20855 "
            "21400 21412 21418 21430 21478 21559 21983 21986 22331 22367 22370 22402 22447 22535 "
            "22567 22571 22660 22780 22802 22844 22888 22907 23021 23057 23086 23213 23240 23263 "
            "23333 23369 23453 23594 24143 24176 24319 24325 24565 24587 24641 24965 25067 25094 "
            "25142 25331 25379 25465 25553 25589 25594 25655 25664 25807 25823 25873 25925 25948 "
            "26002 26008 26102 26138 26141 26377 26468 26498 26510 26512 26578 26579 26588 26594 "
            "26597 26608 26627 26642 26767 26776 26800 26876 26882 26900 26917 26927 26951 26957 "
            "26960 26974 26986 27010 27013 27038 27044 27053 27059 27061 27074 27076 27083 27086 "
            "27092 27094 27098 27103 27110 27115 27118 27119 27125 27128 27130 27133 27134 27140 "
            "27143 27145 27146 27148 27149",
            dtype=int,
            sep=" ",
        )
        + 288
    )
    pilots = set(range(0, 27841, 6)) | set(range(288)) | set(range(27553, 27841))
    active = np.asarray(sorted(set(range(27841)) - pilots - set(tones)), dtype=np.intp) - 13920
    pilot_bins = np.asarray(sorted(pilots - set(tones)), dtype=np.intp)
    assert len(active) == 22_432  # Standard Table 47.
    # The first 1,840 addresses for even 32K use the forward H permutation.
    pn = [1] + [0] * 13
    addresses = [0, 16384]
    for i in range(2, 32768):
        state = pn[i - 2 : i + 12]
        pn.append(state[0] ^ state[1] ^ state[2] ^ state[12])
        places = (7, 13, 3, 4, 9, 2, 12, 11, 1, 8, 10, 0, 5, 6)
        value = (i % 2) * 16384 + sum(bit * 2**j for bit, j in zip(state, places, strict=True))
        if value < 22_432:
            addresses.append(value)
        if len(addresses) == 1840:
            break
    header = bytes.fromhex("00 8E 40 00 00 20 00 10 00 00 10 11 20 21 30 31 01 00 60 20 00")
    signs = 1 - 2 * _codeword(header).astype(float)
    rng = np.random.default_rng(347)
    carriers = np.zeros(32768, dtype=complex)
    carriers[active] = rng.choice([1.0, -1.0], len(active))
    carriers[active[addresses]] = signs
    pilots = 1 - 2 * ofdm_reference(27841)[pilot_bins].astype(float)
    carriers[pilot_bins - 13920] = pilots * np.sqrt(37) / 5
    p2 = np.fft.ifft(carriers)
    p1 = _p1_fixture(
        "124721741D482E7B", "2EDE7B8B1DED48B821D1748412E247B72E217B741D124847212E747B121D4748"
    )
    iq = np.concatenate([np.zeros(2047), p1, p2[-256:], p2, np.zeros(300)])
    result = dvbt2_l1.search(resample_poly(iq, 35, 32).astype("c8"), 10_000_000)
    assert result is not None and result.extended_carriers and result.bandwidth_mhz == 8
    assert (result.fft, result.guard, result.cell_id, result.network_id, result.t2_system_id) == (
        "32k",
        "1/128",
        0x1011,
        0x2021,
        0x3031,
    )


@pytest.mark.parametrize("damage", ["crc", "bch", "ldpc", "s2", "guard", "short", "noise"])
def test_l1_pre_needs_complete_agreeing_codeword(damage):
    iq = _signal(damage)
    if damage == "short":
        iq = iq[:-300]
    elif damage == "noise":
        rng = np.random.default_rng(110)
        iq = (rng.normal(size=iq.size) + 1j * rng.normal(size=iq.size)).astype("c8")
    assert dvbt2_l1.search(iq, _RATE, bandwidth_mhz=8) is None
