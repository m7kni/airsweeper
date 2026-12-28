"""Local batch to worker to viewer, with an invented two-second archive."""

import json
import subprocess
import sys

import numpy as np

from tests.viewer.test_media_catalogue import CENTRE, SECRET, Shelf, shelf, world
from tests.viewer.test_refresh import catch_up
from tests.viewer.test_survey_source import NAME, RATE, prepared

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]


def unknown(hz: int, second: float, duration: float = 0.1) -> tuple:
    facts = {"duration_s": duration, "snr_db": 30, "sample_offset": round(second * RATE)}
    return ("burst", "observations", "unknown", hz, second, facts)


def command(shelf: Shelf) -> list[str]:
    return [
        sys.executable,
        "-m",
        "airsweeper.cli",
        "viewer",
        "bulk-clips",
        str(shelf.root),
        "--prefix",
        "/invented/data",
        "--config",
        str(shelf.world.config),
    ]


def run(shelf: Shelf, budget: int) -> dict:
    result = subprocess.run(
        [*command(shelf), "--bytes", str(budget)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert NAME not in result.stdout and str(shelf.root) not in result.stdout
    return json.loads(result.stdout)


def test_bulk_clips_resume(shelf: Shelf) -> None:
    rec, item, iq = prepared(
        shelf,
        unknown(CENTRE, 0),
        unknown(CENTRE + 1000, 0.1),
        unknown(CENTRE + 2000, 1.1),
        unknown(CENTRE + 3000, 1.95),
    )
    shelf.load(unknown(CENTRE, 0), ordinal=2)
    shelf.world.pg.execute(
        "UPDATE radio.recording SET path='/invented/data/recordings/absent.sigmf-data.zst' WHERE uid=%s",
        (shelf.recording(2),),
    )
    catch_up(shelf.world)
    source = shelf.root / "recordings" / f"{NAME}.sigmf-data.zst"
    original = source.read_bytes()
    small = run(shelf, 1)
    assert small["budget"] == 1 and small["bytes"] == 0
    refused = subprocess.run(
        command(shelf), check=False, capture_output=True, text=True, timeout=30
    )
    assert refused.returncode == 2 and "--bytes" in refused.stderr
    assert not list(shelf.root.rglob("manifest.json"))
    made = run(shelf, 2_000_000)
    assert made["missing_original"] == 1 and made["incomplete"] == 1
    assert made["duplicates"] == 1 and made["clips"] == 2
    [manifest] = shelf.root.rglob("manifest.json")
    folder = manifest.parent
    assert made["bytes"] == sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
    stamp = manifest.stat().st_ino
    again = run(shelf, 2_000_000)
    assert again["existing"] == 1 and again["bytes"] == 0
    assert manifest.stat().st_ino == stamp
    assert source.read_bytes() == original
    assert shelf.read()
    assert shelf.states() == {"available": 2}
    client = shelf.world.browser()
    [absent] = shelf.keys.values()
    missing = client.get(f"/api/v1/items/{absent}/measure")
    assert missing.status_code == 200, missing.text
    assert "retained" not in missing.json()
    assert missing.json()["why"][0]["code"] in {"waiting", "file_missing", "original_removed"}
    assert client.get(f"{item}/measure").json()["retained"]["clip"]
    for first in (0, RATE):
        data = client.get(
            f"{rec}/clip.sigmf-data", params={"first": first, "samples": 1000, "frequency": CENTRE}
        )
        assert data.status_code == 200, data.text
        expected = iq[first : first + RATE].view(np.float32)
        assert data.content == np.rint(expected * 128).astype("<i2").tobytes()
    assert run(shelf, 2_000_000)["covered"] == 3


def test_bulk_clips_partial_and_exact_budget(shelf: Shelf) -> None:
    prepared(shelf, unknown(CENTRE, 0))
    catch_up(shelf.world)
    size = run(shelf, 2_000_000)["bytes"]
    [manifest] = shelf.root.rglob("manifest.json")
    saved = manifest.rename(manifest.with_suffix(".partial"))
    assert run(shelf, size)["partial"] == 1
    assert saved.is_file() and not manifest.exists()
    leftover = manifest.parent.rename(manifest.parent.with_name("1.partial"))
    assert run(shelf, size - 1)["budget"] == 1
    assert not manifest.parent.exists()
    assert run(shelf, size)["bytes"] == size
    assert manifest.is_file() and (leftover / saved.name).is_file()
    body = next(manifest.parent.glob("clips/*.zst"))
    body.write_bytes(bytes(body.stat().st_size))
    assert run(shelf, size)["partial"] == 1


def test_bulk_clips_shared_budget(shelf: Shelf) -> None:
    prepared(shelf, unknown(CENTRE, 0))
    catch_up(shelf.world)
    size = run(shelf, 2_000_000)["bytes"]
    # Two further recording IDs refer to identical invented inputs. Each set
    # costs the same, including the fixed length keys and the SQLite index.
    for ordinal in (2, 3):
        shelf.load(unknown(CENTRE, 0), ordinal=ordinal)
        shelf.world.pg.execute(
            "UPDATE radio.recording SET path=%s,rate=%s,seconds=2 WHERE uid=%s",
            (f"/invented/data/recordings/{NAME}.sigmf-meta", RATE, shelf.recording(ordinal)),
        )
    catch_up(shelf.world)
    limited = run(shelf, size * 2 - 1)
    assert limited["budget"] == 1 and limited["bytes"] == size
    resumed = run(shelf, size)
    assert resumed["existing"] == 2 and resumed["bytes"] == size
    assert shelf.read()
    assert shelf.states() == {"available": 3}


def test_bulk_clips_exclusions(shelf: Shelf) -> None:
    secret = (
        "secret",
        "calls",
        "dmr",
        SECRET,
        0,
        {"seconds": 0.2, "encrypted": "yes", "status": "encrypted"},
    )
    prepared(shelf, unknown(CENTRE, 0), secret)
    catch_up(shelf.world)
    assert run(shelf, 2_000_000)["encrypted"] == 1
    shelf.write(
        [],
        info={"recording_uid": shelf.recording().hex.ljust(64, "0")},
        skipped=(("observation", "unknown", CENTRE, "outside band", 1),),
    )
    assert shelf.read()
    result = run(shelf, 2_000_000)
    assert result["excluded"] == 1 and result["bytes"] == 0
