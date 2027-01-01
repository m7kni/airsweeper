"""Offline LTE normal-prefix acquisition. TS 36.211 §§6.3, 6.6, 6.10, 6.11."""

from binascii import crc_hqx
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from scipy import fft, signal

from airsweeper.listen_lte_broadcast import _lte_primary, _scrambling, _secondary

BLOCKS = (6, 15, 25, 50, 75, 100)
WIDTHS = (1400000, 3000000, 5000000, 10000000, 15000000, 20000000)


@dataclass(frozen=True)
class Sync:
    pci: int
    offset: int
    start: int
    error: float
    tdd: bool = False


def acquire(iq, rate, centre):
    """Channelise 40 ms on the 100 kHz raster and fold PSS power every 5 ms."""
    n = 76800
    spec = fft.fft(iq[: rate // 25])
    bins = np.arange(n) - n // 2
    primary = np.array(_lte_primary())
    refs = fft.fft(
        fft.ifft(np.fft.ifftshift(np.pad(primary, ((0, 0), (33, 32))), axes=1)).astype("F"), n
    ).conj()
    edge = rate // 2 - 480000
    for offset in range(-edge + (edge - centre) % 100000, edge + 1, 100000):
        sub = spec[(bins + offset // 25) % len(spec)]
        sub = np.roll(sub, n // 2)
        score = (abs(fft.ifft(refs * sub)) ** 2).reshape(3, 8, -1).mean(1)
        for sector, row in enumerate(score):
            peak = int(row.argmax())
            if row[peak] < 8 * row.mean() or not row[peak]:
                continue
            y = fft.ifft(sub)
            # FDD SSS precedes the PSS in the same slot. TDD SSS is at
            # the end of subframe 0/5, three symbols before the PSS in 1/6.
            indices = (
                peak
                + 9600 * np.arange(8)[:, None, None]
                + np.array([-137, -412, 0])[:, None]
                + np.arange(128)
            )
            grid = fft.fft(y[indices % n])[:, :, np.r_[-31:0, 1:32]]
            reference = grid[:, 2].conj() * np.delete(primary[sector], 31)
            for tdd, pss_start in enumerate((832, 2204)):
                z = (grid[:, tdd] * reference).reshape(4, 2, 62).mean(0)
                matches = z @ _secondary(sector).T + z[::-1] @ _secondary(sector, later=True).T
                half, group = np.unravel_index(abs(matches).argmax(), matches.shape)
                if abs(matches[half, group]) <= 0.45 * np.linalg.norm(z) * np.sqrt(124):
                    continue
                start = (peak - pss_start + int(half) * 9600) % 19200
                cp = (
                    start
                    + np.arange(70)[:, None] * 137
                    + np.arange(70)[:, None] // 7
                    + np.arange(2, 9)
                )
                error = np.angle(np.vdot(y[cp % n], y[(cp + 128) % n])) * 15000 / (2 * np.pi)
                yield Sync(int(group) * 3 + sector, offset, start, float(error), bool(tdd))


def subframes(iq, rate, sync, blocks, subframe):
    """Extract only the OFDM symbols for subframe zero or five."""
    size = 128 if blocks == 6 else 1024 if blocks <= 75 else 2048
    scale = size // 128
    starts = sync.start + subframe * 1920 + np.arange(14) * 137 + np.arange(14) // 7 + 9
    carriers = np.r_[-blocks * 6 : 0, 1 : blocks * 6 + 1]
    for frame in range(40):
        first = round((starts[0] + frame * 19200) * rate / 1920000)
        count = rate // 1000
        if first + count > iq.size:
            break
        chunk = iq[first : first + count] * np.exp(
            -2j * np.pi * (sync.offset + sync.error) * np.arange(count) / rate
        )
        y = signal.resample(chunk, 1920 * scale)
        indices = (starts - starts[0])[:, None] * scale + np.arange(size)
        yield fft.fft(y[indices])[:, carriers]


@lru_cache(maxsize=256)
def signs(seed, count):
    return 1.0 - 2.0 * _scrambling(seed, count)


def channels(grid, pci, ports, subframe):
    """Interpolate cell-specific references over frequency and time, §6.10.1."""
    width = grid.shape[1]
    blocks = width // 12
    gains = []
    for port in range(ports):
        times = np.array([0, 4, 7, 11] if port < 2 else [1, 8])
        estimates = []
        for t in times:
            slot = 2 * subframe + t // 7
            shift = (pci + 3 * (port % 2 + (t % 7 == 4 if port < 2 else slot % 2))) % 6
            k = np.arange(shift, width, 6)
            seed = 1024 * (7 * (slot + 1) + t % 7 + 1) * (2 * pci + 1) + 2 * pci + 1
            bits = signs(int(seed), 440)[220 - 2 * blocks : 220 + 2 * blocks]
            h = grid[t, k] * (bits[::2] - 1j * bits[1::2])
            estimates.append(np.interp(np.arange(width), k, h))
        weight = np.interp(np.arange(14), times, np.arange(len(times)))
        left = weight.astype(int)
        gains.append(
            np.array(estimates)[left]
            + (weight - left)[:, None]
            * (np.array(estimates)[np.ceil(weight).astype(int)] - np.array(estimates)[left])
        )
    return np.array(gains)


def soft(grid, gains, indices):
    """Combine SFBC pairs (ports 0/2 then 1/3 for four ports), §6.3.4."""
    y = grid.ravel()[indices]
    h = gains.reshape(len(gains), -1)[:, indices]
    if len(h) == 1:
        values = y * h[0].conj()
    else:
        pair = np.arange(len(y) // 2)
        p = pair % (len(h) // 2)
        a = h[p, 2 * pair].conj()
        b = h[p + len(h) // 2, 2 * pair]
        values = np.empty_like(y)
        values[::2] = a * y[::2] + b * y[1::2].conj()
        values[1::2] = a * y[1::2] - b * y[::2].conj()
    return np.column_stack((values.real, values.imag)).ravel()


def permutation(length):
    """TS 36.212 §5.1.4.2.1 convolutional sub-block interleaver."""
    rows = (length + 31) // 32
    columns = [int(f"{i:05b}"[::-1], 2) ^ 1 for i in range(32)]
    order = np.arange(-32 * rows + length, length).reshape(rows, 32)[:, columns].T.ravel()
    return order[order >= 0]


def convolution(llr, length):
    """Soft tail-biting Viterbi, TS 36.212 §5.1.3, repeated trellis."""
    streams = np.empty((3, length))
    streams[:, permutation(length)] = np.bincount(
        np.arange(len(llr)) % (3 * length), weights=llr, minlength=3 * length
    ).reshape(3, length)
    reg = np.arange(128)
    signs = np.array(
        [[1 - 2 * ((int(r) & g).bit_count() % 2) for g in (0o133, 0o171, 0o165)] for r in reg]
    )
    branches = (streams.T @ signs.T).reshape(length, 64, 2)
    scores = np.zeros(64)
    history = []
    for branch in np.tile(branches, (3, 1, 1)):
        cost = branch + np.tile(scores.reshape(32, 2), (2, 1))
        history.append(cost.argmax(1))
        scores = cost.max(1)
    state = int(scores.argmax())
    bits = []
    for choice in reversed(history):
        bits.append(str(state >> 5))
        state = (state * 2 + int(choice[state])) % 64
    return "".join(reversed(bits[length : 2 * length]))


def mib(iq, rate, sync):
    """Check PBCH CRC masks and the 40 ms phase (TS 36.212 §5.3.1)."""
    pci = sync.pci
    indices = np.arange(14 * 72).reshape(14, 72)
    cells = np.r_[indices[7:9, np.arange(72) % 3 != pci % 3].ravel(), indices[9:11].ravel()]
    masks = {1: 0, 2: 65535, 4: 0x5555}
    scrambling = signs(pci, 1920).reshape(4, 480)
    for frame, grid in enumerate(subframes(iq, rate, sync, 6, 0)):
        if frame >= 8:
            break
        h = channels(grid, pci, 4, 0)
        for ports in (2, 4, 1):
            data = soft(grid, h[:ports], cells)
            for phase, seq in enumerate(scrambling):
                bits = convolution(data * seq, 40)
                block = (int(bits, 2) ^ masks[ports]).to_bytes(5, "big")
                index = int(bits[:3], 2)
                if index < 6 and crc_hqx(block, 0) == 0 and bits[19:24] == "00000" and any(data):
                    return (
                        index,
                        ports,
                        int(bits[3:6], 2),
                        (int(bits[6:14], 2) * 4 + phase - frame) % 1024,
                    )
    return None
