"""Invented over-the-air resource grids with test-owned schedules."""

import numpy as np
from scipy import signal

from airsweeper.synth.base import IQ, bits_of, crc
from airsweeper.synth.cellular import (
    _gold,
    _lte_primary,
    _lte_secondary,
    _modulate,
    _nr_primary,
    _nr_secondary,
    _qpsk,
)
from airsweeper.synth.lte_broadcast import _turbo, lte_broadcast
from airsweeper.synth.nr_broadcast import _ORDER, _ROWS, _SUBBLOCK


def wide_lte(*, tdd: bool = False) -> IQ:
    """5 MHz, one port, format 1A, CFI 3, six localised blocks, TBS 144."""
    pci, blocks = 37, 25
    reference = np.zeros((2, 7, 72), np.complex64)
    for slot in range(2):
        for symbol in (0, 4):
            seed = 1024 * (7 * (1 + slot) + symbol + 1) * 75 + 75
            reference[slot, symbol, (pci + 3 * bool(symbol)) % 6 :: 6] = _qpsk(
                _gold(seed, 440)[208:232]
            )
    crs = _modulate(reference, np.r_[-36:0, 1:37], 128, 128)
    mib = signal.resample(lte_broadcast(pci, 2, sfn=144) + crs, 7680)
    grid = np.zeros((2, 7, 300), np.complex64)
    grid[0, 5, 119:181] = _lte_secondary(12, 1, True)
    grid[0, 6, 119:181] = _lte_primary(1)
    for slot in range(2):
        for symbol in (0, 4):
            seed = 1024 * (7 * (11 + slot) + symbol + 1) * 75 + 75
            grid[slot, symbol, (pci + 3 * bool(symbol)) % 6 :: 6] = _qpsk(_gold(seed, 440)[170:270])
    # Format 1A with SI-RNTI, first six RBs, MCS 5, RV 0, 2 PRBs for TBS lookup.
    payload = ("10" + f"{5 * blocks:09b}" + "00101").ljust(27 if tdd else 25, "0")
    bits = np.array(list(payload), np.uint8)
    word = np.r_[bits, bits_of(crc(bits, 0x1021, 16) ^ 65535, 16)]
    streams = np.array(
        [
            np.bitwise_xor.reduce(
                [np.roll(word, delay) for delay in range(7) if g & (64 >> delay)], axis=0
            )
            for g in (0o133, 0o171, 0o165)
        ]
    )
    perm = [int(f"{i:05b}"[::-1], 2) ^ 1 for i in range(32)]

    def order(n):
        padded = np.arange(n - 32 * ((n + 31) // 32), n)
        return padded.reshape(-1, 32)[:, perm].T.ravel()

    c = order(len(word))
    coded = np.resize(streams[:, c[c >= 0]].ravel(), 288)
    # TS 36.211 §§6.7 to 6.9: PCFICH, PHICH and control REG ordering.
    pcfich = [(pci + i * blocks // 2) % (2 * blocks) for i in range(4)]
    regs0 = [k for k in range(2 * blocks) if k not in pcfich]
    # Normal PHICH duration, resource one (four groups); TDD config 2 has m_i=0.
    if not tdd:
        remove = {
            regs0[(pci + group + i * len(regs0) // 3) % len(regs0)]
            for group in range(4)
            for i in range(3)
        }
        regs0 = [k for k in regs0 if k not in remove]
    zero = np.array([0, 2, 3, 5])
    regs = [(6 * k, 0, 6 * k + zero) for k in regs0]
    regs += [(k, t, k + np.arange(4)) for t in (1, 2) for k in range(0, 300, 4)]
    regs.sort(key=lambda r: (r[0], r[1]))
    cf = _qpsk((np.arange(32) % 3 != 2) ^ _gold(6 * 75 * 512 + pci, 32)).reshape(4, 4)
    for symbols, k in zip(cf, pcfich, strict=True):
        grid[0, 0, k * 6 + zero] = symbols
    pdcch = np.zeros((len(regs), 8), np.uint8)
    pdcch[:36] = coded.reshape(36, 8)
    pdcch ^= _gold(5 * 512 + pci, pdcch.size).astype(np.uint8).reshape(-1, 8)
    c = order(len(regs))
    for (_, t, k), j in zip(regs, np.roll(c[c >= 0], -pci), strict=True):
        grid[0, t, k] = _qpsk(pdcch[j])
    text = "0100000001" + "000000000001" + "0" + "00000001" + "1"
    text += f"{7:016b}{22:028b}1000001000000010"
    message = np.array(list(text.ljust(144, "0")), np.uint8)
    word = np.r_[message, bits_of(crc(message, 0x864CFB, 24), 24)]
    data = np.ones((14, 72), bool)
    data[:3] = False
    for t in (4, 7, 11):
        data[t, (pci + 3 * (t != 7)) % 6 :: 6] = False
    if tdd:
        grid[0, 5:7] = 0
        grid[1, 6, 119:181] = _lte_secondary(12, 1, True)
    n = 2 * data.sum()
    coded = np.resize(_turbo(word)[:516], n)
    grid.reshape(14, 300)[:, :72][data] = _qpsk(coded ^ _gold((65535 << 14) + (5 << 9) + pci, n))
    carriers = np.r_[-150:0, 1:151]
    frame = np.zeros(76800, np.complex64)
    frame[:7680] = mib
    frame[5 * 7680 : 6 * 7680] = _modulate(grid, carriers, 512, 512)
    if tdd:
        sync = np.zeros((4, 7, 300), np.complex64)
        sync[1, 6, 119:181] = _lte_secondary(12, 1, False)
        sync[2, 2, 119:181] = _lte_primary(1)
        tdd_mib = _modulate(sync, carriers, 512, 512)
        # Keep the PBCH from subframe zero; replace its FDD sync with TDD sync.
        frame[5 * 548 : 3840] = 0
        frame[13 * 548 + 8 : 7680] = tdd_mib[13 * 548 + 8 : 7680]
        frame[7680:15360] = tdd_mib[7680:]
        frame[6 * 7680 : 7 * 7680] = tdd_mib[7680:]
    rate = 10_000_000
    iq = signal.resample(np.tile(frame, 4), rate // 25)
    return (iq * np.exp(2j * np.pi * 600000 * np.arange(len(iq)) / rate)).astype(np.complex64)


# Independently encoded TS 38.212 SI-RNTI DCI and RV rate-matched BG2 codewords.
# All grants carry the same invented SIB1 payload in 12 VRBs. The localised
# grants start at VRB 4; the interleaved grant starts at VRB 2 (RIV 266).
# 15 kHz: TDRA row 8, MCS 2, TBS 272, Z=36, RV 2.
# 30 kHz: TDRA row 2, MCS 3, TBS 504, Z=72, RV 0.
_DCI15 = (
    "ce5725b394fd8019197f6402029b7019e97f3ea858318019197f6402029b7019e97f3ea858314cd5"
    "a8cebcd54cd5f264a8cebcd5f264"
)
_DCI15_INTERLEAVED = (
    "7361547a2907977aa4b615f8d9cbcd1cfed04f9e83ad5bb6687ad934150701d0321c83524f61f11c"
    "739eab7a3dd029f8bf5267b6e534"
)
_DCI30 = (
    "0321ed65038b12cf8ba9568bcfedb8cf21a95621cf4712cf8ba9568bcfedb8cf21a95621cf47de03"
    "9a477403de039aed9a4774039aed"
)
_DATA15 = (
    "b085b69d76c4fae014c641211151c0040b28f62240e5870d0430799cc90bcb0061103ac69400c0a0"
    "65051d39b30002aa0820800081554020000000008028000820800080002aa0008008000020000000"
    "002a8a0822aa20a220880002002000008051442594548110110ba80d351044c45450010201880504"
    "40fad00100a30d96de2a503c8d0a819536c3602829c49811e3701137573a08c0b142c54613ba9726"
    "b633951dd605accb6366e65f6a8b980104854441"
)
_DATA30 = (
    "41514104114505115114155105555515154444044155400000000004110000000004510055041500"
    "04105545110044411401454105154011141000051514541040151054401510405154040554045505"
    "41001451414015104500e2d1ae56e7cf6a519c91f240eb9700cea12442fc1824e2b0c315f997a311"
    "fd97569aa42416ed3cf8c3f69640bfd2e440fdd60280a9a6e3c828a8e7de2a5498c23c43539f418b"
    "f123bd2d49600c9615da3a38a012802a20a8892ee080a22828e2aad28678b8424d9f54a3b9894cbb"
    "1b260e388d64953a25fbcc96d5ab223f4965ef1fe68abb8cd9048e3409974ac5c2161269e51c8882"
    "a000a88a0200a2082288bdfc"
)
_DATA30_BAD_CRC = (
    "41514104114505005114155105515515154444004155400000000004110000000004510055051500"
    "04105545110044411401454405155011141401051514541040151054401510005154040554045504"
    "41001451414015104500e2d0ee54e78f6a459c91f240eb8500cea13442f41824e2b4c314f997a311"
    "fd91569aa42516e53cf8c3f69740bfd2e441f9d40280a9b2e3e028a8e7de2a5499823c435395418f"
    "f123bd2549600c9617da2a38a012802a20a8892ee000a22828e2aad28660b8424d9fd4a3b9894cb9"
    "1b220e388d64953a25fbdc96d52b22bf0965ed1fe48abb8cd904862009974aedc2861269e53c8882"
    "a000a8880200a20822a0bdfc"
)


def _ssb(pci, wide, *, half, dmrs_index, scramble_skip):
    """MIB with common SCS equal to the SSB SCS and SearchSpaceZero 2."""
    word = np.zeros(32, dtype=np.uint8)
    if wide:
        # Interleaved SFN=0, 30 kHz, k_SSB=4, controlResourceSetZero=2.
        word[[4, 11, 20]] = 1
    word[0] = half
    word[26] = 1  # searchSpaceZero=2
    idx = np.delete(np.arange(32), [6, 24, 0])
    word[idx] ^= _gold(pci, 29).astype(np.uint8)
    block = np.r_[word, bits_of(crc(word, 0xB2B117, 24), 24)]
    columns = np.arange(512)
    encoded = np.bitwise_xor.reduce(
        [(columns & i) == columns for i in _ROWS[block[_ORDER] == 1]], axis=0
    )
    ordered = encoded.reshape(32, 16)[_SUBBLOCK].ravel()
    coded = np.resize(ordered, 864) ^ _gold(pci, scramble_skip + 864)[scramble_skip:]
    sync = np.zeros((4, 240), np.complex64)
    sync[0, 56:183] = _nr_primary(pci % 3)
    sync[2, 56:183] = _nr_secondary(pci // 3, pci % 3)
    used = np.ones((3, 240), bool)
    used[1, 48:192] = False
    pilot = used & (np.arange(240) % 4 == pci % 4)
    seed = (dmrs_index + 1) * (2048 * (pci // 4 + 1) + 64) + pci % 4
    sync[1:][pilot] = _qpsk(_gold(seed, 288))
    sync[1:][used & ~pilot] = _qpsk(coded)
    return sync


def _symbols(hexword, seed):
    bits = np.unpackbits(np.frombuffer(bytes.fromhex(hexword), np.uint8))
    return _qpsk(bits ^ _gold(seed, len(bits)))


def nr_recording(
    wide: bool, *, bad_crc: bool = False, interleaved: bool = False
) -> tuple[IQ, int, int]:
    """Invent a complete 40 ms Case A or Case C tuning with a Type0 grant."""
    pci = 613
    scs, centre = (30000, 3456480000) if wide else (15000, 1800150000)
    fft_size = 512
    rate = fft_size * scs
    frame_slots = 20 if wide else 10
    # TS 38.211 PBCH scrambling and DM-RS: Case C candidate 5 uses the
    # sixth 864-bit segment at offset 4320. Case A candidate 0 in half-frame
    # one still uses the first segment, with a different DM-RS index (4).
    first_sync, half, dmrs_index, skip = (
        (36, 0, 5, 4320) if wide else (72, 1, 4, 0) if interleaved else (2, 0, 0, 0)
    )
    search_slot = 9 if wide else 2
    # TS 38.213 table 13-4 index 2, or table 13-1 index 0. CORESET is 24 RBs
    # x two symbols in both cases. k_SSB is signalled in units of 15 kHz.
    low = -120 - (2 * 12 + 2 if wide else 0)
    grid = np.zeros((2 * 14 * frame_slots, fft_size), np.complex64)
    grid[first_sync : first_sync + 4, np.arange(-120, 120)] = _ssb(
        pci, wide, half=half, dmrs_index=dmrs_index, scramble_skip=skip
    )
    # CCEs 4 to 7 map to REG bundles 7, 3, 0 and 4. Each covers 3 RBs
    # in both symbols. Data fill frequency first, then time.
    bundles = [7, 3, 0, 4]
    rb = sorted(bundle * 3 + i for bundle in bundles for i in range(3))
    pilot = np.array(rb)[:, None] * 12 + np.array([1, 5, 9])
    data = np.array(rb)[:, None] * 12 + np.array([0, 2, 3, 4, 6, 7, 8, 10, 11])
    grant = _DCI30 if wide else _DCI15_INTERLEAVED if interleaved else _DCI15
    dci = _symbols(grant, pci).reshape(2, -1)
    for t in (0, 1):
        seed = ((1 << 17) * (search_slot * 14 + t + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31)
        grid[search_slot * 14 + t, low + pilot.ravel()] = _qpsk(_gold(seed, 144))[
            (np.array(rb)[:, None] * 3 + np.arange(3)).ravel()
        ]
        grid[search_slot * 14 + t, low + data.ravel()] = dci[t]
    start, end, dmrs = (2, 12, (2, 6, 9)) if wide else (5, 12, (5, 9))
    code = _DATA30_BAD_CRC if bad_crc else _DATA30 if wide else _DATA15
    values = iter(_symbols(code, (65535 << 15) + pci).reshape(-1, 144))
    # TS 38.211's 24-RB interleaver, listed from VRB 2 through 13. The first
    # pair maps to PRBs 12 and 13, not the lowest occupied frequency. Map the
    # transport symbols in virtual order and generate DM-RS in physical order.
    prbs = (12, 13, 2, 3, 14, 15, 4, 5, 16, 17, 6, 7) if interleaved else tuple(range(4, 16))
    indices = np.array(prbs)[:, None] * 12 + np.arange(12)
    k = indices.ravel()
    gain = np.repeat((-1j) ** (np.array(prbs) // 2), 12) if interleaved else np.ones(k.size)
    for t in range(start, end):
        row = grid[search_slot * 14 + t]
        if t in dmrs:
            seed = ((1 << 17) * (search_slot * 14 + t + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31)
            row[low + k[::2]] = _qpsk(_gold(seed, 288))[k[::2] // 2] * gain[::2]
        else:
            row[low + k] = next(values) * gain
    waveform = []
    elapsed = 0
    for l, carriers in enumerate(grid):
        cp = 36 + (8 if wide else 4) * (l % (14 if wide else 7) == 0)
        # RF symbol phase at the useful-symbol start. The common reference
        # frequency in this grid is the SSB centre, not the CORESET centre.
        phase = np.exp(-2j * np.pi * (centre % rate) * (elapsed + cp) / rate)
        body = np.fft.ifft(carriers, norm="ortho") * phase
        waveform.extend((body[-cp:], body))
        elapsed += fft_size + cp
    frame = np.concatenate(waveform)
    iq = np.tile(frame, 2).astype(np.complex64)
    return iq, rate, centre


def nr_mixed_table_13_2() -> tuple[IQ, int, int]:
    """SSB 15 kHz, PDCCH/SIB1 30 kHz, TS 38.213 table 13-2 row 0 (24 RBs, 2 symbols, offset 5)."""
    pci = 613
    common, fft_size = 30000, 512
    rate = fft_size * common
    low_sc = -120
    grid = np.zeros((14, fft_size), np.complex64)
    bundles = [7, 3, 0, 4]
    rb = sorted(bundle * 3 + i for bundle in bundles for i in range(3))
    pilot = np.array(rb)[:, None] * 12 + np.array([1, 5, 9])
    data = np.array(rb)[:, None] * 12 + np.array([0, 2, 3, 4, 6, 7, 8, 10, 11])
    dci = _symbols(_DCI15, pci).reshape(2, -1)
    for t in (0, 1):
        seed = ((1 << 17) * (t + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31)
        grid[t, low_sc + pilot.ravel()] = _qpsk(_gold(seed, 144))[
            (np.array(rb)[:, None] * 3 + np.arange(3)).ravel()
        ]
        grid[t, low_sc + data.ravel()] = dci[t]
    values = iter(_symbols(_DATA15, (65535 << 15) + pci).reshape(-1, 144))
    indices = np.array(tuple(range(4, 16)))[:, None] * 12 + np.arange(12)
    k = indices.ravel()
    for t in range(5, 12):
        if t in (5, 9):
            seed = ((1 << 17) * (t + 1) * (2 * pci + 1) + 2 * pci) % (1 << 31)
            grid[t, low_sc + k[::2]] = _qpsk(_gold(seed, 288))[k[::2] // 2]
        else:
            grid[t, low_sc + k] = next(values)
    waveform = []
    for symbol, carriers in enumerate(grid):
        cp = 36 + (8 if symbol % 14 == 0 else 0)
        body = np.fft.ifft(carriers, norm="ortho")
        waveform.extend((body[-cp:], body))
    return np.concatenate(waveform).astype(np.complex64), rate, 0


def nr_mixed_table_13_3() -> tuple[IQ, int, int]:
    """SSB 30 kHz, PDCCH/SIB1 15 kHz, TS 38.213 table 13-3 row 0, 48-RB SIB1 in 10 MHz."""
    from airsweeper.listen_nr_broadcast import SUBBLOCK
    from airsweeper.lte_sib import crc as nr_crc
    from airsweeper.nr_coding_tables import BG2, INPUT_INTERLEAVER, POLAR_RELIABILITY

    pci = 613
    spacing, common, fft_size = 30000, 15000, 1024
    low_sc = -(120 * spacing + 2 * 12 * common) // common  # -3.96 MHz at 15 kHz
    blocks = 48
    width = 12 * blocks

    def polar_transform(u):
        x = u.copy()
        step = 1
        while step < x.size:
            for i in range(0, x.size, 2 * step):
                x[i : i + step] ^= x[i + step : i + 2 * step]
            step *= 2
        return x

    def dci_bits():
        riv_bits = (blocks * (blocks + 1) // 2 - 1).bit_length()
        k = riv_bits + 52
        riv = blocks * (blocks - blocks + 1) + (blocks - 1)
        timed = f"{8:04b}{0:1b}{1:05b}{2:02b}"
        payload = np.array(list(map(int, f"{riv:0{riv_bits}b}" + timed + "0")), int)
        payload = np.r_[payload, np.zeros(k - 24 - payload.size, int)]
        r0 = nr_crc(np.r_[np.ones(24, int), payload, np.zeros(24, int)], 0x1B2B117)
        parity = np.array([((r0 ^ 0xFFFF) >> (23 - i)) & 1 for i in range(24)], int)
        b = np.r_[payload, parity]
        e = 432
        order = np.arange(512).reshape(32, 16)[SUBBLOCK].ravel()
        allowed = POLAR_RELIABILITY
        punctured = set(order[: 512 - e]) | set(range(384 - e // 2))
        allowed = [i for i in allowed if i not in punctured]
        info = sorted(allowed[-k:])
        unpermute = [i - (164 - k) for i in INPUT_INTERLEAVER if i >= 164 - k]
        u = np.zeros(512, int)
        u[info] = b[unpermute]
        return polar_transform(u)[order[512 - e :]]

    def pdsch_bits():
        payload = np.array(
            list(
                np.unpackbits(
                    np.frombuffer(
                        bytes.fromhex(
                            "40000820020200000900000001f80000000000000000000000000000000000000000"
                        ),
                        np.uint8,
                    )
                )
            ),
            int,
        )
        r0 = nr_crc(np.r_[payload, np.zeros(16, int)], 0x11021)
        parity = np.array([(r0 >> (15 - i)) & 1 for i in range(16)], int)
        info = np.r_[payload, parity]
        z, group = 36, 4
        k, n, used = 10 * z, 52 * z, 288
        rows = []
        for row in BG2:
            edges = [(edge[0], edge[1 + group]) for edge in row]
            for i in range(z):
                mask = 0
                for col, shift in edges:
                    mask ^= 1 << (col * z + (i + shift) % z)
                rows.append(mask)
        info_full = np.r_[info, np.zeros(k - used, int)]
        coeff, rhs = [], []
        for mask in rows:
            v = mask & ((1 << k) - 1)
            parity = 0
            while v:
                bit = v & -v
                parity ^= int(info_full[bit.bit_length() - 1])
                v ^= bit
            coeff.append(mask >> k)
            rhs.append(parity)
        m = n - k
        aug = [coeff[i] | (rhs[i] << m) for i in range(len(coeff))]
        for col in range(m):
            pivot = next(r for r in range(col, len(aug)) if (aug[r] >> col) & 1)
            aug[col], aug[pivot] = aug[pivot], aug[col]
            pr = aug[col]
            for r in range(len(aug)):
                if r != col and ((aug[r] >> col) & 1):
                    aug[r] ^= pr
        parity_bits = np.array([(aug[i] >> m) & 1 for i in range(m)], int)
        codeword = np.r_[info_full, parity_bits]
        first = 25 * z
        idx = np.roll(np.arange(2 * z, n), -first)
        idx = idx[(idx < used) | (idx >= k)]
        return codeword[idx]

    grid = np.zeros((14, fft_size), np.complex64)
    k = np.arange(12)
    pilot_k, data_k = k[1::4], k[k % 4 != 1]
    cces = blocks // 6
    bundles = 6
    mapped = (np.arange(4) // 2 + (cces // 2) * (np.arange(4) % 2) + pci) % cces
    rb = (np.sort(mapped)[:, None] * bundles + np.arange(bundles)).ravel()
    seed = ((1 << 17) * 1 * (2 * pci + 1) + 2 * pci) % (1 << 31)
    pilots = (np.arange(blocks)[:, None] * 12 + pilot_k).ravel()
    grid[0, (low_sc + pilots) % fft_size] = _qpsk(_gold(seed, 2 * pilots.size))
    dci = dci_bits()
    data = (rb[:, None] * 12 + data_k).ravel()
    grid[0, (low_sc + data) % fft_size] = _qpsk(dci ^ _gold(pci, len(dci)))
    s = 1 - 2 * pdsch_bits().astype(float)
    n_data = 864
    scr = 1 - 2 * _gold((65535 << 15) + pci, 2 * n_data)
    symbols = (s[:n_data] * scr[0::2] + 1j * s[n_data:] * scr[1::2]) / np.sqrt(2)
    grid[5, (low_sc + np.arange(1, width, 2)) % fft_size] = symbols[: width // 2]
    grid[6, (low_sc + np.arange(width)) % fft_size] = symbols[width // 2 :]
    seed5 = ((1 << 17) * 6 * (2 * pci + 1) + 2 * pci) % (1 << 31)
    grid[5, (low_sc + np.arange(0, width, 2)) % fft_size] = _qpsk(_gold(seed5, width))
    cp, extra = fft_size * 9 // 128, fft_size // 128
    starts = [symbol * (fft_size + cp) + cp + extra * (1 + symbol // 7) for symbol in range(14)]
    wave = np.zeros(starts[-1] + fft_size, np.complex64)
    for symbol in range(14):
        body = np.fft.ifft(grid[symbol], norm="ortho").astype(np.complex64)
        start = starts[symbol]
        previous = starts[symbol - 1] + fft_size if symbol else 0
        cp_len = start - previous
        wave[start - cp_len : start] = body[-cp_len:]
        wave[start : start + fft_size] = body
    iq = signal.resample_poly(wave, 125, 192).astype(np.complex64)
    return iq, 10_000_000, 0
