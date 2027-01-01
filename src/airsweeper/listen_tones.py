"""Energy decisions for short FSK packets. See detectors.srd for the wire formats.

The tone spacings and clock trials are receiver settings. They select candidates
only. The existing packet checkers decide whether a frame passes.
"""

import numpy as np
from scipy import ndimage, signal

from airsweeper.detectors import srd

_RATE = 300_000
_TOYOTA = srd._bits("101010011110")


def partial(bits, values, reason, **extra):
    """Return the private partial-message envelope without promoting any field."""
    return {
        "passed": False if reason == "check_failed" else None,
        "partial_decode": {"reason": reason, "corrected": 0, "fields": list(values)},
        "decoded": {
            "frame_hex": np.packbits(bits).tobytes().hex(),
            "frame_bits": len(bits),
            **extra,
            **values,
        },
    }


def _windows(iq, rate, tone):
    # Ignore quiet banks before trying symbol clocks. The margin includes
    # a weak preamble or the end of a packet below the power threshold.
    block = rate // 1000
    n = len(iq) // block
    if n < 30:
        yield 0, len(iq)
        return
    blocks = iq[: n * block].reshape(n, block)
    power = np.mean(abs(blocks) ** 2, axis=1)
    floor = np.median(power)
    active = power > 1.35 * floor
    if not active.any():
        # A dense FSK train sets its own floor. Probe the strongest 16 ms
        # to avoid sampling regular gaps. Squared mean amplitude / power
        # approaches one for a steady envelope and pi/4 for complex noise.
        indices = np.argpartition(power, -16)[-16:]
        probe = blocks[indices]
        steady = abs(probe).mean(axis=1) ** 2 > 0.85 * power[indices]
        # A bare carrier also has a steady envelope. Over a quarter tone
        # cycle its phase steps agree, while the two FSK steps cancel.
        lag = max(1, round(rate / (4 * tone)))
        steps = probe[:, lag:] * probe[:, :-lag].conj()
        changing = abs(steps.mean(axis=1)) < 0.8 * power[indices]
        if np.count_nonzero(steady & changing) >= 4:
            yield 0, len(iq)
        return
    for a, b in np.flatnonzero(
        np.diff(np.r_[False, ndimage.maximum_filter1d(active, 21), False])
    ).reshape(-1, 2):
        yield int(a * block), min(len(iq), int((b + 1) * block))


def _slices(z, tone, baud, sync):
    wave = np.exp(2j * np.pi * tone / _RATE * np.arange(len(z))).astype("c8")
    plus, minus = z * wave.conj(), z * wave
    widths = (13, 10, 15) if sync is _TOYOTA else (7, 8)
    for width in widths:
        energy = abs(ndimage.uniform_filter1d(plus, width)) ** 2
        energy -= abs(ndimage.uniform_filter1d(minus, width)) ** 2
        step = _RATE / baud
        grid = np.arange(np.ceil(len(z) / step)) * step
        for phase in np.arange(0, step, 0.5 if sync is srd.SYNC_X3D else 1):
            offsets = np.rint(grid + phase).astype(int)
            offsets = offsets[offsets < len(z)]
            bits = (energy[offsets] > 0).astype("u1")
            for stream in (bits, 1 - bits):
                for stop in srd._find(stream, sync, int(sync is srd.SYNC_X3D)):
                    start = stop - len(sync)
                    yield offsets[start] / _RATE, stream[start:]


def _toyota(bits):
    if len(bits) < 155:
        return
    chips = bits[11:155]
    first = chips[::2]
    data = np.packbits(first == chips[1::2]).tobytes()
    pressure = (data[4] & 127) * 2 + (data[5] >> 7)
    if pressure ^ data[7] != 255:
        return
    fields = {"pressure_PSI": pressure / 4 - 7}
    key = data[:4], pressure
    if next(srd._toyota(bits[:155], 20000), None):
        from airsweeper.listen_sensors import typed

        fields.update(
            model="Toyota",
            id=data[:4].hex(),
            temperature_C=(data[5] & 127) * 2 + (data[6] >> 7) - 40,
            status=(data[4] & 128) | (data[6] & 127),
        )
        return key, "Manchester, inverse pressure and CRC-8", typed(fields)
    errors = first == bits[10:154:2]
    if pressure >= 28 and not errors[33:41].any() and not errors[56:64].any() and errors.sum() <= 2:
        return key, None, partial(bits[:155], fields, "check_failed")


def _x3d(bits):
    size = len(srd.SYNC_X3D)
    air = bits[size : size + 8 * srd.X3D_LONGEST]
    data = srd._pack(air ^ srd._whitening(len(air)))
    if len(data) < 8 or not 10 <= data[0] <= srd.X3D_LONGEST or data[3] > 3:
        return
    key = data[5:8], data[0], data[3]
    fields = {"length": data[0], "type": srd.X3D_MESSAGES[data[3]]}
    frame = next(srd._x3d(bits[: size + data[0] * 8]), None)
    if frame and frame.checked:
        fields = {"model": "DeltaDore-X3D", **fields, "frame_hex": data[: data[0]].hex()}
        # The address is the 24-bit little-endian device ID, not the
        # following header octet. Do not promote an absent device header.
        if 4 <= (data[4] & 31) <= data[0] - 7 and any(data[5:8]):
            fields["parties"] = [
                {
                    "scheme": "rtl433/DeltaDore-X3D",
                    "value": data[5:8][::-1].hex(),
                    "role": "device",
                }
            ]
        return key, "CRC-16/XMODEM + 1" if frame.mode == "XMODEM+1" else "CRC-16", fields
    reason = "truncated" if len(data) < data[0] else "check_failed"
    return key, None, partial(bits[: size + data[0] * 8], fields, reason)


def _ramses(bits):
    from airsweeper.listen_fields import fields

    size = len(srd.RAMSES_SYNC)
    air = bits[size : size + 80]
    if len(air) < 80:
        return
    rows = air.reshape(-1, 10)
    pairs = rows[:, 1:9][:, ::-1].reshape(-1, 2)
    if rows[:, 0].any() or not rows[:, 9].all() or np.any(pairs[:, 0] == pairs[:, 1]):
        return
    head = np.packbits(pairs[:, 1]).tobytes()
    rejected = set()
    frame = next(srd._ramses(bits, rejected), None)
    if frame and frame.onset == 0:
        data = fields(
            "ramses2", {"frame_hex": frame.wire.hex(), "variant": frame.mode, "symbol_rate": 38400}
        )
        data.update(
            type=frame.message,
            header=head[0],
            address_mode=head[0] >> 2 & 3,
            parameter_flags=head[0] & 3,
        )
        return head, "sum8 " + frame.mode, data
    # Retain the UART bits through the terminator, or just the recoverable header.
    serial = bits[size : size + ((len(bits) - size) // 10) * 10].reshape(-1, 10)
    ends = np.flatnonzero(np.packbits(serial[:, 1:9][:, ::-1], axis=1).ravel() == 0x35)
    reason = "truncated"
    stop = size + 80
    if ends.size and ends[0] >= 16 and ends[0] % 2 == 0:
        if 0 not in rejected:
            return  # Bad framing or length, not a failed sum.
        reason = "check_failed"
        stop = size + 10 * (int(ends[0]) + 1)
    return (
        head,
        None,
        partial(bits[:stop], {"type": srd.RAMSES_MESSAGES[head[0] >> 4 & 3]}, reason),
    )


def _read(iq, rate, sync, tone, clocks, parse, *, windows=None, counts=None, owned=None):
    if rate <= 2 * tone or len(iq) < rate * 0.002:
        return
    votes = []
    spans = _windows(iq, rate, tone) if windows is None else windows
    for a, b in spans:
        z = signal.resample_poly(iq[a:b], _RATE, rate)
        candidates = []
        for baud in clocks:
            for delay, bits in _slices(z, tone, baud, sync):
                if result := parse(bits):
                    candidates.append((float(a / rate + delay), *result))
        # All phases, polarities and clocks for one physical burst have one vote.
        for item in sorted(candidates, key=lambda v: v[0]):
            if not votes or item[0] - votes[-1][0] > 0.002:
                votes.append(item)
            elif not votes[-1][2] and (
                item[2] or (counts is not None and item[3].get("passed") is False)
            ):
                votes[-1] = item
    # A later train on the same channel cannot confirm a damaged field.
    # Allow up to a quarter second between matching bursts in one train.
    previous = {}
    repeated = set()
    for i, (t, key, _, _) in enumerate(votes):
        if key in previous and t - votes[previous[key]][0] <= 0.25:
            repeated.update((previous[key], i))
        previous[key] = i
    for i, (t, _, check, data) in enumerate(votes):
        if owned is not None and not owned[0] <= round(t * rate) < owned[1]:
            continue
        if counts is not None:
            if check:
                counts["passed"] += 1
            elif data["passed"] is False:
                counts["failed"] += 1
        if check or i in repeated:
            yield t, check, data


def toyota(iq, rate, windows=None):
    """Recover differential Manchester tyre frames at 20 kchip/s."""
    yield from _read(iq, rate, _TOYOTA, 25000, (20000, 20065, 19985), _toyota, windows=windows)


def x3d(iq, rate, windows=None):
    """Recover X3D packets with the native whitening and CRC check."""
    yield from _read(iq, rate, srd.SYNC_X3D, 80000, (40000, 39920, 40080), _x3d, windows=windows)


def ramses(iq, rate, *, counts=None, owned=None):
    """Second pass after an empty RAMSES II read. Return private packet rows."""
    yield from _read(
        iq, rate, srd.RAMSES_SYNC, 54000, (38400,), _ramses, counts=counts, owned=owned
    )
