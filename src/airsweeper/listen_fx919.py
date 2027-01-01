"""Receive portable traffic light status on a CML FX919B four-level modem.

CML FX919B data sheet D/919B/1, figure 7 and sections 1.5.6 and 1.5.7,
specifies frame sync, 66-symbol interleaved blocks and soft Viterbi
decoding. The pair permutation and eight-state rate 3/4 trellis table
are from independent waveform analysis, checked on real recordings.
The status checks and field meanings are inferred from received replies.

Under independent uniform random decoded bytes, two fixed bytes, a
terminator and nine padding bytes cost 96 bits. The sum adds eight
independent bits. Even trying every sample at 50 kHz for a day with one
retry gives at most 2 * 4.32e9 / 2**104 < 4.3e-22 false passes by a union
bound.
This credits neither sync nor the path distance and does not model
structured interference or undetected errors in genuine traffic.
"""

import numpy as np
from scipy import signal

_RATE = 50000
_STEP = _RATE / 9600
_SYNC = np.r_[
    np.tile([3, 3, -3, -3], 24),
    [-1, 1, -1, 1, -1, 3, -3, 3, -3, -1, 1, -3, 3, 3, -1, 1, -3, -3, 1, 3, -1, -3, 1, 3],
]
# Each column is the next state (the received tribit). Each hex digit
# selects a pair in the Cartesian product of the four ascending levels.
_PAIRS = np.array(
    [
        [int(c, 16) for c in row]
        for row in (
            "931bc64e",
            "1bc64e93",
            "5fd70a82",
            "d70a825f",
            "0a825fd7",
            "825fd70a",
            "c64e931b",
            "4e931bc6",
        )
    ]
)
_ORDER = np.argsort(np.concatenate([np.arange(i, 33, 4) for i in range(4)]))
_COLOURS = {1: "red", 3: "red and amber", 4: "green", 2: "amber"}


def _equaliser():
    # Root raised cosine (roll-off 0.2), compensating the rectangular
    # symbol pulse with a regularised inverse sinc in the passband.
    f = np.fft.rfftfreq(1024, 1 / _STEP)
    pulse = np.sinc(f)
    root = np.cos(np.pi / 2 * np.clip((f - 0.4) / 0.2, 0, 1))
    taps = np.fft.irfft(root * pulse / (pulse**2 + 0.05))[np.arange(-32, 33)] * np.hamming(65)
    return taps / taps.sum()


def _paths(symbols):
    """Trace both terminated blocks together, retaining only close paths."""
    pairs = symbols.clip(-3.5, 3.5).reshape(2, 33, 2)[:, _ORDER]
    cost = np.full((2, 8), np.inf)
    cost[:, 0] = 0
    history = []
    a, b = pairs.transpose(2, 1, 0)[..., None, None]
    distances = (a - (2 * (_PAIRS >> 2) - 3)) ** 2 + (b - (2 * (_PAIRS & 3) - 3)) ** 2
    for branch in distances:
        paths = cost[:, :, None] + branch
        history.append(paths.argmin(axis=1))
        cost = paths.min(axis=1)
    # Less than one level of RMS error per symbol in each block.
    if np.any(cost[:, 0] >= 66):
        return None
    states = np.zeros((33, 2), dtype=int)
    for i in range(32, 0, -1):
        states[i - 1] = history[i][[0, 1], states[i]]
    return states[:-1].T


def _status(symbols):
    states = _paths(symbols)
    if states is None:
        return None
    data = np.packbits((states[..., None] >> [2, 1, 0]) & 1)
    if (
        data[11] != 255
        or data[12] != 255
        or data[14] != 0xF5
        or data[15:].any()
        or int(data[2:11].sum()) % 256 != data[13]
    ):
        return None
    facts = {
        "type": "portable traffic light",
        "frame_hex": data.tobytes().hex(),
        "site_id": data[2:4].tobytes().hex(),
        "flags": int(data[4]),
        "data_9_11": data[9:11].tobytes().hex(),
    }
    if 1 <= data[5] <= 8:
        facts["position_number"] = int(data[5])
    if data[6] == 0:
        facts["mode"] = "standby"
    elif data[6] == 255:
        facts["mode"] = "running"
        if colour := _COLOURS.get(int(data[7])):
            facts.update(colour=colour, elapsed_s=int(data[8]) / 10)
    return facts


def _replies(iq):
    # Correlate at every sample. The score is local so that an overlapping
    # window finds the same symbol centre even with a different noise floor.
    # Include interpolation margins around the 252 symbol centres.
    span = int(np.ceil(251 * _STEP)) + 3
    if len(iq) < span + 3:
        return
    track = _demod(iq)
    taps = np.zeros(round(119 * _STEP) + 1, dtype="f4")
    taps[np.rint(np.arange(120) * _STEP).astype(int)] = _SYNC
    score = signal.oaconvolve(track, taps[::-1], "valid")
    # Reject weak correlations before fitting the fractional symbol phase.
    # About half the nominal training correlation at 1450 Hz per level.
    peaks = signal.find_peaks(score, height=600000, distance=500)[0]
    for peak in peaks:
        if peak < 2 or peak + span >= len(track):
            continue
        local = track[peak - 2 : peak + span]
        facts = _status_at(local)
        if facts is None and peak >= 80 and peak + 1400 <= len(iq):
            # Re-centre a weak burst before channel filtering. Keep the
            # original peak for ownership even when this retry succeeds.
            wave = iq[peak - 80 : peak + 1400]
            middle = wave[100:1300]
            offset = np.angle(np.vdot(middle[:-1], middle[1:]))
            centred = wave * np.exp(-1j * offset * np.arange(len(wave)))
            facts = _status_at(_demod(centred)[78 : 80 + span])
        if facts:
            yield int(peak), facts


_CHANNEL = signal.firwin(65, 7500, fs=_RATE).astype("f4")
_FILTER = _equaliser().astype("f4")


def _demod(iq):
    channel = np.convolve(iq, _CHANNEL, "same")
    fm = np.angle(channel[1:] * channel[:-1].conj()) * (_RATE / (2 * np.pi))
    return np.convolve(fm.clip(-7000, 7000), _FILTER, "same")


def _status_at(local):
    times = np.arange(len(local))
    grid = np.arange(120) * _STEP + np.linspace(1, 3, 41)[:, None]
    samples = np.interp(grid, times, local)
    samples -= samples.mean(axis=1, keepdims=True)
    fit = (samples @ _SYNC) / (np.linalg.norm(samples, axis=1) * np.linalg.norm(_SYNC) + 1e-9)
    best = fit.argmax()
    if fit[best] < 0.7:
        return None
    centre = grid[best, 0]
    levels = np.interp(centre + np.arange(252) * _STEP, times, local)
    frame = levels[96:120] - levels[16:96].mean()
    if frame @ _SYNC[96:] < 0.5 * np.linalg.norm(frame) * np.linalg.norm(_SYNC[96:]):
        return None
    return _status((levels[120:] - levels[16:120].mean()) / 1450)


def read(iq, measurements):
    """Replace a measured burst only when the same light reply checks out."""
    rows = []
    for at, facts in _replies(iq):
        facts["level_db"] = float(10 * np.log10(np.mean(abs(iq[at : at + 1300]) ** 2)))
        rows.append((at / _RATE, "FX919B trellis and sum", facts))
    checked = np.array([t for t, _, _ in rows])
    for row in measurements:
        if not np.any(abs(checked - row[0]) < 0.005):
            rows.append(row)
    yield from sorted(rows, key=lambda row: row[0])
