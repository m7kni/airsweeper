"""The local importer must not consume the operator's source recording."""

import json
from dataclasses import replace
from pathlib import Path

import numpy as np

from airsweeper.cli import main
from airsweeper.config import load
from airsweeper.sigmf import meta_path, read_meta, write_meta
from airsweeper.storage import Folder
from airsweeper.synth.scene import mix, write_scene


def test_receiver_import_keeps_original(tmp_path: Path) -> None:
    source = tmp_path / "original"
    target = Folder(tmp_path / "destination")
    target.make()
    target.config.write_text('[viewer]\nmqtt_tags = ["fixture"]\ncot_positions = false\n')
    assert load(target.config).viewer.mqtt_tags == ("fixture",)
    rate, centre = 48_000, 100_000_000
    iq = mix([], centre, rate, 0.25, np.random.default_rng(68))
    generated = write_scene(source, "sample", iq, centre, rate)
    meta = replace(generated, global_index=987_000, rf_chain={"gain": 12.5})
    write_meta(source, meta)
    sidecar = meta_path(source, meta.name)
    samples = source / meta.file
    before = sidecar.read_bytes(), samples.read_bytes()
    args = ["import", str(sidecar), "--data", str(target.root)]
    assert main([*args, "--move"]) != 0, "import accepted a move of the receiver original"
    assert not list(target.recordings.iterdir())
    assert main(args) == 0
    copied = read_meta(meta_path(target.recordings, meta.name))
    assert copied.rf_chain == {"gain": 12.5} and copied.global_index == 987_000
    assert (target.recordings / copied.file).read_bytes() == before[1]
    assert (sidecar.read_bytes(), samples.read_bytes()) == before
    out = tmp_path / "shared"
    assert main(["export", "sample", "--data", str(target.root), "--out", str(out)]) == 0
    shared = json.loads(meta_path(out, meta.name).read_text())
    assert "airsweeper:rf_chain" not in shared["global"]
    assert "core:global_index" not in shared["captures"][0]
