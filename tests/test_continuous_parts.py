"""Exercise interrupted continuous dwells with invented samples only."""

import errno
import os
import shutil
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


@pytest.mark.parametrize("attributes", [True, False])
def test_stop_reclaims_interrupted_part(command, tmp_path, monkeypatch, attributes):
    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "no extended attributes")

    if not attributes:
        monkeypatch.setattr(os, "setxattr", unsupported, raising=False)
    read = synthetic_session._Session.__next__

    def interrupt(stream):
        chunk = read(stream)
        if chunk.config.centre_hz == 110000000:
            # Run the installed stop handler synchronously in the invented source.
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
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


@pytest.fixture
def failed_part(command, tmp_path, monkeypatch):
    read = synthetic_session._Session.__next__

    def disconnect(stream):
        chunk = read(stream)
        if chunk.first:
            # A fatal I/O fault leaves a draft for restart. Receiver losses
            # now retire theirs immediately while the inode is pinned.
            raise OSError("invented I/O interruption")
        return chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", disconnect)
    assert continuous.main([*command, "--passes", "1"]) == 1
    (part,) = (tmp_path / "continuous" / "recordings").glob("*.part")
    assert part.stat().st_size > 0
    return part


def test_restart_only_reclaims_marked_inode(command, failed_part, capsys):
    part = failed_part
    old = part.with_name("a" * 32 + ".part")
    old.write_bytes(b"unproven")
    link = part.with_name("b" * 32 + ".part")
    link.symlink_to(old)
    capsys.readouterr()
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert not part.exists()
    assert old.read_bytes() == b"unproven" and link.is_symlink()
    error = capsys.readouterr().err
    assert "2" in error and old.name not in error and link.name not in error
    assert str(part.parent) not in error


@pytest.mark.parametrize("replacement", ["copy", "symlink", "hardlink"])
def test_restart_keeps_changed_part(command, failed_part, replacement, capsys):
    part = failed_part
    saved = part.with_name("saved.sigmf-data")
    part.rename(saved)
    if replacement == "copy":
        shutil.copy2(saved, part)
    elif replacement == "symlink":
        part.symlink_to(saved)
    else:
        part.hardlink_to(saved)
    before = saved.read_bytes()
    capsys.readouterr()
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert part.read_bytes() == saved.read_bytes() == before
    assert "1" in capsys.readouterr().err


@pytest.mark.parametrize("restart", [False, True])
def test_replacement_at_retirement_survives(command, tmp_path, monkeypatch, capsys, restart):
    spool = tmp_path / "continuous" / "recordings"
    read = synthetic_session._Session.__next__

    def interrupt(stream):
        chunk = read(stream)
        if chunk.first:
            if restart:
                raise OSError("invented I/O interruption")
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)
        return chunk

    monkeypatch.setattr(synthetic_session._Session, "__next__", interrupt)
    if restart:
        assert continuous.main([*command, "--passes", "1"]) == 1
    capsys.readouterr()
    saved = spool / "saved"
    rename = os.rename

    def interleave(operation):
        def replace(source, *args, **kwargs):
            path = os.fsdecode(source)
            if (
                os.path.dirname(path) == str(spool)
                and path.endswith(".part")
                and not saved.exists()
                and not (args and str(args[0]).endswith(".sigmf-data"))
            ):
                rename(source, saved)
                with open(source, "xb") as replacement:
                    replacement.write(b"unrelated")
            return operation(source, *args, **kwargs)

        return replace

    monkeypatch.setattr(os, "unlink", interleave(os.unlink))
    monkeypatch.setattr(os, "rename", interleave(rename))
    continuous.main([*command, "--passes", "0" if restart else "1"])
    assert saved.stat().st_size > 0
    assert any(p.read_bytes() == b"unrelated" for p in spool.rglob("*.part")), (
        "retirement deleted the replacement"
    )
    error = capsys.readouterr().err
    assert error and str(spool) not in error
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert capsys.readouterr().err


def test_restart_reclaims_failed_publication(command, tmp_path, monkeypatch, capsys):
    rename = os.rename

    def interrupt(source, target, *args, **kwargs):
        if str(source).endswith(".part") and str(target).endswith(".sigmf-data"):
            raise OSError("invented failure before sample publication")
        return rename(source, target, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "rename", interrupt)
        assert continuous.main([*command, "--passes", "1"]) == 1
    assert "invented failure before sample publication" in capsys.readouterr().err
    spool = tmp_path / "continuous" / "recordings"
    (part,) = spool.iterdir()
    assert part.suffix == ".part" and part.stat().st_size > 0
    assert continuous.main([*command, "--passes", "0"]) == 0
    assert not list(spool.iterdir()), "failed publication stranded a completed part"
    assert not list((tmp_path / "out").iterdir())
