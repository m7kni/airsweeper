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
    for program in ("ffmpeg", "leandvb"):
        (tmp_path / "root/tools/bin" / program).write_bytes(b"invented payload")
    app = tmp_path / "airsweeper/bin"
    app.mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{app}:{tmp_path}/bin")
    monkeypatch.setattr(
        samples, "CASES", {samples.files: ("ffmpeg-video",), samples.streams: ("leandvb",)}
    )

    def install(name, body):
        path = tmp_path / "bin" / name
        path.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n" + body)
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
