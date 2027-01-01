"""Picture ingest, disclosure and guarded file delivery through the viewer API."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
from collections import defaultdict
from collections.abc import AsyncGenerator, AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from threading import current_thread
from typing import Any, Self
from uuid import uuid4

import numpy as np
import pytest
from PIL import Image
from starlette.testclient import TestClient

from airsweeper import listen_search, listen_space, listen_store
from airsweeper.cli import main
from airsweeper.synth import satellite, wefax
from airsweeper.synth.scene import write_scene
from airsweeper.viewer import create_app, export
from tests.viewer.data import AUDIO, Recording, pictures, servers
from tests.viewer.test_app import settings


def test_picture_export_contains_metadata_only() -> None:
    # A clear picture's report can say what it saw, but can't publish its storage reference.
    filename = "b7" * 32 + ".png"
    when = datetime(2025, 10, 25, tzinfo=UTC)
    row = defaultdict(
        lambda: None,
        present=True,
        kind="frame",
        t=when,
        start=when,
        recording=uuid4(),
        key="a2" * 32,
        type="hrpt",
        encrypted=False,
        fields={"decoded": {"width": 640, "image": filename, "note": f"Checked {filename}"}},
    )
    found = export._row(row, "http://localhost", {}, ())
    assert found["fields"]["decoded"]["width"] == 640
    if filename in json.dumps(found):
        pytest.fail("Export contains a stored media reference.", pytrace=False)


def test_picture_availability_reuses_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = pictures._raster(0)
    name = hashlib.sha256(payload).hexdigest() + ".png"
    root = tmp_path / "pictures"
    root.mkdir()
    target = root / name
    target.write_bytes(payload)
    (root / "other").touch()  # removal from a mounted, non-empty folder
    key, recording = "a2" * 32, uuid4()
    current = True
    lifecycle: list[str] = []

    class Copy:
        """Stand in for the database protocol, not the HTTP handlers or file checks."""

        incompatible = False

        async def open(self) -> None:
            lifecycle.append("open")

        async def start_serving(self) -> None:
            lifecycle.append("start")

        async def check(self) -> None:
            lifecycle.append("check")

        async def close(self) -> None:
            lifecycle.append("close")

        @asynccontextmanager
        async def read(self) -> AsyncGenerator[Self]:
            assert lifecycle == ["open", "start", "check"]
            yield self

        @asynccontextmanager
        async def cursor(self, *, row_factory: Any) -> AsyncGenerator[Self]:
            yield self

        async def execute(self, sql: str | bytes, args: Any = ()) -> Self:
            query = sql.decode() if isinstance(sql, bytes) else sql
            if query.startswith("SELECT EXISTS(SELECT FROM pg_class"):
                self.rows = [(True,)]
            elif query.startswith("SELECT e.event_key,r.uid"):
                self.rows = [(key, recording)]
            elif query.startswith("SELECT e.id,e.event_key AS key"):
                self.rows = [{"encrypted": False, "raw": None, "checked": "passed"}]
            elif query.startswith("SELECT e.kind::text,"):
                self.rows = [("frame", False, "hrpt", None)]
            elif query.startswith("SELECT name FROM unnest"):
                self.rows = [(table,) for table in args[0] if table == "viewer_derived.picture"]
            elif query.startswith("SELECT a.filename,a.width,a.height"):
                assert args == (recording, key)
                self.rows = (
                    [{"filename": name, "width": pictures.WIDTH, "height": pictures.HEIGHT}]
                    if current
                    else []
                )
            else:
                pytest.fail(f"Unexpected query: {query}")
            return self

        async def fetchone(self) -> Any:
            return self.rows[0]

        async def fetchall(self) -> list[Any]:
            return self.rows

        async def __aiter__(self) -> AsyncIterator[Any]:
            for row in self.rows:
                yield row

    monkeypatch.setattr("airsweeper.viewer.app.Database", lambda *_, meter: Copy())
    opened, saved, read_bytes = 0, 0, 0
    open_image, save_image, read = Image.open, Image.Image.save, os.read

    def opening(*args: Any, **kwargs: Any) -> Image.Image:
        nonlocal opened
        opened += 1
        return open_image(*args, **kwargs)

    def saving(image: Image.Image, *args: Any, **kwargs: Any) -> None:
        nonlocal saved
        saved += 1
        save_image(image, *args, **kwargs)

    def reading(fd: int, count: int) -> bytes:
        nonlocal read_bytes
        chunk = read(fd, count)
        if current_thread().name == "viewer-files":
            read_bytes += len(chunk)
        return chunk

    monkeypatch.setattr(Image, "open", opening)
    monkeypatch.setattr(Image.Image, "save", saving)
    monkeypatch.setattr(os, "read", reading)
    with TestClient(create_app(settings(tmp_path, pictures.ROOT)), "http://localhost") as client:
        ready = client.get("/readyz")
        assert ready.status_code == 200 and ready.json() == {"status": "ready"}

        def expect(state: str, requests: int) -> None:
            for _ in range(requests):
                reply = client.get(
                    f"/api/v1/items/{key}/media", params={"recording": recording.hex}
                )
                assert reply.status_code == 200
                assert reply.json()["pictures"]["state"] == state
                assert name not in reply.text

        expect("available", 4)
        assert saved == 0, "availability encoded a PNG"
        assert 0 < opened <= 2 and read_bytes == len(payload)
        first_opens = opened

        # A rename over the old name can preserve size and mtime. It must still miss the cache.
        saved_times = target.stat()
        times = (saved_times.st_atime_ns, saved_times.st_mtime_ns)
        replacement = root / "replacement"
        replacement.write_bytes(b"X" + payload[1:])
        os.utime(replacement, ns=times)
        replacement.replace(target)
        expect("damaged", 2)
        assert opened == first_opens and read_bytes == 2 * len(payload)

        # Repair in place, again without changing the apparent mtime or size.
        target.write_bytes(payload)
        os.utime(target, ns=times)
        expect("available", 2)
        assert opened == 2 * first_opens and read_bytes == 3 * len(payload)

        current = False
        expect("never", 1)  # an available file must not bypass a withdrawn reference
        current = True
        target.unlink()
        expect("missing", 2)
        target.symlink_to(root / "other")
        expect("damaged", 1)
        assert saved == 0 and opened == 2 * first_opens and read_bytes == 3 * len(payload)

        target.unlink()
        target.write_bytes(payload)
        url = f"/api/v1/pictures/{recording.hex}/{key}/image?preview=1"
        colour = client.get(url)
        assert colour.status_code == 200 and client.get(url).content == colour.content
        assert colour.headers.get_list("cache-control") == ["private, no-store"]
        assert saved == 1, "repeated preview encoded a PNG"
        assert client.get(url + "&view=heat").content != colour.content and saved == 2
        current = False
        assert client.get(url).status_code == 404
        current = True
        target.write_bytes(b"X" + payload[1:])
        assert client.get(url).status_code == 422
    assert lifecycle == ["open", "start", "check", "close"]


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_checked_satellite_picture_from_the_same_harvest(tmp_path: Path) -> None:
    """Match the search copy against the original pixels and checked frame only."""
    pixels = Image.new("RGB", (24, 12), (24, 72, 132))
    pixels.putpixel((1, 2), (200, 112, 14))
    png = io.BytesIO()
    pixels.save(png, "PNG")
    body = png.getvalue()
    name = hashlib.sha256(body).hexdigest() + ".png"
    media = tmp_path / "pictures"
    media.mkdir(mode=0o700)
    image = media / name
    image.write_bytes(body)
    image.chmod(0o600)
    hz = 137_100_000
    capture = Recording("example-lrpt", "EX-Picture", datetime(2025, 1, 1, tzinfo=UTC), hz)
    for second, passed in ((3, True), (4, False)):
        capture.add(
            "messages",
            "lrpt",
            second,
            decoder="packet-lrpt",
            decoder_version="f" * 64,
            passed=passed,
            check="CCSDS Reed-Solomon (255,223)",
            decoded={
                "type": "lrpt",
                "variant": "meteor_m2-x_lrpt",
                "image": name,
                "width": 24,
                "height": 12,
                "frames_in_run": 5,
            },
        )
    source = tmp_path / "harvest.db"
    with listen_store.run(source, {}, program="harvest") as (db, run):
        listen_store.insert(db, run, AUDIO, capture.rows, capture.source)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, source)
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            reply = client.get("/api/v1/pictures")
            assert reply.status_code == 200
            [current] = reply.json()["items"]
            assert current["recording"] == capture.source["uid"][:32]
            assert current["t"] == "2025-01-01T00:00:03.000000Z"
            assert current["frequency"] == hz
            assert current["source"] == "meteor_m2-x_lrpt"
            quality = {
                "width": current["width"],
                "height": current["height"],
                "frames_in_run": current["frames"],
            }
            assert quality == {"width": 24, "height": 12, "frames_in_run": 5}
            new_image = client.get(
                f"/api/v1/pictures/{current['recording']}/{current['key']}/image"
            )
            assert new_image.status_code == 200
    with Image.open(io.BytesIO(new_image.content)) as shown:
        assert shown.format == "PNG" and shown.size == pixels.size
        assert shown.convert("RGB").tobytes() == pixels.tobytes()


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_harvest_publishes_weather_pictures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the external demodulator is replaced; make its PNG and checked frames here."""
    monkeypatch.delenv("AIRSWEEPER_PASSES", raising=False)
    monkeypatch.delenv("SATDUMP_PICTURES", raising=False)
    monkeypatch.delenv("SATDUMP_WEATHER", raising=False)
    monkeypatch.setattr(
        "airsweeper.harvest.futures.ProcessPoolExecutor",
        lambda workers, **kwargs: ThreadPoolExecutor(workers),
    )
    payload = np.random.default_rng(5).integers(0, 256, (12, 223))
    words = np.concatenate([payload, satellite.reed_solomon(payload)], axis=1).astype("u1")
    frames = b"".join(
        bytes.fromhex("1acffc1d") + word.T.tobytes() for word in words.reshape(3, 4, 255)
    )
    image = io.BytesIO()
    with Image.new("RGB", (2, 1), (19, 41, 97)) as raster:
        raster.save(image, "PNG")
    png = image.getvalue()
    filename = hashlib.sha256(png).hexdigest() + ".png"

    def external(args, work):
        (work / "output.cadu").write_bytes(frames)
        (work / "output.png").write_bytes(png)
        return b""

    monkeypatch.setattr(listen_space, "_run", external)
    lrpt = ("lrpt", 137_100_000, 1_000_000, 200_000)
    for index, (mode, centre, rate, width) in enumerate(
        (lrpt, ("hrpt", 1_700_000_000, 8_000_000, 3_000_000), lrpt)
    ):
        name = f"weather-{index}"
        # A short recording is enough for the stand-in. Predicted passes last one second.
        write_scene(
            tmp_path,
            name,
            np.ones(rate // 8, dtype="c8"),
            centre,
            rate,
            start=f"2025-01-01T00:00:0{index}+00:00",
        )
        path = tmp_path / f"{name}.sigmf-meta"
        if index < 2:
            doc = json.loads(path.read_bytes())
            doc["global"]["airsweeper:passes"] = [
                {
                    "start": 0,
                    "end": 1,
                    "hz": centre,
                    "mode": mode,
                    "norad": 123,
                    "doppler_hz": [0, 0],
                }
            ]
            path.write_text(json.dumps(doc))
        else:
            # An untracked request must also stage locally, even if listen has an output override.
            override = tmp_path / "standalone"
            override.mkdir(mode=0o700)
            monkeypatch.setenv("SATDUMP_PICTURES", str(override))
        assert (
            main(
                [
                    "harvest",
                    "--data",
                    str(tmp_path),
                    "--jobs",
                    "1",
                    "--retain",
                    "--channel",
                    f"{centre}:{width}:packet-{mode}",
                    str(path),
                ]
            )
            == 0
        ), "Weather harvest failed before publishing a PNG"
    assert (tmp_path / "audio" / filename).is_file(), "Harvest did not publish the checked PNG"
    assert (tmp_path / "audio" / filename).read_bytes() == png
    assert not list((tmp_path / "standalone").iterdir()), "Harvest wrote outside its media stage"
    root = "[viewer.roots.pictures]\nprefix='/invented/audio'\nfolder='audio'\n"
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, tmp_path / "harvest.db")
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        expected = ["meteor_hrpt", "meteor_m2-x_lrpt", "meteor_m2-x_lrpt"]
        assert (
            sorted(row[0] for row in pg.execute("SELECT source FROM viewer_derived.picture"))
            == expected
        )
        with TestClient(create_app(settings(tmp_path, root, reader)), "http://localhost") as client:
            found = client.get("/api/v1/pictures")
            assert found.status_code == 200
            assert sorted(row["source"] for row in found.json()["items"]) == expected
            for row in found.json()["items"]:
                reply = client.get(f"/api/v1/pictures/{row['recording']}/{row['key']}/image")
                assert reply.status_code == 200
                with (
                    Image.open(io.BytesIO(reply.content)) as clean,
                    Image.open(io.BytesIO(png)) as original,
                ):
                    assert clean.tobytes() == original.convert("RGB").tobytes()


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_harvest_wefax_picture_served(tmp_path: Path) -> None:
    # Phasing ends in the second bank minute, and the raster crosses into the third.
    expected = np.tile(wefax.geometry(), (10, 1))
    rate, centre, offset = 12_000, 10_208_900, 3_000
    tune = centre + offset  # 1900 Hz above the USB dial, not the capture centre.
    iq = np.pad(wefax.capture(expected, rate), (28 * rate, 0))
    iq *= np.exp(2j * np.pi * (np.arange(iq.size) % 4) / 4).astype(np.complex64)
    write_scene(tmp_path, "fax", iq, centre, rate, usable_hz=11_000)
    args = [
        "harvest",
        "--data",
        str(tmp_path),
        "--jobs",
        "1",
        "--retain",
        "--checkpoint",
        "--channel",
        f"{tune}:4000:listen-wefax",
        str(tmp_path / "fax.sigmf-meta"),
    ]
    assert main(args) == 0, "Harvest did not accept the explicit WEFAX channel"
    with closing(sqlite3.connect(tmp_path / "harvest.db")) as db:
        [(sample, text)] = db.execute(
            "SELECT sample_offset,fields FROM observations WHERE protocol='wefax'"
        ).fetchall()
        assert not db.execute("SELECT 1 FROM messages WHERE protocol='wefax'").fetchone()
    assert sample / rate == pytest.approx(63, abs=0.002)
    row = json.loads(text)
    assert row["decoder"] == "listen-wefax" and row["check"] is None
    fields = row["decoded"]
    assert fields["certainty"] == "measured" and fields["complete"]
    [target] = (tmp_path / "audio").glob("*.ppm")
    body = target.read_bytes()
    assert target.name == fields["file"] == hashlib.sha256(body).hexdigest() + ".ppm"
    assert target.stat().st_mode & 0o777 == 0o600

    root = "[viewer.roots.pictures]\nprefix='/invented/audio'\nfolder='audio'\n"
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, tmp_path / "harvest.db")
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        with TestClient(create_app(settings(tmp_path, root, reader)), "http://localhost") as client:
            found = client.get("/api/v1/pictures")
            assert found.status_code == 200
            [item] = found.json()["items"]
            assert (item["source"], item["frequency"], item["frames"]) == ("WEFAX", tune, 0)
            reply = client.get(f"/api/v1/pictures/{item['recording']}/{item['key']}/image")
            assert reply.status_code == 200 and reply.headers["content-type"] == "image/png"
    with Image.open(io.BytesIO(reply.content)) as served, Image.open(io.BytesIO(body)) as staged:
        assert served.size == staged.size == (1809, 140)
        assert served.tobytes() == staged.convert("RGB").tobytes()
        assert np.abs(np.asarray(served, dtype=int) - expected[:, :, None]).mean() < 2


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_gallery_admits_amateur_previews(tmp_path: Path) -> None:
    pixels = b"\x13\x29\x61" * 2
    ppm = b"P6\n2 1\n255\n" + pixels
    digest = hashlib.sha256(ppm).hexdigest()
    filename = digest + ".ppm"
    media = tmp_path / "pictures"
    media.mkdir(mode=0o700)
    (media / filename).write_bytes(ppm)
    capture = Recording(
        "example-raster", "EX-Picture", datetime(2025, 1, 1, tzinfo=UTC), 123_450_000
    )
    measured = ("feldhell", "atv-625-am", "atv-625-fm")
    checked = tuple(f"datv-dvbs-{rate}" for rate in (125, 250, 333, 500, 1000, 2000))
    check = "MPEG-TS PAT and PMT CRC-32"
    raster = {"file": filename, "sha256": digest, "width_px": 2, "height_px": 1}
    for second, mode in enumerate((*measured, *checked), 1):
        data = {"type": mode, **raster}
        if mode in measured:
            capture.add(
                "observations",
                mode,
                second,
                decoder="listen_amateur",
                decoded={**data, "certainty": "measured"},
            )
        else:
            capture.add(
                "messages",
                mode,
                second,
                decoder="listen_amateur",
                decoded=data,
                passed=True,
                check=check,
            )
    bad: list[tuple[str, str, str, dict[str, Any], dict[str, Any]]] = [
        (
            "observations",
            measured[0],
            "listen_amateur",
            {"certainty": "measured", "sha256": "0" * 64},
            {},
        ),
        (
            "observations",
            measured[1],
            "listen_amateur",
            {"certainty": "measured", "protected": True},
            {},
        ),
        ("observations", measured[2], "example", {"certainty": "measured"}, {}),
        ("observations", measured[2], "listen-wefax", {"certainty": "measured"}, {}),
        ("observations", checked[0], "listen_amateur", {"certainty": "measured"}, {}),
        ("messages", checked[1], "listen_amateur", {}, {"passed": False, "check": check}),
        (
            "messages",
            checked[2],
            "listen_amateur",
            {},
            {"passed": True, "check": "unrelated check"},
        ),
    ]
    for second, (kind, mode, decoder, override, extra) in enumerate(bad, 20):
        capture.add(
            kind,
            mode,
            second,
            decoder=decoder,
            decoded={"type": mode, **raster, **override},
            **extra,
        )
    source = tmp_path / "harvest.db"
    with listen_store.run(source, {}, program="harvest") as (db, run):
        listen_store.insert(db, run, AUDIO, capture.rows, capture.source)
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, source)
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        expected = sorted(mode.upper() for mode in (*measured, *checked))
        assert [
            row[0]
            for row in pg.execute("SELECT source FROM viewer_derived.picture ORDER BY source")
        ] == expected, "Catalogue did not admit the checked and measured amateur previews"
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            page = client.get("/api/v1/pictures")
            assert page.status_code == 200 and filename not in page.text
            assert sorted(row["source"] for row in page.json()["items"]) == expected
            for row in page.json()["items"]:
                assert row["frames"] == 0, "A programme check is not a video-frame check"
                url = f"/api/v1/pictures/{row['recording']}/{row['key']}"
                assert client.get(url).status_code == 200
                reply = client.get(url + "/image")
                assert reply.status_code == 200
                with Image.open(io.BytesIO(reply.content)) as clean:
                    assert clean.size == (2, 1) and clean.tobytes() == pixels
                pg.execute(
                    "UPDATE radio.event SET fields=fields-'check' WHERE event_key=%s", (row["key"],)
                )
                if row["source"].startswith("DATV-"):
                    assert client.get(url + "/image").status_code == 404


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_measured_pictures(tmp_path: Path) -> None:
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        made = pictures.load(pg, tmp_path, amateur=True)
        reader = servers.reader(pg, dsn)
        pictures.catalogue(dsn, reader)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            for mode in ("sstv", "wefax"):
                url = made.url(mode)
                reply = client.get(url)
                assert reply.status_code == 200, f"Missing measured {mode} picture"
                run = reply.json()["items"][0]
                assert run["source"] == mode.upper() and run["frames"] == 0
                with Image.open(io.BytesIO(client.get(url + "/image").content)) as clean:
                    assert clean.format == "PNG" and clean.size == (160, 120)
                    assert clean.getpixel((0, 0)) == (104, 104, 104)
                pg.execute(
                    "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (made.keys[mode],)
                )
                assert client.get(url + "/image").status_code == 404


@pytest.mark.skipif(os.getenv("TEST_PARADEDB") != "1", reason="needs the disposable ParadeDB")
def test_pictures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with servers.paradedb() as (_, dsn), servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        made = pictures.load(pg, tmp_path, bad_files=True)
        reader = servers.reader(pg, dsn)
        with TestClient(
            create_app(settings(tmp_path, pictures.ROOT, reader)), "http://localhost"
        ) as client:
            assert client.get("/api/v1/pictures").json()["items"] == []
            pg.execute(
                """UPDATE radio.event SET fields=jsonb_set(fields,'{protected}','true')
                WHERE event_key=%s""",
                (made.keys["doubtful"],),
            )
            pictures.catalogue(dsn, reader)
            withheld = made.keys["doubtful"]
            assert pg.execute(
                "SELECT EXISTS(SELECT FROM viewer_derived.picture WHERE key=%s)", (withheld,)
            ).fetchone() == (False,), "The refreshed catalogue contains a withheld picture."
            assert client.get(made.url("doubtful") + "/image").status_code == 404
            pg.execute(
                """UPDATE radio.event SET fields=fields-'protected' WHERE event_key=%s""",
                (withheld,),
            )
            pg.execute(
                """UPDATE radio.batch SET copied=now()
                WHERE recording_id=(SELECT id FROM radio.recording WHERE uid=%s)""",
                (made.recording,),
            )
            pictures.catalogue(dsn, reader)
            route = made.url("1.1")
            gallery = client.get("/api/v1/pictures")
            assert gallery.status_code == 200
            assert {item["key"] for item in gallery.json()["items"]} == {
                key for version, key in made.keys.items() if version not in {"unchecked", "portal"}
            }
            assert made.filenames["1.1"] not in gallery.text and pictures.MEMO not in gallery.text
            with monkeypatch.context() as small:
                small.setattr("airsweeper.viewer.api.pictures.PAGE", 1)
                path = "/api/v1/pictures"
                page = client.get(path).json()
                seen = list(page["items"])
                assert page["after"]
                while page["after"] is not None:
                    assert len(seen) < len(gallery.json()["items"])
                    legacy = client.get(path, params=page["after"]).json()
                    page = client.get(path, params={"after": json.dumps(page["after"])}).json()
                    assert page["items"] == legacy["items"]
                    seen.extend(page["items"])
                assert seen == gallery.json()["items"]
                for bad in ("broken", "[]", '{"key":null,"recording":null}'):
                    assert client.get(path, params={"after": bad}).status_code == 400
            runs = client.get(route)
            assert runs.status_code == 200
            items = {item["version"]: item for item in runs.json()["items"]}
            assert items["1.1"] == {
                "t": "2025-10-25T21:00:10.000000Z",
                "source": "meteor_hrpt",
                "satellite": "Example orbiter",
                "norad": 999999,
                "elevation_deg": 43,
                "frequency": 123_450_000,
                "width": 640,
                "height": 384,
                "frames": 30,
                "lines": [pictures.MARK],
                "key": made.keys["1.1"],
                "recording": made.recording,
                "channel": 1,
                "version": "1.1",
            }
            assert items["1.2"]["frames"] == 31
            assert items["2.0"]["channel"] == 2
            assert items["doubtful"]["lines"] is None  # bad offsets never become links
            assert made.filenames["1.1"] not in runs.text and pictures.MEMO not in runs.text

            images = [
                client.get(route + "/image", params={"view": view})
                for view in ("colour", "light", "heat")
            ]
            assert len({image.content for image in images}) == 3
            for reply in images:
                assert reply.status_code == 200 and reply.headers["content-type"] == "image/png"
                assert pictures.MEMO.encode() not in reply.content
                with Image.open(io.BytesIO(reply.content)) as clean:
                    assert clean.size == (640, 384) and not clean.info
                    clean.load()
            with Image.open(io.BytesIO(images[0].content)) as clean:
                assert clean.getpixel((0, 0)) == (0, 0, 0)  # the hidden RGB was not revealed
            assert client.get(made.url("1.2") + "/image").content != images[0].content
            detail = f"/api/v1/items/{made.keys['1.1']}"
            within = {"recording": made.recording}
            assert made.filenames["1.1"] not in client.get(detail, params=within).text
            assert (
                client.get(detail + "/media", params=within).json()["pictures"]["state"]
                == "available"
            )

            for version, status in (
                ("broken", 422),
                ("jpeg", 422),
                ("large", 422),
                ("dimensions", 422),
                ("link", 403),
                ("unchecked", 404),
                ("portal", 404),
            ):
                reply = client.get(made.url(version) + "/image")
                assert reply.status_code == status, (version, reply.text)
                assert made.filenames[version] not in reply.text and str(tmp_path) not in reply.text
            wrong_recording = route.replace(made.recording, uuid4().hex)
            assert client.get(wrong_recording + "/image").status_code == 404
            with TestClient(create_app(settings(tmp_path, dsn=reader)), "http://localhost") as off:
                assert off.get(route + "/image").json()["error"]["code"] == "no_folder"
                assert off.get("/api/v1/pictures").status_code == 200
                assert off.get(detail, params=within).status_code == 200

            # Withdraw a row in the source; on the next read, the stale index cannot serve it.
            pg.execute(
                """UPDATE radio.event SET fields=jsonb_set(fields,'{decoded,protected}','true')
                WHERE event_key=%s""",
                (made.keys["1.2"],),
            )
            assert made.keys["1.2"] not in client.get("/api/v1/pictures").text
            assert made.keys["1.2"] not in client.get(route).text
            assert client.get(made.url("1.2")).status_code == 404
            assert client.get(made.url("1.2") + "/image").status_code == 404
            media = client.get(f"/api/v1/items/{made.keys['1.2']}/media", params=within).json()
            assert media["pictures"]["state"] != "available"
            pg.execute(
                "UPDATE radio.event SET encrypted=true WHERE event_key=%s", (made.keys["1.1"],)
            )
            assert client.get(route + "/image").status_code == 404
            pg.execute("DELETE FROM radio.recording WHERE uid=%s", (made.recording,))
            pictures.catalogue(dsn, reader)
            assert client.get("/api/v1/pictures").json()["items"] == []
            assert pg.execute("SELECT count(*) FROM viewer_derived.picture").fetchone() == (0,)
