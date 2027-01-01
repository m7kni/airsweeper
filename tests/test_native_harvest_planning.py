"""Plan and read invented baseband without a radio or catalogue."""

import json
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from scipy.signal import resample_poly

from airsweeper import cli, dvbt2_l1, gen2, listen_dvbt, listen_nav_ident, listen_packet
from airsweeper.harvest import decode, parse, planner, readers
from airsweeper.sigmf import Meta
from airsweeper.synth import analogue, aviation, hdlc, modes, ofdm
from airsweeper.synth.base import bits_of, crc
from airsweeper.synth.gen2 import query
from airsweeper.synth.scene import mix, write_scene
from tests.detectors.test_dvbt2_l1 import _signal as t2_signal


def test_native_covered_plan(tmp_path, capsys):
    centre, rate = 1_090_000_000, 2_400_000
    noise = mix([], centre, rate, 1, np.random.default_rng(11))
    write_scene(tmp_path, "cover", noise, centre, rate)
    write_scene(tmp_path, "edge", noise, centre + 1_000_000, rate)
    args = ["cluster-plan", str(tmp_path), "--reader", "packet-ads-b", "--reader", "packet-mode-s"]
    assert cli.main(args) == 0, "covered Mode S passband did not produce a native plan"
    (entry,) = map(json.loads, capsys.readouterr().out.splitlines())
    assert entry["metadata"].endswith("cover.sigmf-meta")
    assert {c.split(":")[2] for c in entry["channels"]} == {"packet-ads-b", "packet-mode-s"}
    assert all(c.startswith(f"{centre}:") for c in entry["channels"])

    assert cli.main([*args, "--defer-scan"]) == 0
    cover, edge = map(json.loads, capsys.readouterr().out.splitlines())
    assert planner.discover(cover)["channels"] == entry["channels"]
    assert not planner.discover(edge)
    assert cli.main([*args, "--detectors-only"]) == 1
    assert not capsys.readouterr().out


def test_native_modes_plan_runs_on_invented_frames(tmp_path, capsys):
    centre, rate = 1_090_000_000, 2_400_000
    iq = resample_poly(modes.ads_b(np.random.default_rng(21), 1), 3, 10)
    meta = write_scene(tmp_path, "reply", iq, centre, rate)
    assert (
        cli.main(
            ["cluster-plan", str(tmp_path), "--reader", "packet-ads-b", "--reader", "packet-mode-s"]
        )
        == 0
    )
    entry = json.loads(capsys.readouterr().out)
    work = decode.Work(
        Path(entry["metadata"]), meta, parse(entry["channels"]), 0, False, tmp_path, True
    )
    rows, errors, *_ = decode.scan(work, None)
    assert not errors
    frames = {
        (req.decoder, row["decoded"]["df"])
        for (req, _), result in rows.items()
        for kind, row in result.output
        if kind == "messages" and row["check"] == "CRC-24"
    }
    assert {("packet-ads-b", 17), ("packet-mode-s", 11)} <= frames


@pytest.mark.parametrize(
    ("kind", "hz", "width", "rate", "expected"),
    [
        ("ads-b", 1_090_012_000, 170_000, 2_400_000, "1090000000:1400000:packet-ads-b"),
        ("mode-s", 1_090_012_000, 170_000, 2_400_000, "1090000000:1400000:packet-mode-s"),
        ("vdl2", 136_875_000, 14_000, 100_000, "136875000:25000:packet-vdl2"),
        ("acars", 131_525_000, 6_000, 100_000, "131525000:12500:packet-acars"),
        ("dme", 1_003_000_000, 300_000, 2_000_000, "1003000000:400000:packet-dme"),
        ("dsc-vhf", 156_525_000, 3_000, 100_000, "156525000:16000:packet-dsc-vhf"),
        ("aprs", 144_800_000, 8_000, 100_000, "144800000:16000:packet-ax25"),
        ("aprs", 144_800_000, 8_000, 100_000, "144800000:16000:listen-aprs"),
        ("vor", 114_300_000, 9_000, 100_000, "114300000:23000:packet-nav-ident"),
        ("ndb", 278_000, 800, 48_000, "278000:4000:packet-nav-ident"),
        ("dvb-t", 602_450_000, 4_000_000, 12_000_000, "602000000:8000000:dvbt-tps"),
        ("rfid-uhf", 866_900_000, 100_000, 2_000_000, "866900000:500000:gen2-query"),
        ("wmbus", 868_950_000, 150_000, 2_000_000, "868950000:500000:packet-wmbus"),
        ("wmbus", 868_300_000, 150_000, 250_000, "868300000:240000:packet-wmbus"),
    ],
)
def test_native_finding_covers_reader(kind, hz, width, rate, expected):
    meta = Meta("test", "cf32_le", rate, hz, 0, "", "test")
    result = planner._channels(
        meta,
        [(kind, hz, width, False, set(), False)],
        readers.selection(False),
        (),
        (),
        lambda _: None,
    )
    assert expected in result


def test_native_covered_tv_multiplexes():
    # Three adjacent channels are sampled, but the usable passband lacks both outer edges.
    meta = Meta("test", "cf32_le", 24_000_000, 602_000_000, 0, "", "test", usable_hz=22_000_000)
    selected = ["dvbt-tps"]

    def decide(capture):
        return planner._channels(
            capture, [], readers.selection(False), selected, (), lambda _: None
        )

    assert decide(meta) == ["602000000:8000000:dvbt-tps"]
    full = Meta("test", "cf32_le", 24_000_000, 602_000_000, 0, "", "test")
    assert decide(full) == [
        "594000000:8000000:dvbt-tps",
        "602000000:8000000:dvbt-tps",
        "610000000:8000000:dvbt-tps",
    ]


@pytest.mark.parametrize("tone", [400, 1020])
def test_native_ndb_ident_and_noise(tone):
    rate = 48_000
    rng = np.random.default_rng(8)
    count = rate * 20
    keyed = aviation._ident(rng, count, tone_hz=tone, identifier="ET")
    noise = (rng.normal(size=count) + 1j * rng.normal(size=count)).astype(np.complex64)
    iq = ((1 + 0.2 * keyed) * np.exp(2j * np.pi * 31 * np.arange(count) / rate)).astype(
        np.complex64
    )

    def read(samples, hz=278_000):
        return list(listen_nav_ident.read(samples, rate, "nav-ident", centre_hz=hz))

    ((_, check, row),) = read(iq + 0.05 * noise)
    assert check is None and row["certainty"] == "measured"
    assert row["variant"] == "NDB" and row["text"] == "ET"
    assert row["parties"] == [{"scheme": "nav-ident", "value": "ET", "role": "sender"}]
    assert {"name": "tone", "unit": "Hz", "value": pytest.approx(tone, abs=0.1)} in row[
        "measurements"
    ]
    assert not read(noise)
    assert not read(iq, 114_000_000)


def test_native_ax25_g3ruh_parties():
    iq = hdlc.ax25_9600(np.random.default_rng(171), 1)
    rows = list(listen_packet.read(iq, hdlc.RATE))
    first = next(row for _, check, row in rows if check and row["type"] == "I")
    assert first["speed"] == 9600 and first["text"].startswith("Hello from TEST1 ")
    assert first["parties"] == [
        {"scheme": "callsign", "value": "TEST1-1", "role": "sender"},
        {"scheme": "callsign", "value": "TEST2", "role": "receiver"},
    ]


@pytest.mark.parametrize("rate", [10_000_000, 8_192_000])
def test_native_tps_fields_from_checked_bits(rate, monkeypatch):
    tps_block = ofdm._tps_block
    damaged = False

    def block_with_fields(frame, guard, is_8k):
        block = tps_block(frame, guard, is_8k)
        # ETSI EN 300 744: 16-QAM, alpha 2, native interleaver, LP rate 5/6.
        block[25:27] = bits_of(1, 2)
        block[27:30] = bits_of(2, 3)
        block[33:36] = bits_of(3, 3)
        block[54:] = bits_of(crc(block[1:54], 0x377, 14), 14)
        if damaged:
            block[33] ^= 1
        return block

    monkeypatch.setattr(ofdm, "_tps_block", block_with_fields)

    def read():
        iq = ofdm.dvb_t(np.random.default_rng(9), 0.2, 8, False)
        ratio = Fraction(rate / ofdm.ELEMENT_HZ).limit_denominator(4096)
        cut = resample_poly(iq, ratio.numerator, ratio.denominator)
        return list(listen_dvbt.read(cut, rate, "dvbt-tps"))

    ((_, _, fields),) = read()
    assert fields["code_rate"] == "2/3"
    assert (fields["constellation"], fields["hierarchy"], fields["lp_code_rate"]) == (
        "16-QAM",
        2,
        "5/6",
    )
    damaged = True
    assert not read()


def test_native_gen2_checked_query_fields():
    # Query, DR=64/3, M=4, pilot, Sel=all, Session=1, Target=B, Q=11.
    bits = "10001101000111011"
    waveform = query(12.5, "DSB", data=bits)
    (row,) = gen2.query_details(waveform, 2_000_000)
    assert (row.dr, row.m, row.q) == ("64/3", 4, 11)
    assert gen2.queries(waveform, 2_000_000) == [(row.sample, row.tari_us)]
    assert not gen2.query_details(query(12.5, "DSB", data=bits, damaged=True), 2_000_000)


def test_default_plan_adds_native_allocations_without_reader(tmp_path, capsys):
    centre, rate = 144_800_000, 100_000
    noise = mix([], centre, rate, 1, np.random.default_rng(31))
    write_scene(tmp_path, "quiet", noise, centre, rate)
    assert cli.main(["cluster-plan", str(tmp_path)]) == 0
    entry = json.loads(capsys.readouterr().out)
    assert "144800000:16000:packet-ax25" in entry["channels"]
    assert "144800000:16000:listen-aprs" in entry["channels"]


def test_default_plan_keeps_parked_allocations_explicit(tmp_path, capsys):
    centre, rate = 131_525_000, 100_000
    noise = mix([], centre, rate, 1, np.random.default_rng(32))
    write_scene(tmp_path, "acars", noise, centre, rate)
    assert cli.main(["cluster-plan", str(tmp_path)]) == 1
    assert not capsys.readouterr().out
    assert cli.main(["cluster-plan", str(tmp_path), "--reader", "packet-acars"]) == 0
    channels = json.loads(capsys.readouterr().out)["channels"]
    assert "131525000:12500:packet-acars" in channels


def test_default_plan_excludes_parked_readers():
    meta = Meta("test", "cf32_le", 2_400_000, 1_090_000_000, 0, "", "test")
    result = planner._channels(meta, [], readers.selection(False), (), (), lambda _: None)
    names = {channel.rsplit(":", 1)[-1] for channel in result}
    assert not names & {
        "packet-ads-b",
        "packet-mode-s",
        "packet-acars",
        "packet-vdl2",
        "packet-ais",
    }


def test_native_plan_includes_ndb_and_dvb_t2():
    ndb = Meta("test", "cf32_le", 48_000, 278_000, 0, "", "test")
    assert "278000:4000:packet-nav-ident" in planner._channels(
        ndb, [], readers.selection(False), (), (), lambda _: None
    )
    tv = Meta("test", "cf32_le", 10_000_000, 602_000_000, 0, "", "test")
    assert "602000000:8000000:dvbt2-l1" in planner._channels(
        tv, [], readers.selection(False), (), (), lambda _: None
    )


def test_dvb_t2_finding_keeps_multiplex_width():
    meta = Meta("test", "cf32_le", 12_000_000, 602_450_000, 0, "", "test", usable_hz=4_000_000)
    result = planner._channels(
        meta,
        [("dvb-t2", 602_450_000, 4_000_000, False, set(), False)],
        readers.selection(False),
        (),
        (),
        lambda _: None,
    )
    assert result == ["602450000:4000000:dvbt2-l1"]


_T2_LOW_RATE = {1.7: 2_000_000, 5: 5_000_000, 6: 6_000_000, 7: 7_000_000}


@pytest.mark.parametrize(("width_mhz", "rate"), _T2_LOW_RATE.items())
@pytest.mark.parametrize("selected", [(), ("dvbt2-l1",)])
def test_dvb_t2_detected_multiplex_keeps_width_and_low_rate(width_mhz, rate, selected):
    hz = 602_000_000
    width = round(width_mhz * 1_000_000)
    meta = Meta("test", "cf32_le", rate, hz, 0, "", "test")
    result = planner._channels(
        meta,
        [("dvb-t2", hz, width, False, set(), False)],
        readers.selection(False),
        selected,
        (),
        lambda _: None,
    )
    assert f"{hz}:{width}:dvbt2-l1" in result


@pytest.mark.parametrize(("width_mhz", "rate"), _T2_LOW_RATE.items())
def test_dvb_t2_low_rate_multiplex_reads_through_planned_channel(tmp_path, width_mhz, rate):
    hz = 602_000_000
    width = round(width_mhz * 1_000_000)
    ratio = Fraction(rate / dvbt2_l1._RATES[width_mhz]).limit_denominator(4096)
    iq = resample_poly(t2_signal(post=1), ratio.numerator, ratio.denominator).astype(np.complex64)
    meta = write_scene(tmp_path, "t2", iq, hz, rate, usable_hz=rate)
    channels = planner._channels(
        meta,
        [("dvb-t2", hz, width, False, set(), False)],
        readers.selection(False),
        (),
        (),
        lambda _: None,
    )
    spec = [channel for channel in channels if channel.endswith(":dvbt2-l1")]
    assert spec == [f"{hz}:{width}:dvbt2-l1"]
    work = decode.Work(
        tmp_path / "t2.sigmf-meta",
        meta,
        parse(spec),
        0,
        False,
        tmp_path,
        True,
        raise_scan_errors=True,
    )
    results, errors, *_ = decode.scan(work, None)
    assert not errors
    [(kind, item)] = [event for row in results.values() for event in row.output]
    assert kind == "observations" and item["mode"] == "dvb-t2"
    assert item["classification"] == "checked" and item["facts"]["bandwidth_mhz"] == width_mhz


def test_ssb_finding_plans_and_reads_both_sideband_dials(tmp_path):
    target, rate = 144_200_000, 48_000
    rng = np.random.default_rng(2)
    voice = analogue.ssb(rng, 3)
    if np.angle(np.vdot(voice[:-1], voice[1:])) < 0:
        voice = voice.conj()
    turn = np.arange(voice.size)
    noise = (rng.normal(size=voice.size) + 1j * rng.normal(size=voice.size)) * 0.1
    iq = (voice * np.exp(-2j * np.pi * 1540 * turn / rate) + noise).astype(np.complex64)
    meta = write_scene(tmp_path, "ssb", iq, target, rate)
    channels = planner._channels(
        meta,
        [("ssb-voice", target, 2700, False, set(), False)],
        readers.selection(False),
        (),
        (),
        lambda _: None,
    )
    tunes = {
        request.decoder: request.tuning
        for request in parse(channels)
        if request.decoder in {"listen-usb", "listen-lsb"}
    }
    assert set(tunes) == {"listen-usb", "listen-lsb"}
    assert tunes["listen-usb"].centre < target < tunes["listen-lsb"].centre
    for tune in tunes.values():
        assert tune.centre - tune.width / 2 <= target - 1350
        assert tune.centre + tune.width / 2 >= target + 1350
    spec = [f"{tune.centre}:{tune.width}:{name}" for name, tune in tunes.items()]
    work = decode.Work(tmp_path / "ssb.sigmf-meta", meta, parse(spec), 0, False, tmp_path, True)
    results, errors, *_ = decode.scan(work, None)
    assert not errors
    calls = {
        request.decoder: [row for kind, row in result.output if kind == "calls"]
        for (request, _), result in results.items()
    }
    assert calls["listen-usb"] and calls["listen-lsb"]
    assert all(row["seconds"] >= 2.5 for row in calls["listen-usb"] + calls["listen-lsb"])


def test_automatic_reader_routes_for_voice_and_waveforms():
    selection = readers.selection(False)
    assert {"listen-usb", "listen-lsb", "listen-wefax"} <= set(selection["ssb-voice"])
    assert {"listen-am", "listen-airband-am", "listen-military-am"} <= set(selection["am-voice"])
    assert {"packet-slotted-fsk", "packet-repeated-block-fsk"} <= set(selection["fsk-device"])
    assert (
        not {
            "listen-airband-am",
            "listen-military-am",
            "listen-usb",
            "listen-lsb",
            "listen-wefax",
            "packet-slotted-fsk",
            "packet-repeated-block-fsk",
        }
        & readers.MANUAL.keys()
    )
