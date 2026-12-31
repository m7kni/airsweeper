"""Exercise the release sample runner with invented programs, never host decoders."""

import sys

import pytest

from tools import decoder_samples as samples


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    monkeypatch.setattr(samples.os, "geteuid", lambda: 10001)
    monkeypatch.setattr(samples, "BUNDLE", tmp_path)
    (tmp_path / "bin").mkdir()
    (tmp_path / "root/tools/bin").mkdir(parents=True)
    app = tmp_path / "airsweeper/bin"
    app.mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{app}:{tmp_path}/bin")
    monkeypatch.setattr(
        samples, "CASES", {samples.files: ("ffmpeg-video",), samples.streams: ("leandvb",)}
    )

    def install(name, body):
        path = tmp_path / "bin" / name
        target = tmp_path / "root/tools/bin" / ("ffmpeg" if name == "ffmpeg-video" else name)
        target.write_text("import sys\nfrom pathlib import Path\n" + body)
        path.write_text(f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(target)!r})")
        path.chmod(0o700)

    install(
        "ffmpeg-video",
        'sys.stdout.buffer.write(Path(sys.argv[sys.argv.index("-i") + 1]).read_bytes())',
    )
    install("leandvb", "assert len(sys.stdin.buffer.read()) == 2000000")
    return install


INVENTORY = {
    "ffmpeg-video": {"result": "included", "path": "tools/bin/ffmpeg"},
    "leandvb": {"result": "candidate", "path": "tools/bin/leandvb"},
    "sdrplay": {"result": "left out"},
}


def test_image_lookup(bundle, tmp_path, monkeypatch):
    # The app's Python comes before the decoder launchers. Never substitute a
    # second Python just for the sample, or a missing reader import would pass.
    app = tmp_path / "airsweeper/bin/python3"
    for python in (app, tmp_path / "bin/python3"):
        python.write_text("invented")
        python.chmod(0o700)
    (tmp_path / "root/tools/js8env").mkdir()
    assert samples.selected("js8py", "tools/js8env")[0] == app
    script = tmp_path / "root/usr/src/iridium-toolkit/iridium-parser.py"
    script.parent.mkdir(parents=True)
    script.write_text("# invented")
    monkeypatch.setenv("IRIDIUM_PARSER", str(script))
    assert samples.selected(script.name, "usr/src/iridium-toolkit/iridium-parser.py")[0] == script
    with pytest.raises(ValueError, match="not a decoder"):
        samples.selected("sdrplay", "tools/bin/leandvb")
    with pytest.raises(ValueError, match="unregistered"):
        samples.selected("unknown", "tools/bin/leandvb")


def test_expected_set_and_user(bundle, monkeypatch):
    for inventory in (
        {},
        {"leandvb": INVENTORY["leandvb"]},
        {**INVENTORY, "new": {"result": "candidate"}},
    ):
        with pytest.raises(SystemExit, match="inventory mismatch"):
            samples.main(inventory)
    monkeypatch.setattr(samples.os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="image user"):
        samples.main(INVENTORY)


@pytest.mark.skipif(sys.platform != "linux", reason="the release image uses Linux inotify")
def test_file_and_stream_samples(bundle, tmp_path, capsys):
    assert samples.main(INVENTORY) == 0
    assert "leandvb: sample passed" in capsys.readouterr().out
    (tmp_path / "bin/ffmpeg-video").unlink()
    assert samples.main(INVENTORY) == 1
    output = capsys.readouterr().out
    assert "ffmpeg-video: failed" in output and "leandvb: sample passed" in output


@pytest.mark.skipif(sys.platform != "linux", reason="the release image uses Linux inotify")
@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("leandvb", "print('usage')"),
        ("leandvb", "sys.stdin.buffer.read(); print('adapter inactive')"),
        ("leandvb", "sys.stdin.buffer.read(); print('adapter failed', file=sys.stderr)"),
        ("leandvb", "sys.stdin.buffer.read(); print('unrecognised adapter')"),
        ("leandvb", "sys.stdin.buffer.read(); print('usage: decoder --help')"),
        ("leandvb", "Path('other.raw').write_bytes(b'other'); Path('other.raw').read_bytes()"),
        ("leandvb", "sys.stdin.buffer.read(); sys.exit(1)"),
        ("leandvb", "sys.stdin.buffer.read(); print('Error running command')"),
        ("leandvb", "sys.stdin.buffer.read(); print('thread_body_wrapper :error: ERROR thread[')"),
        ("ffmpeg-video", "Path('frame.rgb').read_bytes(); print('wrong pixels')"),
    ],
)
def test_rejects_broken_program(bundle, capsys, name, body):
    bundle(name, body)
    assert samples.main(INVENTORY) == 1
    output = capsys.readouterr().out
    assert f"{name}: failed" in output and "wrong pixels" not in output


@pytest.mark.skipif(sys.platform != "linux", reason="the release image uses Linux inotify")
def test_wrong_selected_path(bundle, tmp_path):
    # A launcher for the wrong program must not pass by consuming the right input.
    swapped = {**INVENTORY, "leandvb": {"result": "candidate", "path": "tools/bin/ffmpeg"}}
    assert samples.main(swapped) == 1
    (tmp_path / "airsweeper/bin/leandvb").hardlink_to(tmp_path / "bin/leandvb")
    assert samples.main(INVENTORY) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="the release image uses Linux inotify")
def test_missing_payload(bundle, tmp_path):
    (tmp_path / "root/tools/bin/leandvb").unlink()
    assert samples.main(INVENTORY) == 1


@pytest.mark.skipif(sys.platform != "linux", reason="the release image uses Linux inotify")
def test_launcher_consuming_data_without_its_decoder_fails(bundle, tmp_path):
    (tmp_path / "bin/leandvb").write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdin.buffer.read()"
    )
    assert samples.main(INVENTORY) == 1
