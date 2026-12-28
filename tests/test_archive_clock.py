"""Exercise private receiver readbacks and public relative clocks on generated IQ."""

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.iq_bitshuffle import read_index
from airsweeper.sigmf import archive, meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix, write_scene
from tests.test_catalogue import analysed, heard


@pytest.mark.parametrize("driver", ["airspyhf", "hydrasdr", "ka9q", "sdrplay", "soapy"])
def test_private_clock_and_public_gap_offsets(tmp_path: Path, driver: str) -> None:
    source = Folder(tmp_path / "source")
    source.make()
    rate, centre = 48_000, 100_000_000
    iq = mix([], centre, rate, 2.5, np.random.default_rng(1))
    generated = write_scene(source.recordings, "sample", iq, centre, rate)
    meta = replace(
        generated,
        synthetic=False,
        driver=driver,
        full_scale=2048,
        rf_chain={"gain": 17.5, "clock_source": "external"},
        global_index=900_000_000,
        gaps=((24_000, 24_000), (48_000, 24_000)),
        dropped=48_000,
        start="2000-01-01T00:00:00Z",
        antenna_type="dipole",
        acq_scale_factor=2.5,
        attenuation_db=6,
    )
    write_meta(source.recordings, meta)
    path = meta_path(source.recordings, meta.name)
    assert read_meta(path) == meta
    packed = archive(source.recordings, read_meta(path), 0.01, lossless=True)
    assert read_meta(path) == packed
    local = json.loads(path.read_text())
    assert local["global"]["core:hw"] == driver
    assert local["global"]["airsweeper:rf_chain"] == meta.rf_chain
    assert [c["core:global_index"] for c in local["captures"]] == [
        900_000_000,
        900_048_000,
        900_096_000,
    ]
    assert [c["capture_details:start_capture"] for c in local["captures"]] == [
        "2000-01-01T00:00:00Z",
        "2000-01-01T00:00:01Z",
        "2000-01-01T00:00:02Z",
    ]
    before = {p.name: p.read_bytes() for p in source.recordings.iterdir()}
    copied = Folder(tmp_path / "copy")
    args = ["import", str(path), "--data", str(copied.root)]
    assert main([*args, "--move"]) != 0
    assert main(args) == 0
    assert read_meta(meta_path(copied.recordings, "sample")) == packed
    export = ["export", "sample", "--data", str(copied.root), "--out"]
    plain, info, iqz = (
        tmp_path / "plain",
        tmp_path / "sample.analysis.json",
        tmp_path / "sample.iqz",
    )
    for output in (plain, info, iqz):
        assert main([*export, str(output)]) == 0
    with iqz.open("rb") as stream:
        _, footer = read_index(stream)
    pair = meta_path(plain, "sample")
    for doc in [json.loads(pair.read_text()), json.loads(info.read_text()), footer]:
        assert "airsweeper:rf_chain" not in doc["global"]
        assert doc["global"]["airsweeper:index_reference"] == "relative"
        assert [c["core:global_index"] for c in doc["captures"]] == [0, 48_000, 96_000]
    assert read_meta(pair).global_index is None
    assert (plain / meta.file).read_bytes() == before[meta.file]
    with closing(Catalogue(copied.catalogue)) as catalogue:
        ident = catalogue.rows("SELECT id FROM recording")[0][0]
        catalogue.store(ident, analysed(heard(centre)))
    retain = ["retain", "--data", str(copied.root), "--apply"]
    assert main([*retain, "--cache", "sample"]) != 0
    copied.config.write_text("[retention]\nenabled = true\nttl_hours = 1\n")
    assert main([*retain, "--cache", "sample"]) == 0
    assert main(retain) == 0
    (clip,) = (copied.root / "derived-iq").rglob("*.sigmf-meta")
    assert read_meta(clip).global_index is None and read_meta(clip).rf_chain is None
    assert read_meta(meta_path(copied.recordings, "sample")) == packed
    assert {p.name: p.read_bytes() for p in source.recordings.iterdir()} == before
