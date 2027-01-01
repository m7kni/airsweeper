"""Invented normal-prefix frames with timing and frequency errors."""

import json

import numpy as np
import pytest

from airsweeper.cli import main
from airsweeper.lte_sib import dematch, fields, pdsch, transport
from airsweeper.synth.base import bits_of, crc
from airsweeper.synth.cellular import _gold, _lte_primary, _lte_secondary, _modulate, _qpsk
from airsweeper.synth.lte_broadcast import _encode, _turbo


def tuning(ports, bad_crc=False):
    pci = 37
    gains = (1, 0.7j, -0.6 + 0.2j, 0.4)
    grid = np.zeros((20, 7, 72), np.complex64)
    for slot in (0, 10):
        grid[slot, 5, 5:67] = _lte_secondary(12, 1, slot == 10)
        grid[slot, 6, 5:67] = _lte_primary(1)
    for slot in (0, 1):
        for port in range(ports):
            for symbol in [0, 4] if port < 2 else [1]:
                seed = 1024 * (7 * (slot + 1) + symbol + 1) * 75 + 75
                shift = 3 * ((port % 2) ^ (int(symbol == 4) if port < 2 else slot))
                grid[slot, symbol, (shift + pci) % 6 :: 6] = gains[port] * _qpsk(
                    _gold(seed, 440)[208:232]
                )
    message = bits_of(2 << 21, 24)
    mask = {1: 0, 2: 65535, 4: 0x5555}[ports]
    parity = crc(message, 0x1021, 16) ^ mask ^ int(bad_crc)
    symbols = _qpsk(_encode(np.r_[message, bits_of(parity, 16)]) ^ _gold(pci, 480))
    if ports > 1:
        for i in range(0, len(symbols), 2):
            port = (i // 2) % (ports // 2)
            a, b = gains[port], gains[port + ports // 2]
            x, y = symbols[i : i + 2]
            symbols[i : i + 2] = [a * x - b * y.conjugate(), a * y + b * x.conjugate()]
    used = np.ones((4, 72), bool)
    used[:2, 1::3] = False
    grid[1, :4][used] = symbols
    iq = np.roll(np.tile(_modulate(grid, np.r_[-36:0, 1:37], 128, 128), 4), 1371)
    return (iq * np.exp(2j * np.pi * 200350 * np.arange(len(iq)) / 1920000)).astype("<c8")


@pytest.mark.parametrize("ports", [1, 2, 4])
def test_raw_search(tmp_path, capsys, ports):
    raw = tmp_path / "test.cf32"
    tuning(ports).tofile(raw)
    assert (
        main(
            [
                "listen",
                "station",
                "lte-search",
                "--rate-hz",
                "1920000",
                "--centre-hz",
                "1840000000",
                "--datatype",
                "cf32_le",
                str(raw),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "pci": 37,
        "ports": ports,
        "frequency_hz": 1840200000,
        "bandwidth_hz": 5000000,
        "sfn": 0,
        "phich": 0,
        "sib1": "recording too narrow for control channel",
    }


def test_bad_crc_sigmf(tmp_path, capsys):
    sidecar = tmp_path / "test.sigmf-meta"
    sidecar.write_text(
        json.dumps(
            {
                "global": {"core:sample_rate": 1920000, "core:datatype": "cf32_le"},
                "captures": [{"core:frequency": 1840000000, "core:sample_start": 0}],
            }
        )
    )
    tuning(2, True).tofile(sidecar.with_suffix(".sigmf-data"))
    assert main(["listen", "station", "lte-search", str(sidecar)]) == 1
    output = capsys.readouterr()
    assert not output.out and not output.err


@pytest.mark.parametrize("bad", [False, True])
def test_turbo_and_fields(bad):
    payload = (
        "0100000001"
        + "000000000001"
        + "0"
        + "00000001"
        + "1"
        + f"{7:016b}{22:028b}"
        + "1000"
        + "001000"
        + "000010"
    )
    bits = np.array(list(payload.ljust(144, "0")), np.uint8)
    coded = _turbo(np.r_[bits, bits_of(crc(bits, 0x864CFB, 24) ^ int(bad), 24)])
    soft = 1.0 - 2.0 * coded
    soft[::19] *= -1
    decoded = transport(dematch(soft, 168, 0))
    if bad:
        assert decoded is None
    else:
        assert fields(decoded) == {
            "plmn": "00101",
            "plmns": ["00101"],
            "tac": 7,
            "cell_id": 22,
            "band": 3,
        }


def test_four_ports_one_control_symbol():
    # Four outer resource blocks away from sync. TS 36.211 section 6.10.1
    # reserves four carriers per block on each of five reference symbols.
    pci = 37
    payload = bits_of(0x123456, 144)
    code = _turbo(np.r_[payload, bits_of(crc(payload, 0x864CFB, 24), 24)])
    count = 2 * 4 * (13 * 12 - 5 * 4)
    symbols = _qpsk(code[:count] ^ _gold((65535 << 14) + (5 << 9) + pci, count))
    grid = np.zeros((14, 300), np.complex64)
    # Unit gains on ports 0 and 1, deep fades on ports 2 and 3. Each SFBC
    # pair then arrives in its original order. Mark pilots with large values.
    gains = np.zeros((4, 14, 300), np.complex64)
    gains[:2] = 1
    data = np.ones((14, 48), bool)
    data[0] = False
    data[[1, 4, 7, 8, 11], 1::3] = False
    grid[:, :48][~data] = 10 + 10j
    grid[:, :48][data] = symbols
    llr = pdsch(grid, gains, pci, 1, 0, 4)
    assert transport(dematch(llr, 168, 0)) == f"{0x123456:0144b}"
