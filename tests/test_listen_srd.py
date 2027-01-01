"""Exercise checked reads on generated channels."""

import numpy as np
import pytest

from airsweeper import listen_srd
from airsweeper.synth import cc50
from airsweeper.synth.srd import GENERATORS


def exercise(module, mode):
    gen = next(g for g in (*GENERATORS, *cc50.GENERATORS) if g.type == mode)
    rng = np.random.default_rng(7)
    rate = int(gen.rate_hz)
    x = gen.make(rng, 1.0)
    noise = (rng.normal(size=len(x)) + 1j * rng.normal(size=len(x))) * 0.001

    def run(y):
        return list(module.read(y, rate, mode))

    rows = run(x + noise)
    assert rows
    assert not run(noise)
    assert not run(x * np.exp(2j * np.pi * 0.455 * np.arange(len(x))) + noise)
    return rows


@pytest.mark.parametrize("mode", [m for m in listen_srd.MODES if m != "manchester-7812"])
def test_checked(mode):
    for delay, check, row in exercise(listen_srd, mode):
        assert delay >= 0 and check
        assert row["frame_hex"].endswith(row["body_hex"] + row["check_hex"])
        if mode in {"cc-50000", "cc-76800"}:
            assert isinstance(row["sync_word"], int)
            assert 0 <= row["sync_word"] <= 0xFFFF
        else:
            assert "sync_word" not in row


def test_manchester_keeps_checked_frame_and_payload():
    rows = exercise(listen_srd, "manchester-7812")
    assert len(rows) > 1
    for delay, check, row in rows:
        assert delay >= 0 and check == "CRC-8"
        assert set(row) == {
            "layout",
            "variant",
            "symbol_rate",
            "payload_bytes",
            "frame_hex",
            "payload_hex",
        }
        assert row["payload_bytes"] == 17
        frame = bytes.fromhex(row["frame_hex"])
        payload = bytes.fromhex(row["payload_hex"])
        assert len(frame) == 18 and len(payload) == 17
        assert frame[:17] == payload


def test_manchester_repeats_at_different_strengths():
    from airsweeper.synth import scene, srd

    rate = 250000
    rng = np.random.default_rng(7)
    iq = np.zeros(rate, dtype="c8")
    for start, level in ((0.1, 1), (0.4, 0.2), (0.8, 0.6)):
        frame = scene.resample(srd.manchester(rng), 500000, rate)
        at = round(rate * start)
        iq[at : at + len(frame)] = level * frame
    iq += 0.001 * (rng.normal(size=rate) + 1j * rng.normal(size=rate))
    rows = list(listen_srd.read(iq, rate, "manchester-7812"))
    assert [r[0] for r in rows] == pytest.approx([0.1, 0.4, 0.8], abs=0.002)


def test_coherent_repeats():
    from airsweeper.synth import cc50

    sample = np.trim_zeros(cc50.make(np.random.default_rng(7), 0.1))
    x = np.pad(np.tile(sample, 2), 12000)
    first, second = listen_srd.read(x, 400000, "cc-50000")
    assert first[2] == second[2]
    assert second[0] - first[0] == pytest.approx(len(sample) / 400000, abs=0.0001)


@pytest.mark.parametrize("offset", [-500, 0, 500])
def test_paired_2400_at_bank_rate(offset):
    from airsweeper.listen_devices import packets
    from airsweeper.synth import scene, srd

    rate = 250000
    rng = np.random.default_rng(7)
    iq = np.zeros(rate, dtype="c8")
    for start in (0.1, 0.4, 0.8):
        frame = scene.resample(srd.paired_slow(rng), 384000, rate)
        at = round(rate * start)
        iq[at : at + len(frame)] = frame
    iq *= 0.8 * np.exp(2j * np.pi * offset * np.arange(rate) / rate)
    rows = list(packets(iq, rate, "paired-2400"))
    assert [r[0] for r in rows] == pytest.approx([0.1, 0.4, 0.8], abs=0.0005)
    assert all(r[1] == "sum8" for r in rows)
    noise = scene.mix([], 0, rate, 1, rng)
    shifted = iq * np.exp(2j * np.pi * 0.455 * np.arange(rate))
    assert not list(packets(noise, rate, "paired-2400"))
    assert not list(packets(shifted + noise, rate, "paired-2400"))


def test_short_manchester_keeps_checked_frame_and_payload():
    from airsweeper.synth import srd

    def read(**options):
        wave = srd.manchester(np.random.default_rng(64), size=6, **options)
        return list(listen_srd.read(np.pad(wave, 10000), 500000, "manchester-7812"))

    [(_, check, fields)] = read()
    assert check == "CRC-8" and fields["payload_bytes"] == 6
    assert set(fields) == {
        "layout",
        "variant",
        "symbol_rate",
        "payload_bytes",
        "frame_hex",
        "payload_hex",
    }
    assert len(bytes.fromhex(fields["frame_hex"])) == 7
    assert fields["frame_hex"][:12] == fields["payload_hex"]
    assert not read(bad=True)
    assert not read(longer=True)


def test_cc_sync_word_matches_the_repeated_16_bits():
    from airsweeper.synth.base import fm
    from airsweeper.synth.srd import _cc_body

    sync = [0x12, 0x34]
    payload = 21
    bits = np.unpackbits(
        np.array(
            [0xAA] * 4 + sync + sync + _cc_body(np.random.default_rng(8), False, payload),
            dtype="u1",
        )
    )
    wave = fm(np.repeat(np.where(bits, 25000.0, -25000.0), 8), 400000)
    [(_, check, row)] = listen_srd.read(np.pad(wave, 10000), 400000, "cc-50000")
    assert check == "CRC-16/CMS"
    assert row["sync_word"] == 0x1234


@pytest.mark.parametrize(
    "temps", [(1923, 1250, 2150), (2150, 1500, 1500), (2000, 2200, 1400), (5800, 1200, 2300), None]
)
def test_thermostat_measurements_require_plausible_fields(temps):
    from airsweeper.synth import srd

    wave = srd.paired_slow(np.random.default_rng(88), temperatures=temps)
    [(_, check, fields)] = listen_srd.read(np.pad(wave, 15000), 384000, "paired-2400")
    assert check == "sum8"
    if temps is None or temps[0] == 5800 or temps[1] > temps[2]:
        assert "measurements" not in fields and "type" not in fields
        return
    assert fields["type"] == "Room thermostat"
    assert fields["measurements"] == [
        {"name": key, "value": temp / 100, "unit": "°C"}
        for key, temp in zip(("temperature", "setback", "setpoint"), temps, strict=True)
    ]
    assert "parties" not in fields
