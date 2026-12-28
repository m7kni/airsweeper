"""Keep an invented parent and replay its narrowband clips in isolation."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from sigmf import sigmffile

from airsweeper.catalogue import Catalogue
from airsweeper.cli import main
from airsweeper.model import Span
from airsweeper.sigmf import archive, meta_path, read_meta
from airsweeper.storage import Folder
from airsweeper.synth import generators
from airsweeper.synth.scene import Placement, mix, write_scene
from tests.test_catalogue import analysed, heard


@pytest.mark.parametrize("managed", [False, True])
def test_sparse_signal_collection_and_independent_listen(tmp_path: Path, managed: bool) -> None:
    folder = Folder(tmp_path / "source")
    folder.make()
    centre, rate = 440_100_000, 960_000
    packet = Placement(generators()["ax25-1200"], 440_000_000, 30, 0.5, 2)
    iq = mix([packet], centre, rate, 4, np.random.default_rng(7))
    meta = write_scene(folder.recordings, "wide", iq, centre, rate)
    packed = archive(
        folder.recordings, replace(meta, gaps=((900, 9600),), dropped=9600), 0.01, lossless=True
    )
    parent = folder.recordings / packed.file
    original = parent.read_bytes()
    output = tmp_path / "clips" / "signals.sigmf-collection"
    args = ["export", "wide", "--clips", "--data", str(folder.root), "--out", str(output)]
    assert main(args) != 0
    assert not output.exists()
    with closing(Catalogue(folder.catalogue)) as catalogue:
        ident = catalogue.add_recording(packed, len(original))
        detected = heard(440_000_000, "ax25-1200", width=16_000)
        unknown = heard(440_200_000)
        catalogue.store(
            ident,
            analysed(
                replace(detected, candidate=replace(detected.candidate, spans=(Span(0.5, 2.5),))),
                replace(
                    unknown,
                    candidate=replace(
                        unknown.candidate, spans=(Span(1, 1.1), Span(1.2, 1.3), Span(3, 3.1))
                    ),
                ),
            ),
        )
    companion = tmp_path / "wide.analysis.json"
    assert main(["export", "wide", "--data", str(folder.root), "--out", str(companion)]) == 0
    doc = json.loads(companion.read_text())
    sigmffile.SigMFFile(doc).validate()
    assert doc["global"]["core:dataset"] == parent.name
    assert doc["global"]["antenna:model"] == "software simulation (no antenna)"
    assert {
        item["name"]: item["version"] for item in doc["global"]["core:extensions"]
    } == dict.fromkeys(("airsweeper", "antenna", "capture_details", "signal"), "1.0.0")
    for capture in doc["captures"]:
        assert capture["capture_details:attenuation"] == 0
        assert capture["capture_details:acq_scale_factor"] == 1
        assert capture["capture_details:acquisition_bandwidth"] == meta.usable_hz
        assert capture["capture_details:source_file"] == meta.file
    assert doc["annotations"][0]["signal:detail"] == {"type": "digital", "standard": "AX.25"}
    assert doc["annotations"][0]["capture_details:SNRdB"] == 20
    assert [note["capture_details:signal_reference_number"] for note in doc["annotations"]] == [
        "wide-1",
        "wide-2",
        "wide-3",
        "wide-4",
    ]
    assert all("signal:detail" not in note for note in doc["annotations"][1:])
    assert "signal:emitter" not in companion.read_text()
    if managed:
        folder.config.write_text("[retention]\nenabled = true\nbudget_mb = 1\n")
        retain = ["retain", "--data", str(folder.root)]
        assert main([*retain, "--apply", "--cache", "wide"]) == 0
        (cache,) = (folder.root / "derived-iq").rglob("wide.iqz")
        output = cache.parent / "clips" / "signals.sigmf-collection"
        assert main([*retain, "--dry-run"]) == 0
        assert cache.exists() and not output.exists()
        assert main([*retain, "--apply"]) == 0
        assert not cache.exists()
        with closing(Catalogue(folder.catalogue, readonly=True)) as catalogue:
            assert catalogue.count("done") == 1
            assert len(catalogue.rows("SELECT id FROM observation")) == 2
    else:
        assert main(args) == 0
    collection = sigmffile.fromfile(str(output))
    collection.verify_stream_hashes()
    clips = [read_meta(meta_path(output.parent, name)) for name in collection.get_stream_names()]
    assert [clip.centre_hz for clip in clips] == [440_000_000, 440_200_000, 440_200_000]
    assert [clip.seconds for clip in clips] == [2.25, 0.55, 0.35]
    assert (
        datetime.fromisoformat(clips[0].start) - datetime.fromisoformat(meta.start)
    ).total_seconds() == 0.385
    for clip in clips:
        sidecar = meta_path(output.parent, clip.name)
        sigmffile.fromfile(str(sidecar)).validate()
        assert json.loads(sidecar.read_text())["annotations"]
    size = sum(file.stat().st_size for file in output.parent.iterdir())
    print(f"sparse IQ: parent {len(original)} B, collection with clips {size} B")
    assert size < len(original) // 10
    assert parent.read_bytes() == original and (folder.recordings / meta.file).exists()
    # The listener sees only the exported folder, never the parent recording.
    private = tmp_path / "replay"
    database = private / "out" / "listen.db"
    assert (
        main(
            [
                "listen",
                "440",
                "--mode",
                "ax25",
                "--in",
                str(output.parent),
                "--data",
                str(private),
                "--out",
                str(private / "out"),
                "--database",
                str(database),
                "--save-data",
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT count(*) FROM messages WHERE passed=1").fetchone()[0] >= 1
