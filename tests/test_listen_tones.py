"""Private reader contracts with invented packets and a silent external decoder."""

from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import listen_fields, listen_sensors
from airsweeper.synth import pulses, srd


@pytest.fixture(autouse=True)
def quiet_tool(monkeypatch):
    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: SimpleNamespace(stdout=b""))


def channel(wave, copies=1):
    return np.tile(np.pad(wave, (4000, 4000)), copies).astype("c8")


@pytest.mark.parametrize("mode", ["toyota-tpms", "x3d", "ramses2"])
def test_dense_train_keeps_every_checked_frame(mode):
    from airsweeper.listen_tones import ramses

    rng = np.random.default_rng(41)
    if mode == "toyota-tpms":
        wave, rate, check = (
            srd.toyota(rng, shared=True),
            480000,
            "Manchester, inverse pressure and CRC-8",
        )
    elif mode == "x3d":
        wave, rate, check = srd.x3d_burst(rng, (1,)), 800000, "CRC-16"
    else:
        wave, rate, check = srd.ramses(rng), 460800, "sum8 sum-zero"
    samples = np.tile(wave, 8)
    samples += 0.02 * rng.standard_normal(2 * len(samples), dtype="f4").view("c8")
    rows = list(
        ramses(samples, rate) if mode == "ramses2" else listen_fields.packets(samples, rate, mode)
    )
    assert [row[1] for row in rows] == [check] * 8
    assert np.diff([row[0] for row in rows]) == pytest.approx(len(wave) / rate, abs=0.0002)


def test_dense_train_with_regular_gaps():
    rng = np.random.default_rng(3)
    wave = srd.x3d_burst(rng, (1,))
    # At a ten millisecond cadence, evenly spaced probes can all land in gaps.
    samples = np.pad(np.tile(np.pad(wave, 800), 15), (0, 800))
    samples += 0.01 * rng.standard_normal(2 * len(samples), dtype="f4").view("c8")
    rows = list(listen_fields.packets(samples, 800000, "x3d"))
    assert [data["type"] for _, check, data in rows if check == "CRC-16"] == ["standard"] * 15


def test_toyota_fallback():
    rng = np.random.default_rng(4)
    samples = channel(srd.toyota(rng, shared=True), 2)
    rows = list(listen_fields.packets(samples, 480000, "toyota-tpms"))
    assert len(rows) == 2
    assert rows[0][1] and rows[0][2]["model"] == "Toyota"
    assert rows[1][0] - rows[0][0] == pytest.approx(len(samples) / 960000, abs=0.0002)
    for inverse in (False, True):
        bad = srd.toyota(rng, shared=True, bad=True, inverse=inverse)
        assert not list(listen_fields.packets(channel(bad), 480000, "toyota-tpms"))
        partial = list(listen_fields.packets(channel(bad, 2), 480000, "toyota-tpms"))
        if inverse:
            assert len(partial) == 2
            verify_partial(partial[0], "pressure_PSI", False)
        else:
            assert not partial


def verify_partial(row, field, passed):
    _, check, item = row
    assert check is None and item["passed"] is passed
    assert field in item["partial_decode"]["fields"]
    assert item["decoded"]["frame_hex"]
    assert not {"id", "parties", "measurements", "latitude", "longitude"} & item["decoded"].keys()


def test_x3d_fallback():
    rng = np.random.default_rng(13)
    x = channel(srd.x3d_burst(rng, (1,)))
    rows = list(listen_fields.packets(x, 800000, "x3d"))
    assert len(rows) == 1 and rows[0][1] == "CRC-16"
    assert rows[0][2]["type"] == "standard"


def test_ramses_fallback():
    from airsweeper.listen_tones import ramses

    rng = np.random.default_rng(10)
    wave = srd.ramses(rng)
    rows = list(ramses(channel(wave), 460800))
    assert len(rows) == 1 and rows[0][1] == "sum8 sum-zero"
    assert rows[0][2]["body_length"] == 8
    bad = srd.ramses(rng, bad=True)
    assert not list(ramses(channel(bad), 460800))
    partial = list(ramses(channel(bad, 2), 460800))
    assert len(partial) == 2
    verify_partial(partial[0], "type", False)


def test_infactory_repeated_fields():
    # The four-bit check cannot independently validate this layout.
    word = 0x3144625462

    def read(copies, value):
        x, rate = pulses.ppm(None, 40, copies, word=value)
        return list(listen_fields.packets(x, rate, "eurochron"))

    assert not read(2, word)
    assert not read(4, word & ~3)  # invalid channel
    assert not read(4, word | 0xF0)  # invalid BCD
    [row] = read(5, word)
    verify_partial(row, "humidity", None)
    values = row[2]["decoded"]
    assert values["frame_hex"] == f"{word:010x}"
    assert values["channel"] == 2 and values["humidity"] == 46
    assert values["temperature_F"] == 67.3
    assert values["alternatives"]


def test_failed_x3d_needs_distinct_bursts():
    frame = srd.x3d_frame(np.random.default_rng(31), 1)
    frame[-1] ^= 1
    bits = srd._bits([0xAA] * 4 + [0x81, 0x69, 0x96, 0x7E, *srd.ccitt_whitened(frame)])
    x = srd.gfsk(bits, 20, 800000, 80000, 0)
    assert not list(listen_fields.packets(channel(x), 800000, "x3d"))
    separate = np.concatenate([x, np.zeros(800000, dtype="c8"), x])
    assert not list(listen_fields.packets(separate, 800000, "x3d"))
    rows = list(listen_fields.packets(channel(x, 2), 800000, "x3d"))
    assert len(rows) == 2
    for row in rows:
        verify_partial(row, "length", False)
        assert row[2]["decoded"]["length"] == len(frame)


def test_checked_external_has_priority(monkeypatch):
    sample = channel(srd.toyota(np.random.default_rng(7), shared=True))
    report = SimpleNamespace(stdout=b'{"model":"Toyota","mic":"CRC","status":9}')
    monkeypatch.setattr(listen_sensors, "run_program", lambda *a, **kw: report)
    ([_, check, data],) = listen_fields.packets(sample, 480000, "toyota-tpms")
    assert check and data["status"] == 9


def test_sensor_crash_is_an_error(monkeypatch):
    import subprocess

    from airsweeper.listen_readers import ReaderError

    def crash(*args, **kwargs):
        raise subprocess.CalledProcessError(-11, "rtl_433", stderr=b"private")

    monkeypatch.setattr(listen_sensors, "run_program", crash)
    with pytest.raises(ReaderError, match=r"^rtl_433 exited with status -11$"):
        list(
            listen_fields.packets(
                channel(srd.toyota(np.random.default_rng(1))), 461520, "toyota-tpms"
            )
        )


@pytest.mark.parametrize("mode", ["toyota-tpms", "x3d", "ramses2", "eurochron"])
def test_no_read_on_noise_or_unrelated_packet(mode):
    from airsweeper.listen_tones import ramses

    rng = np.random.default_rng(197)

    def read(x):
        return list(
            ramses(x, 250000) if mode == "ramses2" else listen_fields.packets(x, 250000, mode)
        )

    for _ in range(4):
        noise = rng.standard_normal(200000, dtype="f4").view("c8")
        assert not read(noise)
        noise[20000:24000] *= 6
        assert not read(noise)
    assert not read(channel(srd.si443x(rng)))


@pytest.mark.parametrize(
    ("header", "increment", "check"),
    [(0x30, 1, "CRC-16/XMODEM + 1"), (0x30, 0, None), (0xFF, 1, None), (0x30, 2, None)],
)
def test_x3d_variant_uses_only_its_own_check(header, increment, check):
    from binascii import crc_hqx

    frame = srd.x3d_frame(np.random.default_rng(73), 1)
    frame[1] = header
    crc = (crc_hqx(bytes(frame[:-2]), 0) + increment) & 0xFFFF
    frame[-2:] = [crc >> 8, crc & 255]
    wire = [0xAA] * 4 + [0x81, 0x69, 0x96, 0x7E, *srd.ccitt_whitened(frame)]
    wave = srd.gfsk(srd._bits(wire), 20, 800_000, 80_000, 0.0)
    rows = list(listen_fields.packets(channel(wave), 800_000, "x3d"))
    assert [row[1] for row in rows] == ([check] if check else [])
