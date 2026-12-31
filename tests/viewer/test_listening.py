"""Blind rounds through the viewer, with invented calls and two independent browsers."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import subprocess
import sys
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID
from zipfile import ZipFile

import numpy as np
import pytest
from starlette.requests import ClientDisconnect, Request

from airsweeper import cli, listen_enhance
from airsweeper.synth.base import fm
from airsweeper.viewer import files, listening
from airsweeper.viewer.api import listening as listening_api
from airsweeper.viewer.errors import Problem
from airsweeper.viewer.settings import Root
from tests.viewer.data import AUDIO, calls
from tests.viewer.test_backup import destination, run
from tests.viewer.test_calls import keys
from tests.viewer.test_edits import World, world
from tests.viewer.test_refresh import catch_up, load, remove
from tests.viewer.test_search import transcribe

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["destination", "world"]

BASE = "/api/v1/listening"
MODELS = ["recogniser one", "recogniser two", "recogniser three"]


def pool(world: World):
    load(world, calls.recordings()[0])
    found = keys(world)
    for name, key in found.items():
        if name.startswith("ex-lamp"):
            for model, words in zip(MODELS, ("Blue boat!", "blue BOAT", "Red boat"), strict=True):
                transcribe(world, key, model, words)
    catch_up(world)
    client = world.browser()
    response = client.post(BASE + "/pool", json={"filter": {"types": ["dmr"]}})
    assert response.status_code == 201, response.text
    chosen = response.json()["selection"]
    options = client.get(BASE + "/pool/" + chosen).json()
    assert options["calls"] == 3 and sorted(options["models"]) == sorted(MODELS)
    return client, chosen


def start(client, selection, kind="transcript", models=MODELS, size=2):
    response = client.post(
        BASE,
        json={"selection": selection, "kind": kind, "options": models, "size": size, "seed": 7},
    )
    assert response.status_code == 201, response.text
    return BASE + "/" + response.json()["id"]


def answer(client, path, now, verdict, **more):
    return client.post(
        path + "/answer",
        json={"revision": now["revision"], "place": now["place"], "verdict": verdict, **more},
    )


def test_resume_undo_and_reveal_only_answered_calls(world: World) -> None:
    first, selection = pool(world)
    second = world.browser()
    path = start(first, selection)
    now = first.get(path).json()
    assert now == second.get(path).json()
    assert now["place"] == 1 and now["total"] == 2
    assert sorted(now["texts"]) == ["blue boat", "red boat"]
    assert "recogniser" not in str(now) and "key" not in now and "seed" not in now
    assert first.get(path + "/results").json()["rounds"] == []
    assert first.get(path + "/2/audio/1").status_code == 404
    for bad in (True, -1, 2):
        assert answer(first, path, now, "best", choice=bad).status_code == 400
    chosen = now["texts"].index("blue boat")
    assert answer(first, path, now, "best", choice=chosen, exact=True).status_code == 200
    assert answer(second, path, now, "none").status_code == 409
    next_one = second.get(path).json()
    assert next_one["place"] == 2
    partial = second.get(path + "/results").json()
    assert len(partial["rounds"]) == 1
    assert "Chance" in partial["confidence"][0]
    assert [m["model"] for m in partial["models"] if m["exact"]] == sorted(MODELS[:2])
    assert second.post(path + "/undo", json={"revision": now["revision"]}).status_code == 409
    undo = second.post(path + "/undo", json={"revision": next_one["revision"]})
    assert undo.status_code == 200
    again = first.get(path).json()
    assert again["place"] == 1 and again["texts"] == now["texts"]
    assert answer(first, path, now, "none").status_code == 409
    assert answer(first, path, again, "no_speech").status_code == 200
    assert answer(first, path, first.get(path).json(), "skip").status_code == 200
    assert first.get(path).json()["done"] == 2
    result = first.get(path + "/results").json()
    assert result["verdicts"] == {"no_speech": 1, "skip": 1}
    assert result["seed"] == 7 and result["rounds"][0]["mode"] == "dmr"
    assert len({r["key"] for r in result["rounds"]}) == 2
    assert second.get(BASE).json()["tests"][0]["done"] == 2


def test_verified_references_make_one_undoable_edit_and_keep_prior_corrections(
    world: World,
) -> None:
    client, selection = pool(world)
    path = start(client, selection, "words")
    first = client.get(path).json()
    for text in ("Blue little boat!", "Red boat."):
        assert answer(client, path, client.get(path).json(), "words", text=text).is_success
    report = client.get(path + "/results").json()
    assert [row["reference"] for row in report["rounds"]] == ["blue little boat", "red boat"]
    assert client.post(path + "/promote", json={"revision": first["revision"]}).status_code == 409
    revision = {"revision": report["revision"]}
    change = client.post(path + "/promote", json=revision).json()
    assert change["count"] == 2
    for row in report["rounds"]:
        item = client.get(
            f"/api/v1/items/{row['key']}", params={"recording": row["recording"]}
        ).json()
        [correction] = item["corrections"]
        assert (
            correction["field"] == "transcript" and correction["corrected"] == row["answer"]["text"]
        )
    assert client.post(path + "/promote", json=revision).json() == {"count": 0, "change": None}

    def corrections():
        return dict(
            world.pg.execute(
                "SELECT key,value FROM viewer.correction WHERE field='transcript'"
            ).fetchall()
        )

    assert corrections() == {row["key"]: row["answer"]["text"] for row in report["rounds"]}
    assert client.post(f"/api/v1/changes/{change['change']}/undo", json={}).is_success
    assert corrections() == {}
    comparison = start(client, selection)
    for exact in (True, False):
        now = client.get(comparison).json()
        assert answer(
            client, comparison, now, "best", choice=now["texts"].index("red boat"), exact=exact
        ).is_success
    results = client.get(comparison + "/results").json()
    assert (
        client.post(comparison + "/promote", json={"revision": results["revision"]}).json()["count"]
        == 1
    )
    assert corrections() == {report["rounds"][0]["key"]: "red boat"}
    assert client.post(path + "/promote", json=revision).json()["count"] == 1
    assert corrections()[report["rounds"][0]["key"]] == "red boat"


def test_results_survive_shifted_keys_recording_removal_and_edit_backup(
    world: World, destination: World, tmp_path: Path
) -> None:
    client, selection = pool(world)
    path = start(client, selection, kind="words", size=1)
    now = client.get(path).json()
    assert "texts" not in now and "boat" not in str(now)
    assert answer(client, path, now, "best", choice=0).status_code == 400
    assert answer(client, path, now, "words", text="...").status_code == 400
    assert answer(client, path, now, "words", text="Blue little boat!").status_code == 200
    response = client.get(path + "/results?export=1")
    assert "attachment" in response.headers["content-disposition"]
    result = response.json()
    assert result["rounds"][0]["answer"]["text"] == "Blue little boat!"
    assert {m["model"]: (m["errors"], m["words"]) for m in result["models"]} == {
        MODELS[0]: (1, 3),
        MODELS[1]: (1, 3),
        MODELS[2]: (2, 3),
    }
    preference_path = start(client, selection, size=1)
    now = client.get(preference_path).json()
    choice = now["texts"].index("blue boat")
    assert (
        answer(client, preference_path, now, "best", choice=choice, exact=True).status_code == 200
    )
    preference = client.get(preference_path + "/results").json()
    assert {m["model"]: m["best"] for m in preference["models"]} == {
        MODELS[0]: 1,
        MODELS[1]: 1,
        MODELS[2]: 0,
    }
    reports = {path: result, preference_path: preference}

    talk = calls.recordings()[0]
    talk.rows = [
        (kind, row | {"sample_offset": row["sample_offset"] + 1000}) for kind, row in talk.rows
    ]
    load(world, talk, "2")
    old = {report["rounds"][0]["key"] for report in reports.values()}
    assert old.isdisjoint(keys(world).values())
    for test, report in reports.items():
        assert client.get(test + "/results").json() == report, (
            "saved results changed after keys shifted"
        )

    remove(world, talk.name)
    for test, report in reports.items():
        info = client.get(test).json()
        assert info["done"] == info["total"] == 1
        assert client.get(test + "/results").json() == report, "saved results changed after removal"

    folder = tmp_path / "backup"
    folder.mkdir()
    assert run(world, "backup", folder) == 0
    [backup] = folder.iterdir()
    assert run(destination, "restore", backup) == 0
    load(destination, calls.recordings()[0])
    assert destination.browser().get(path + "/results").json() == result


def test_protection_at_draw_resume_answer_play_and_export(world: World) -> None:
    client, selection = pool(world)
    path = start(client, selection, size=1)
    other = start(client, selection, size=1)
    now = client.get(path).json()
    assert answer(client, path, now, "best", choice=0).status_code == 200
    key = client.get(path + "/results").json()["rounds"][0]["key"]
    # Even if the old reading and the file name survive, a later protected
    # body, like a call marked encrypted by its status, hides both.
    world.pg.execute(
        """UPDATE radio.event SET fields='{"decoded":{"protected":true}}' WHERE event_key=%s""",
        (key,),
    )
    world.pg.execute(
        """UPDATE radio.call SET status='encrypted-skip' WHERE event_id IN
        (SELECT id FROM radio.event WHERE event_key<>%s)""",
        (key,),
    )
    assert client.get(BASE + "/pool/" + selection).json()["calls"] == 0
    assert (
        client.post(BASE, json={"selection": selection, "kind": "words", "size": 1}).status_code
        == 400
    )
    hidden = client.get(other).json()
    assert not hidden["available"] and "texts" not in hidden
    assert answer(client, other, hidden, "best", choice=0).status_code == 409
    assert client.get(other + "/1/audio/1").status_code == 404
    assert answer(client, other, hidden, "skip").status_code == 200
    for suffix in ("", "?export=1"):
        revealed = client.get(path + "/results" + suffix).json()
        assert revealed["rounds"] == revealed["models"] == []
        assert key not in str(revealed) and "boat" not in str(revealed)


def test_only_the_named_call_and_three_distinct_versions(world: World) -> None:
    client, _ = pool(world)
    [item] = client.get("/api/v1/search", params={"limit": 1, "q": "blue boat"}).json()["items"]
    named = {"key": item["key"], "recording": item["recording"]}
    selection = client.post(BASE + "/pool", json={"items": [named, named]}).json()["selection"]
    assert client.get(BASE + "/pool/" + selection).json()["calls"] == 1
    versions = ["Less hiss", "Voice band", "Original"]
    for wrong in (versions[:2], [versions[0]] * 3, ["unknown", *versions[:2]]):
        bad = {"kind": "sound", "selection": selection, "size": 1, "options": wrong}
        assert client.post(BASE, json=bad).status_code == 400
    orders = []
    for _ in range(2):
        path = start(client, selection, "sound", versions, size=1)
        now = client.get(path).json()
        assert all(name not in str(now) for name in versions)
        assert answer(client, path, now, "best", choice=0, exact=True).status_code == 400
        assert answer(client, path, now, "same").status_code == 200
        results = client.get(path + "/results").json()
        assert results["verdicts"] == {"same": 1}
        [round_] = results["rounds"]
        assert round_["key"] == named["key"]
        orders.append([o["models"][0] for o in round_["choices"]])
    assert orders[0] == orders[1] and sorted(orders[0]) == sorted(versions)


def test_ratings_are_separate(world: World) -> None:
    client, selection = pool(world)
    versions = ["Less hiss", "Voice band", "Original"]
    path = start(client, selection, "ratings", versions, size=1)
    now = client.get(path).json()
    assert answer(client, path, now, "ratings", comfort=3, clarity=0).status_code == 400
    assert answer(client, path, now, "ratings", comfort=None, clarity=0).status_code == 200
    result = client.get(path + "/results").json()
    assert result["verdicts"]["comfort_same"] == 1
    assert [m["model"] for m in result["models"] if m["clarity"]] == result["rounds"][0]["choices"][
        0
    ]["models"]
    assert not any(m["comfort"] for m in result["models"])


def _test_tones(high: int) -> bytes:
    # Two unmodulated tones distinguish the filters without any voice.
    tones = fm(np.full(16000, 80.0), 16000).real + fm(np.full(16000, float(high)), 16000).real
    return subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-b:a",
            "96k",
            "-f",
            "mp3",
            "pipe:1",
        ],
        input=(tones * 8000).astype("<i2").tobytes(),
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout


def test_sound_slots_cache_the_versions_the_results_name(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.settings.roots["audio"] = Root(str(AUDIO), tmp_path)
    client, selection = pool(world)
    sources = [tmp_path / f"ex-lamp-{stem}.mp3" for stem in ("one", "two", "three")]
    original = _test_tones(5800)
    for source in sources:
        source.write_bytes(original)

    render = listening.version
    renders = 0

    def counted(data: bytearray, name: str) -> bytes:
        nonlocal renders
        renders += 1
        return render(data, name)

    monkeypatch.setattr(listening, "version", counted)
    # The test's budget fits two of the one-second WAVs, but not three.
    monkeypatch.setattr(listening_api, "_WAV_CACHE_BYTES", 80_000, raising=False)
    path = start(client, selection, "sound", ["Less rumble", "Original", "Less hiss"], size=1)
    amplitudes, tags = [], []
    for slot in range(1, 4):
        url = path + f"/1/audio/{slot}"
        part = client.get(url, headers={"Range": "bytes=0-3"})
        assert part.status_code == 206 and part.content == b"RIFF"
        reply = client.get(url)
        assert reply.status_code == 200 and reply.headers["content-type"] == "audio/wav"
        assert reply.headers["cache-control"] == "no-store"
        tags.append(reply.headers["etag"])
        seek = client.get(url, headers={"Range": "bytes=100-200", "If-Range": tags[-1]})
        assert seek.status_code == 206 and seek.content == reply.content[100:201]
        assert part.headers["etag"] == seek.headers["etag"] == tags[-1]
        with wave.open(io.BytesIO(reply.content)) as recording:
            assert recording.getframerate() == 16000
            data = np.frombuffer(recording.readframes(16000), "<i2").astype(float)
        spectrum = abs(np.fft.rfft(data))
        amplitudes.append((spectrum[80], spectrum[5800]))
    assert renders == 3, "each slot should render once for seeks and replay"

    # An older slot was evicted, but the most recently used slot is still warm.
    warm = path + "/1/audio/3"
    assert client.get(warm).headers["etag"] == tags[2]
    assert renders == 3
    assert client.get(path + "/1/audio/1").headers["etag"] == tags[0]
    assert renders == 4

    # Replacing a file in place cannot replay the old bytes, even for a warm slot.
    replacement = _test_tones(5100)
    for source in sources:
        source.write_bytes(replacement)
    changed = client.get(warm, headers={"Range": "bytes=0-3", "If-Range": tags[2]})
    assert changed.status_code == 200 and changed.headers["etag"] != tags[2]
    assert renders == 5

    # The cache must not bypass protection, even while that variant is warm.
    world.pg.execute("UPDATE radio.event SET encrypted=true")
    assert client.get(warm).json()["error"]["code"] == "no_sound"
    assert renders == 5
    world.pg.execute("UPDATE radio.event SET encrypted=false")

    for source in sources:
        source.write_bytes(b"invalid")
    for _ in range(2):
        assert client.get(warm).json()["error"]["code"] == "sound_failed"
    assert renders == 7

    for source in sources:
        source.write_bytes(replacement)
    assert client.get(warm).headers["etag"] == changed.headers["etag"]
    assert renders == 7
    # A separate blind test must not reveal a warm slot from a previous test by timing.
    other = start(client, selection, "sound", ["Less rumble", "Original", "Less hiss"], size=1)
    assert client.get(other + "/1/audio/3").headers["etag"] == changed.headers["etag"]
    assert renders == 8

    assert answer(client, path, client.get(path).json(), "best", choice=1).status_code == 200
    assert client.get(warm).status_code == 404
    result = client.get(path + "/results").json()
    names = [c["models"][0] for c in result["rounds"][0]["choices"]]
    assert [m["model"] for m in result["models"] if m["best"]] == [names[1]]
    by_name = dict(zip(names, amplitudes, strict=True))
    bass, high = by_name["Original"]
    assert by_name["Less rumble"][0] < bass / 10 and by_name["Less rumble"][1] > high / 2
    assert by_name["Less hiss"][1] < high / 10 and by_name["Less hiss"][0] > bass / 2


def tone(path: Path, seconds: int, pitch: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={pitch}:duration={seconds}",
            path,
        ],
        check=True,
        timeout=20,
    )


def test_compare_existing_cleaned_copy(world: World, tmp_path: Path) -> None:
    audio, copies = tmp_path / "audio", tmp_path / "copies"
    audio.mkdir()
    copies.mkdir(mode=0o700)
    world.settings = replace(
        world.settings, copies=copies, cleaner=(tmp_path / "unused", tmp_path / "model")
    )
    world.settings.roots["audio"] = Root(str(AUDIO), audio)
    load(world, calls.recordings()[2])
    catch_up(world)
    client = world.browser()
    for name in ("early", "late"):
        original = audio / f"ex-night-{name}.mp3"
        tone(original, 2)
    selection = client.post(BASE + "/pool", json={"filter": {"types": ["nfm"]}}).json()["selection"]
    assert "DPDFNet2" in client.get(BASE + "/pool/" + selection).json()["versions"]
    path = start(client, selection, "sound", ["Original", "Less hiss", "DPDFNet2"], 1)
    assert not client.get(path).json()["available"]
    for original in audio.glob("*.mp3"):
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        made = listen_enhance._copy_path(Path(listen_enhance.SHA256, digest), copies)
        tone(made, 1, pitch=700)
        made.chmod(0o600)
    now = client.get(path).json()
    assert now["available"] and "DPDFNet2" not in str(now)
    lengths = []
    for slot in range(1, 4):
        with wave.open(io.BytesIO(client.get(path + f"/1/audio/{slot}").content)) as clip:
            lengths.append(clip.getnframes() / clip.getframerate())
    # A warm cleaned slot must follow the copy's digest, not the unchanged original.
    cleaned = path + f"/1/audio/{lengths.index(min(lengths)) + 1}"
    tag = client.get(cleaned).headers["etag"]
    for copy in copies.glob("*.mp3"):
        tone(copy, 1, pitch=900)
        copy.chmod(0o600)
    replaced = client.get(cleaned, headers={"Range": "bytes=0-3", "If-Range": tag})
    assert replaced.status_code == 200 and replaced.headers["etag"] != tag
    assert answer(client, path, now, "same").status_code == 200
    choices = client.get(path + "/results").json()["rounds"][0]["choices"]
    assert [c["models"] for c, seconds in zip(choices, lengths, strict=True) if seconds < 1.5] == [
        ["DPDFNet2"]
    ]


@pytest.fixture
def benchmark_request() -> Request:
    key = UUID(int=1)
    rows = AsyncMock()
    rows.fetchall.return_value = [
        ("sample", key, "dmr", 12, {"verdict": "words", "text": "Boat"}, [])
    ]
    db = MagicMock()
    db.read.return_value.__aenter__.return_value.execute = AsyncMock(return_value=rows)
    source = AsyncMock()
    source.audio.side_effect = lambda *_: files.Audio(
        4, "a" * 64, True, bytearray(b"clip"), files.Space(4)
    )
    state = SimpleNamespace(
        db=db, files=source, settings=SimpleNamespace(export_limit_bytes=1 << 30)
    )
    return Request(
        {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "app": SimpleNamespace(state=state),
            "path_params": {"id": key},
            "query_string": b"",
        }
    )


def test_benchmark_sizes(benchmark_request: Request, monkeypatch: pytest.MonkeyPatch) -> None:
    async def exercise():
        state = benchmark_request.app.state
        state.settings.export_limit_bytes = 1
        with pytest.raises(Problem) as configured:
            await listening_api.benchmark(benchmark_request)
        assert configured.value.status == 413
        state.settings.export_limit_bytes = 1 << 30
        # Enough for the clip and manifest, but not the complete ZIP.
        monkeypatch.setattr(listening_api, "_BENCHMARK_TEMP_BYTES", 300, raising=False)
        with pytest.raises(Problem) as temporary:
            await listening_api.benchmark(benchmark_request)
        assert temporary.value.status == 413
        monkeypatch.setattr(listening_api, "_BENCHMARK_TEMP_BYTES", 4096)
        response = await listening_api.benchmark(benchmark_request)
        await response(benchmark_request.scope, AsyncMock(), AsyncMock())
        assert response.status_code == 200

    asyncio.run(exercise())


def test_benchmark_stream_lifetime(benchmark_request: Request) -> None:
    async def exercise():
        async def disconnect(message):
            if message["type"] == "http.response.body":
                with pytest.raises(Problem) as busy:
                    await listening_api.benchmark(benchmark_request)
                assert busy.value.status == 503 and busy.value.body["error"]["retry"]
                raise OSError

        response = await listening_api.benchmark(benchmark_request)
        with pytest.raises(ClientDisconnect):
            await response(benchmark_request.scope, AsyncMock(), disconnect)
        for _ in range(2):
            response = await listening_api.benchmark(benchmark_request)
            send = AsyncMock()
            await response(benchmark_request.scope, AsyncMock(), send)
            with ZipFile(io.BytesIO(send.await_args_list[1].args[0]["body"])) as archive:
                assert archive.read("audio/000001.mp3") == b"clip"

    asyncio.run(exercise())


def test_offline_benchmark_matches_viewer_and_omits_encrypted_calls(
    world: World, tmp_path: Path
) -> None:
    audio = tmp_path / "audio"
    audio.mkdir()
    for i, name in enumerate(("one", "two", "three")):
        tone(audio / f"ex-lamp-{name}.mp3", 1, pitch=350 + i * 100)
    with world.config.open("a") as config:
        config.write(f"[viewer.roots.audio]\nprefix='{AUDIO}'\nfolder='audio'\n")
    world.settings.roots["audio"] = Root(str(AUDIO), audio)
    client, selection = pool(world)
    world.pg.execute("UPDATE radio.event SET snr_db=16 WHERE kind='call'")
    path = start(client, selection, "words", size=2)
    for text in ("Blue boat!", "Red boat"):
        assert answer(client, path, client.get(path).json(), "words", text=text).is_success
    first, second = client.get(path + "/results").json()["rounds"]
    original = next(audio / name for name, key in keys(world).items() if key == first["key"])
    world.pg.execute(
        "UPDATE radio.call SET status='encrypted-skip' WHERE event_id IN (SELECT id FROM radio.event WHERE event_key=%s)",
        (second["key"],),
    )
    url = path + "/benchmark"
    assert client.get(url + "?mode=nfm").status_code == 404
    assert client.get(url + "?min_snr=17").status_code == 404
    assert client.get(url + "?max_snr=14").status_code == 404
    assert client.get(url + "?min_snr=nan").status_code == 400
    download = client.get(url + "?mode=dmr&min_snr=16&max_snr=16")
    assert download.is_success, download.text
    args = ["--config", str(world.config), "--mode", "dmr", "--min-snr", "16", "--max-snr", "16"]
    for folder in (tmp_path / "one", tmp_path / "two"):
        subprocess.run(
            [sys.executable, "-m", "airsweeper", "listening", "export", *args, str(folder)],
            check=True,
            timeout=30,
        )
        assert cli.main(["listening", "export", *args, str(folder)]) == cli.FAILED
        manifest = (folder / "manifest.jsonl").read_bytes()
        record = json.loads(manifest)
        assert record["text"] == "Blue boat!" and record["mode"] == "dmr" and record["snr_db"] == 16
        assert first["key"].encode() not in manifest
        with ZipFile(io.BytesIO(download.content)) as archive:
            assert archive.namelist() == [record["audio"], "manifest.jsonl"]
            assert archive.read("manifest.jsonl") == manifest
            assert (
                archive.read(record["audio"])
                == (folder / record["audio"]).read_bytes()
                == original.read_bytes()
            )


def test_leaderboard_keeps_versions_apart_and_shares_wins(world: World) -> None:
    client, selection = pool(world)
    path = start(client, selection, "words", size=1)
    assert answer(client, path, client.get(path).json(), "words", text="Blue boat").is_success
    world.pg.execute("UPDATE radio.transcript SET version='2' WHERE model=%s", (MODELS[0],))
    other = start(client, selection)
    now = client.get(other).json()
    assert answer(client, other, now, "best", choice=now["texts"].index("blue boat")).is_success
    assert answer(client, other, client.get(other).json(), "skip").is_success
    models = client.get(BASE + "/leaderboard").json()["models"]
    assert {
        (r["model"], r["version"]): (r["errors"], r["words"], r["wins"], r["decisions"])
        for r in models
    } == {
        (MODELS[0], "1"): (0, 2, 0, 0),
        (MODELS[0], "2"): (0, 0, 1, 1),
        (MODELS[1], "1"): (0, 2, 1, 1),
        (MODELS[2], "1"): (1, 2, 0, 1),
    }


def test_counts_and_evidence_use_direct_decisions(world: World) -> None:
    load(world, calls.long(10))
    for key in keys(world).values():
        transcribe(world, key, "ash", "green")
        transcribe(world, key, "elm", "blue")
    world.pg.execute("UPDATE radio.event SET snr_db=CASE WHEN id%2=0 THEN 5 ELSE 25 END")
    client = world.browser()
    selection = client.post(BASE + "/pool", json={}).json()["selection"]
    path = start(client, selection, models=["ash", "elm"], size=10)
    for _ in range(10):
        now = client.get(path).json()
        assert (
            answer(client, path, now, "best", choice=now["texts"].index("green")).status_code == 200
        )
    result = client.get(path + "/results").json()
    assert [m["best"] for m in result["models"]] == [10, 0]
    assert {g["strength"]: g["best"] for g in result["groups"] if g["model"] == "ash"} == {
        "Below 10 dB": 5,
        "20 dB or more": 5,
    }
    assert "clear" in result["confidence"][0]


def test_archived_results_stay_ordered_and_read_only(world: World) -> None:
    [(key,)] = world.pg.execute("""INSERT INTO viewer.listening_test(name,kind)
        VALUES ('An earlier test','ratings') RETURNING id""").fetchall()
    world.pg.execute(
        """INSERT INTO viewer.listening_round(test,place,source_number,mode,choices,answer,answered)
        SELECT %s,i,10*i,'fm','[{"models":["fir"]},{"models":["ash"]},{"models":["elm"]}]',
        '{"verdict":"ratings","comfort":1,"clarity":null}',now() FROM (VALUES(2),(1)) r(i)""",
        (key,),
    )
    client = world.browser()
    path = f"{BASE}/{key}"
    info = client.get(path).json()
    assert info["done"] == 2 and info["archived"]
    assert client.post(path + "/undo", json={"revision": info["revision"]}).status_code == 409
    result = client.get(path + "/results").json()
    assert [r["source_number"] for r in result["rounds"]] == [10, 20]
    assert result["verdicts"] == {"ratings": 2, "clarity_same": 2}
    assert {m["model"]: m["comfort"] for m in result["models"]} == {"ash": 2, "elm": 0, "fir": 0}
