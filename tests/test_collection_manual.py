"""Personal collection workflows with invented notes and no recordings."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from airsweeper.web.collection import main


def _config(root: Path, folder: str) -> list[str]:
    config = root / f"{folder}.toml"
    config.write_text(f'[storage]\ncollection="{folder}"')
    return ["--config", str(config)]


def test_manual_sightings_survive_merge_rebuild_and_restore(tmp_path: Path):
    args = _config(tmp_path, "original")
    main([*args, "add", "12345678", "2026-01-01T10:20+01:00", "Tone", "a < b"])
    main([*args, "add", "12345679", "2026-01-01T12:00Z", "Pulse", "second"])
    site = tmp_path / "original/site"
    slugs = {
        row["name"]: row["slug"] for row in json.loads((site / "index.json").read_text())["entries"]
    }
    main([*args, "merge", slugs["Tone"], slugs["Pulse"]])
    main([*args, "build"])
    main([*args, "export", str(tmp_path / "export")])
    main([*_config(tmp_path, "copy"), "restore", str(tmp_path / "export")])
    copy = tmp_path / "copy/site"
    (entry,) = json.loads((copy / "index.json").read_text())["entries"]
    assert entry["count"] == 2 and entry["certainty"] == "unidentified"
    assert "Manual · unidentified · Tone" in entry["methods"]
    page = (copy / "e" / f"{slugs['Pulse']}.html").read_text()
    assert "09:20:00 UTC · 12345678 Hz · Tone: a &lt; b" in page
    assert "12:00:00 UTC · 12345679 Hz · Pulse: second" in page


@pytest.mark.parametrize(
    "hz,time",
    [
        ("0", "2026-01-01T12:00Z"),
        ("10", "2026-01-01T12:00"),
    ],
)
def test_invalid_sighting(tmp_path: Path, hz: str, time: str):
    args = _config(tmp_path, "original")
    with pytest.raises(SystemExit) as error:
        main([*args, "add", hz, time, "Tone", "note"])
    assert error.value.code == 2
    main([*args, "build"])
    assert not json.loads((tmp_path / "original/site/index.json").read_text())["entries"]


def test_manual_ais_sighting_is_kept(tmp_path: Path):
    args = _config(tmp_path, "original")
    main([*args, "add", "12345678", "2026-01-01T12:00Z", "AIS", "invented note"])
    main([*args, "build"])
    (entry,) = json.loads((tmp_path / "original/site/index.json").read_text())["entries"]
    assert entry["name"] == "AIS" and entry["count"] == 1


def test_age_recovery_in_fresh_directory(tmp_path: Path):
    source = tmp_path / "source"
    dest = tmp_path / "destination"
    for root in (source, dest):
        root.mkdir()
        (root / "config.toml").write_text('[storage]\ncollection="signals"')

    def cli(root: Path, *args: str, success: bool = True) -> str:
        result = subprocess.run(
            [sys.executable, "-m", "airsweeper.web.collection", *args],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == (0 if success else 2), result.stderr
        return result.stdout.strip() if success else result.stderr

    cli(source, "add", "12345678", "2026-01-01T10:20Z", "Tone", "Two short pulses")
    backup = ("backup", "out", "--identity", "identity")
    if not shutil.which("age"):
        (source / "identity").touch()
        assert "Install age" in cli(source, *backup, success=False)
        assert not list((source / "out").iterdir())
        return
    for root in (source, dest):
        subprocess.run(
            ["age-keygen", "-o", "identity"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
    archive = Path(cli(source, *backup))
    assert archive.read_bytes().startswith(b"age-encryption.org/v1")
    shutil.copyfile(archive, dest / "copy.age")
    recover = ("recover", "copy.age", "--identity")
    assert "decrypt" in cli(dest, *recover, "identity", success=False)
    assert not (dest / "signals").exists()
    shutil.copyfile(source / "identity", dest / "recovery")
    cli(dest, *recover, "recovery")
    assert (dest / "signals/site/index.json").read_bytes() == (
        source / "signals/site/index.json"
    ).read_bytes()


def test_backup_publication_and_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    # Exercise the file protocol even on machines without age. This stand-in
    # only tags a byte stream and can simulate a faulty read-back.
    tool = tmp_path / "age"
    tool.write_text("""#!/bin/sh
set -eu
test "$2" = -i
case "$1" in
    --encrypt) printf 'fixture\\n'; test -z "${INTERRUPT:-}" || kill -TERM $$; cat ;;
    --decrypt) read -r tag; test "$tag" = fixture; cat; printf %s "${DAMAGE:-}" ;;
    *) exit 1 ;;
esac
""")
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    identity = tmp_path / "identity"
    identity.touch()
    args = _config(tmp_path, "original")
    main([*args, "add", "12345678", "2026-01-01T10:20Z", "Tone", "first"])
    target = tmp_path / "backups"
    backup = [*args, "backup", str(target), "--identity", str(identity), "--keep", "1"]
    main(backup)
    (first,) = target.iterdir()
    original = first.read_bytes()
    unrelated = target / ("collection-20260101T000000Z-" + "a" * 32 + ".age")
    shutil.copyfile(first, unrelated)
    monkeypatch.setenv("INTERRUPT", "yes")
    with pytest.raises(SystemExit):
        main(backup)
    assert "encrypt" in capsys.readouterr().err
    assert first.read_bytes() == original and set(target.iterdir()) == {first, unrelated}
    monkeypatch.delenv("INTERRUPT")
    monkeypatch.setenv("DAMAGE", "damaged")
    with pytest.raises(SystemExit):
        main(backup)
    assert "read-back" in capsys.readouterr().err
    assert first.read_bytes() == original and set(target.iterdir()) == {first, unrelated}
    monkeypatch.delenv("DAMAGE")
    main(backup)
    assert not first.exists() and unrelated.read_bytes() == original
    (archive,) = set(target.iterdir()) - {unrelated}
    recover = [*_config(tmp_path, "copy"), "recover", str(archive), "--identity"]
    with pytest.raises(SystemExit):
        main([*recover, str(tmp_path / "absent")])
    assert "identity" in capsys.readouterr().err and not (tmp_path / "copy").exists()
    main([*recover, str(identity)])
    assert (tmp_path / "copy/site/index.json").read_bytes() == (
        tmp_path / "original/site/index.json"
    ).read_bytes()
