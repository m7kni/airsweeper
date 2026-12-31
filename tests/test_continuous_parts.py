"""Exercise interrupted continuous dwells with invented samples only."""

import signal

import pytest

from airsweeper import continuous, sigmf
from airsweeper.sources import synthetic_session


@pytest.fixture
def command(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRSWEEPER_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    (tmp_path / "config.toml").write_text("""
[storage]
reserve_gb = 0.0
[[radio]]
label = "first"
driver = "synthetic"
rate_hz = 8000
gain = 0
""")
    out = tmp_path / "out"
    out.mkdir()
    return [
        "--data",
        str(tmp_path),
        "--destination",
        str(out),
        "--watch",
        "100000000",
        "0.5",
        "--watch",
        "110000000",
        "10",
    ]


def test_stop_reclaims_interrupted_part(command, tmp_path, monkeypatch):
    read = synthetic_session._Session.__next__

    def interrupt(stream):
        chunk = read(stream)
        if chunk.config.centre_hz == 110000000:
            # Run the installed stop handler synchronously in the invented source.
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        return chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", interrupt)
    assert continuous.main([*command, "--passes", "1"]) == 0
    (sidecar,) = (tmp_path / "out").glob("*.sigmf-meta")
    meta = sigmf.read_meta(sidecar)
    assert meta.synthetic and meta.samples == 4000
    with sigmf.Reader(sidecar.parent, meta) as reader:
        assert reader.read(0, meta.samples).size == 4000
    spool = tmp_path / "continuous" / "recordings"
    assert not list(spool.iterdir()), "interrupted dwell left samples behind"
