"""The backup CLI with disposable stand-ins for the PostgreSQL clients."""

import errno
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from airsweeper.viewer import backup
from tests.test_telemetry import receiving, signals

_SECRET = "invented-service-value"
_CLI = [sys.executable, "-m", "airsweeper.viewer.backup"]


def _client(path: Path, source: str) -> None:
    path.write_text(f"#!{sys.executable}\n{source}\n")
    path.chmod(0o700)


@pytest.fixture
def job(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PGPASSWORD", _SECRET)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    service = tmp_path / "service.conf"
    service.write_text(f"[airsweeper-backup]\npassword={_SECRET}\n")
    service.chmod(0o600)
    folder = tmp_path / "archives"
    _client(
        tools / "pg_dump",
        f"""import os, sys
from pathlib import Path
assert {_SECRET!r} not in repr(sys.argv)
assert {_SECRET!r} not in repr(os.environ)
assert {_SECRET!r} in Path(os.environ['PGSERVICEFILE']).read_text()
os.write(1, b'fixture')""",
    )
    _client(tools / "pg_restore", "import sys; assert sys.stdin.buffer.read() == b'fixture'")
    return folder, tools, [str(folder), "--service-file", str(service), "--keep", "1"]


def _run(args: list[str], *, ok: bool = True) -> subprocess.CompletedProcess[str]:
    run = subprocess.run([*_CLI, *args], capture_output=True, text=True, timeout=15, check=False)
    assert run.returncode == (0 if ok else 1), run.stderr
    assert _SECRET not in run.stdout + run.stderr
    return run


def _opened_backup(folder: Path) -> Path:
    (path,) = folder.glob("airsweeper-db-*.dump")
    assert path.read_bytes() == b"fixture"
    assert path.stat().st_mode & 0o077 == 0
    return path


def test_retention_keeps_the_new_commit_and_never_prunes_untracked_files(job):
    folder, _, args = job
    _run(args)
    retired = _opened_backup(folder)
    unrelated = folder / "notes.zip"
    unrelated.write_bytes(b"notes")
    # Even a private, listable archive with the job's exact naming convention
    # is not eligible for removal if the job never published it.
    lookalike = folder / "airsweeper-db-20000101T000000000000Z.dump"
    lookalike.write_bytes(retired.read_bytes())
    lookalike.chmod(0o600)
    _run(args)
    assert not retired.exists()
    (current,) = set(folder.glob("*.dump")) - {lookalike}
    assert current.read_bytes() == b"fixture"
    assert lookalike.read_bytes() == b"fixture"
    assert unrelated.read_bytes() == b"notes"


@pytest.mark.parametrize(
    ("client", "stage"),
    [("pg_dump", "pg_dump failed"), ("pg_restore", "pg_restore could not list")],
)
def test_client_failure_leaves_the_last_good_archive_and_hides_diagnostics(job, client, stage):
    folder, tools, args = job
    _run(args)
    good = _opened_backup(folder)
    partial = "os.write(1, b'partial'); " if client == "pg_dump" else ""
    _client(
        tools / client, f"import os, sys; {partial}print({_SECRET!r}, file=sys.stderr); sys.exit(1)"
    )
    assert stage in _run(args, ok=False).stderr
    assert _opened_backup(folder) == good
    assert not list(folder.glob("*.partial"))


def test_disk_full_before_publish_leaves_the_last_good_archive(job, monkeypatch, capsys):
    folder, _, args = job
    _run(args)
    good = _opened_backup(folder)

    def no_space(_fd):
        raise OSError(errno.ENOSPC, "invented disk is full")

    monkeypatch.setattr(os, "fsync", no_space)
    assert backup.main(args) == 1
    assert "free space" in capsys.readouterr().err
    assert _opened_backup(folder) == good
    assert not list(folder.glob("*.partial"))


def test_sigterm_during_dump_keeps_the_last_good_archive(job):
    folder, tools, args = job
    _run(args)
    good = _opened_backup(folder)
    started = tools / "started"
    _client(
        tools / "pg_dump",
        f"import os, time; os.write(1, b'partial'); open({str(started)!r}, 'w').close(); time.sleep(20)",
    )
    with subprocess.Popen(
        [*_CLI, *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True
    ) as run:
        try:
            deadline = time.monotonic() + 10
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert started.exists()
            run.send_signal(signal.SIGTERM)
            _, stderr = run.communicate(timeout=5)
            assert run.returncode == 1
            assert b"database backup interrupted" in stderr
        finally:
            with suppress(ProcessLookupError):
                os.killpg(run.pid, signal.SIGKILL)
            run.wait(timeout=5)
    assert _opened_backup(folder) == good
    assert not list(folder.glob("*.partial"))


def test_telemetry_reports_last_good_on_failure_without_client_output(job, monkeypatch):
    folder, tools, args = job
    monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_on")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "service.instance.id=fixture")
    with receiving(monkeypatch) as seen:
        _run(args)
        good = _opened_backup(folder)
        _, _, metrics = signals(seen)
        success = {m.name: m for m in metrics if m.name.startswith("radio.backup.")}
        seen.clear()
        _client(tools / "pg_dump", f"import sys; print({_SECRET!r}, file=sys.stderr); sys.exit(1)")
        _run(args, ok=False)
        _, _, metrics = signals(seen)
        failed = {m.name: m for m in metrics if m.name.startswith("radio.backup.")}
        assert all(_SECRET.encode() not in body for _, body in seen)
    for readings, failures in ((success, 0), (failed, 1)):
        assert readings["radio.backup.size"].gauge.data_points[0].as_int == good.stat().st_size
        assert readings["radio.backup.duration"].gauge.data_points[0].as_double > 0
        assert readings["radio.backup.failures"].gauge.data_points[0].as_int == failures
    stamp = "radio.backup.last_success"
    assert success[stamp].gauge.data_points[0].as_double > 0
    assert (
        failed[stamp].gauge.data_points[0].as_double
        == success[stamp].gauge.data_points[0].as_double
    )
