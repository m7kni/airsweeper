"""Generated callback IQ through native C stand-ins and a passive RTP stand-in."""

import ctypes as c
import subprocess
import sys
from contextlib import closing
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from airsweeper import config, sources
from airsweeper.cli import main
from airsweeper.plan import slices
from airsweeper.sigmf import Reader, read_meta
from airsweeper.sources import SourceError, native, push
from airsweeper.sources.session import SessionConfig
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix


@pytest.mark.parametrize(
    ("driver", "rate", "gain", "new_gain", "fmt"),
    [("airspyhf", 768000, -12, -18, "cf32_le"), ("hydrasdr", 2500000, 9, 15, "ci16_le")],
)
def test_native_record_and_retune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    driver: str,
    rate: int,
    gain: int,
    new_gain: int,
    fmt: str,
) -> None:
    stub = tmp_path / "native.so"
    subprocess.run(
        ["cc", "-shared", "-fPIC", Path(__file__).with_name("native_stub.c"), "-o", stub],
        check=True,
        timeout=15,
    )
    lib = c.CDLL(str(stub))
    monkeypatch.setattr(native.c, "CDLL", lambda name: lib)
    monkeypatch.delenv(sources.FOUND, raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    centre = 100_050_000
    iq = mix([], centre, rate, 0.15, np.random.default_rng(19))
    raw = iq.view(np.float32)
    if driver == "hydrasdr":
        raw = np.rint(raw * 32768).astype(np.int16)
    block = native._Transfer.in_dll(lib, "block")
    block.samples = raw.ctypes.data
    block.count = iq.size
    folder = Folder(tmp_path)
    folder.config.write_text(f'''[storage]
reserve_gb = 0.0
[[radio]]
label = "bench"
driver = "{driver}"
gain = {gain}
[[pass]]
name = "short"
ranges_mhz = [[100.0,100.1]]
seconds = 0.1
''')
    assert main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert (meta.format, meta.rate_hz, meta.centre_hz, meta.gain) == (fmt, rate, centre, gain)
    expected = raw[rate // 10 :].astype(np.float32).view(np.complex64)
    if driver == "hydrasdr":
        expected /= 32768
    with Reader(folder.recordings, meta) as reader:
        np.testing.assert_array_equal(reader.read(0, meta.samples), expected)
    (radio,) = config.load(folder.config).radios
    with closing(sources.open_source(radio)) as source:
        if driver == "airspyhf":
            plan = slices(config.PassPlan("gap", ((30, 61),)), [(radio, source.describe())])
            assert min(s.centre_hz for s in plan) < 31_000_000
            assert max(s.centre_hz for s in plan) > 60_000_000
            assert not any(31_000_000 < s.centre_hz < 60_000_000 for s in plan)
        stream = source.start(SessionConfig(centre, rate, gain))
        first = next(stream)
        np.testing.assert_array_equal(first.iq, expected)
        assert first.first == 0 and not first.iq.flags.writeable
        with pytest.raises(SourceError, match="outside"):
            stream.retune(42_000_000 if driver == "airspyhf" else 1)
        stream.retune(101_000_000)
        stream.set_gain(new_gain)
        assert lib.emit() == 0
        second = next(stream)
        assert second.config == SessionConfig(101_000_000, rate, new_gain)
        assert second.first == iq.size
        assert c.c_uint64.in_dll(lib, "tuned").value == 101_000_000
        assert c.c_int.in_dll(lib, "gain").value == new_gain
        block.dropped = 11
        assert lib.emit() != 0
        with pytest.raises(SourceError, match="lost"):
            next(stream)
        stream.stop()
    assert c.c_int.in_dll(lib, "running").value == 0
    assert c.c_int.in_dll(lib, "opened").value == 0


def test_ka9q_existing_channel_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    group = str(IPv4Address(0xEFFFFFFF))
    rate = 48_000
    centre = 14_000_000
    iq = mix([], centre, rate, 0.15, np.random.default_rng(4))
    quality = SimpleNamespace(batch_gaps=[], total_gaps_filled=0)
    running = []

    class Stream:
        def __init__(self, channel, on_samples):
            assert (channel.preset, channel.frequency, channel.sample_rate, channel.encoding) == (
                "iq",
                centre,
                rate,
                4,
            )
            assert (channel.multicast_address, channel.port, channel.ssrc) == (group, 5010, 101)
            self.send = on_samples

        def start(self):
            running.append(self)
            self.send(iq, quality)

        def stop(self):
            running.remove(self)

    api = SimpleNamespace(
        ChannelInfo=SimpleNamespace,
        Encoding=SimpleNamespace(F32LE=4),
        RadiodStream=Stream,
        Ka9qError=Exception,
    )
    monkeypatch.setitem(sys.modules, "ka9q", api)
    monkeypatch.delenv(sources.FOUND, raising=False)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    folder = Folder(tmp_path)
    folder.config.write_text(f'''[storage]
reserve_gb = 0.0
[[radio]]
label = "bench"
driver = "ka9q"
ka9q_group = "{group}"
ka9q_port = 5010
ka9q_ssrc = 101
ka9q_centre_hz = {centre}
rate_hz = {rate}
[[pass]]
name = "short"
ranges_mhz = [[14.001,14.002]]
seconds = 0.1
''')
    assert main(["record", "--data", str(tmp_path)]) == 0
    (path,) = folder.recordings.glob("*.sigmf-meta")
    meta = read_meta(path)
    assert meta.centre_hz == centre and group not in path.read_text()
    with Reader(folder.recordings, meta) as reader:
        np.testing.assert_array_equal(reader.read(0, meta.samples), iq[2400:])
    (radio,) = config.load(folder.config).radios
    with closing(sources.open_source(radio)) as source:
        tuning = SessionConfig(centre, rate, 0)
        stream = source.start(tuning)
        with pytest.raises(SourceError, match="fixed"):
            stream.retune(centre + 1)
        np.testing.assert_array_equal(next(stream).iq, iq[2400:])
        monkeypatch.setattr(push, "WAIT_S", 0.01)
        with pytest.raises(SourceError, match="timed out"):
            next(stream)
        quality.total_gaps_filled = 1
        with pytest.raises(SourceError, match="lost"):
            next(source.start(tuning))
        quality.total_gaps_filled = 0
        assert next(source.start(tuning)).first == 0
    assert not running
    folder.config.write_text(folder.config.read_text().replace(group, "receiver.invalid"))
    with pytest.raises(config.ConfigError, match="multicast"):
        config.load(folder.config)
