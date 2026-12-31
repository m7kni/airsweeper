"""Compare offline reader counts without publishing any recording or decoder details."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from airsweeper.sigmf import Meta

METRICS = (
    "frames_passing",
    "window_frames",
    "checked_messages",
    "without_check",
    "calls",
    "call_seconds",
)


def _numbers(values: object) -> dict[str, int | float]:
    if not isinstance(values, dict) or values.keys() - set(METRICS):
        raise ValueError
    for key, value in values.items():
        if type(value) is int and 0 <= value <= 2**63 - 1:
            continue
        if (
            key != "call_seconds"
            or type(value) is not float
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError
    return values


@dataclass(frozen=True)
class Item:
    reader: str
    recording: Path
    engine: str
    hz: int | None
    width: int | None
    admission: str | None
    expected: dict[str, int | float]
    tolerance: dict[str, int | float]

    @classmethod
    def parse(cls, row: object) -> Item:
        if not isinstance(row, dict) or row.keys() - {
            "reader",
            "recording",
            "engine",
            "hz",
            "width_hz",
            "admission",
            "expected",
            "tolerance",
        }:
            raise ValueError
        reader, name = row.get("reader"), row.get("recording")
        if (
            not isinstance(reader, str)
            or not reader
            or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for c in reader)
            or reader.startswith("-")
            or not isinstance(name, str)
        ):
            raise ValueError
        recording = Path(name)
        if recording.is_absolute() or ".." in recording.parts or recording.suffix != ".sigmf-meta":
            raise ValueError
        default = {"mode-s": "survey", "tetra-bsch": "listen"}.get(reader, "harvest")
        engine = row.get("engine", default)
        hz, width = row.get("hz"), row.get("width_hz")
        admission = row.get("admission")
        if admission is not None and (
            engine != "harvest" or not isinstance(admission, str) or ":" in admission
        ):
            raise ValueError
        if engine == "harvest":
            if type(hz) is not int or not 0 < hz <= 2**63 - 1:
                raise ValueError
            if type(width) is not int or not 0 < width <= 2**63 - 1:
                raise ValueError
        elif engine == "listen":
            if type(hz) is not int or not 0 < hz <= 2**63 - 1 or width is not None:
                raise ValueError
        elif engine != "survey" or reader != "mode-s" or hz is not None or width is not None:
            raise ValueError
        expected = _numbers(row.get("expected"))
        tolerance = _numbers(row.get("tolerance", {}))
        if not expected or tolerance.keys() - expected.keys():
            raise ValueError
        return cls(reader, recording, engine, hz, width, admission, expected, tolerance)


def _open(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _counts(path: Path, engine: str) -> dict[str, int | float] | None:
    # Keep the retained-row and window counts separate. A window's frame total
    # is not the number of distinct messages that survived storage.
    with closing(_open(path)) as db:
        frames = 0
        if engine == "harvest":
            if (
                db.execute("select state from work").fetchall() != [("done",)]
                or not db.execute("select 1 from result limit 1").fetchone()
            ):
                return None
            (frames,) = db.execute(
                "select coalesce(sum(frames),0) from result where state='found'"
            ).fetchone()
        elif not db.execute("select 1 from listen_inputs limit 1").fetchone():
            return None
        calls, seconds = db.execute(
            "select count(*),coalesce(sum(seconds),0) from calls"
        ).fetchone()
        passing, checked, unchecked = db.execute("""select count(case when passed=1 then 1 end),
            count(passed), count(case when passed is not 1 and protocol!='unknown' then 1 end)
            from messages""").fetchone()
        (observations,) = db.execute(
            "select count(*) from observations where protocol!='unknown'"
        ).fetchone()
    return {
        "frames_passing": passing,
        "window_frames": frames,
        "checked_messages": checked,
        "without_check": unchecked + observations,
        "calls": calls,
        "call_seconds": round(seconds, 1),
    }


@contextmanager
def _survey_samples(data: Path, meta: Meta) -> Generator[Path]:
    """Give the survey reader random access to a checked, unindexed zstd cut."""
    from airsweeper.sigmf import RecordingError, sequential_blocks

    if meta.frames or (data.suffix != ".zst" and not meta.file.endswith(".zst")):
        yield data
        return
    if not meta.samples:
        raise RecordingError("unindexed survey requires a declared sample count")
    with tempfile.TemporaryDirectory(prefix="survey-", dir=Path.cwd()) as folder:
        work = Path(folder)
        if data.suffix != ".zst":
            # Keep the verified target but preserve the declared compression suffix.
            alias = work / "source.zst"
            alias.symlink_to(data)
            data = alias
        staged = work / "samples.sigmf-data"
        remaining = meta.samples * meta.sample_bytes
        with staged.open("xb") as out:

            def write(chunk: bytes) -> None:
                nonlocal remaining
                remaining -= len(chunk)
                if remaining < 0:
                    raise RecordingError("sample count does not match metadata")
                out.write(chunk)

            # Preserve the stored values, and exhaust the stream to check its footer and length.
            source = replace(meta, file=data.name)
            for _ in sequential_blocks(data.parent, source, min(meta.samples, 1 << 16), write):
                pass
        yield staged


def _survey(data: Path, meta: Meta):
    from airsweeper.examine import Examiner
    from airsweeper.model import Certainty
    from airsweeper.sigmf import Reader
    from airsweeper.slicing import MODE_S
    from airsweeper.taxonomy import load

    if not MODE_S.fits(meta.centre_hz, meta.usable_hz or round(meta.rate_hz * 0.8), meta.rate_hz):
        return None
    with (
        _survey_samples(data, meta) as samples,
        Reader(samples.parent, replace(meta, file=samples.name)) as reader,
    ):
        result = Examiner(
            reader, only=("modes",), taxonomy=load().uncapped(), store_content_for=()
        ).run()
    if result.errors:
        raise ValueError
    counts = dict.fromkeys(METRICS, 0)
    # The detector always reports the total as Mode S. Its optional ADS-B
    # finding carries the same total, not a second set of frames.
    counts["frames_passing"] = sum(
        int(evidence.facts["frames"])
        for observation in result.observations
        for finding in observation.findings
        if (evidence := finding.evidence)
        and evidence.type == "mode-s"
        and evidence.certainty == Certainty.DECODED
    )
    return counts


def _confined_file(root: Path, path: Path) -> Path:
    path = path.resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError
    return path


def _decode(root: Path, item: Item) -> dict[str, int | float] | None:
    from airsweeper import cli, sigmf

    path = _confined_file(root, root / item.recording)
    if path.suffix != ".sigmf-meta":
        raise ValueError
    if item.engine == "listen":
        from airsweeper.listen.recordings import sample_path

        # Check the same dataset listen will open, without interpreting its captures.
        info = json.loads(path.read_text("utf-8"))["global"]
        _confined_file(root, sample_path(path, info))
    else:
        meta = sigmf.read_meta(path, sequential=True, allow_missing_data=True)
        data = _confined_file(root, path.parent / meta.file)
        if item.engine == "survey":
            return _survey(data, meta)
    out = Path.cwd() / "out"
    if item.engine == "harvest":
        db = out / "harvest.db"
        channel = f"{item.hz}:{item.width}:{item.reader}"
        if item.admission is not None:
            channel += ":" + item.admission
        args = [
            "harvest",
            "--data",
            str(out),
            "--retain",
            "--channel",
            channel,
            str(path),
        ]
    else:
        assert item.hz is not None
        db = out / "listen.db"
        mhz, hz = divmod(item.hz, 1_000_000)
        args = [
            "listen",
            f"{mhz}.{hz:06}",
            "--mode",
            item.reader,
            "--in",
            str(path),
            "--data",
            str(out),
            "--out",
            str(out),
            "--database",
            str(db),
            "--save-data",
        ]
    if cli.main(args) != 0:
        raise ValueError
    return _counts(db, item.engine)


def _worker() -> int:
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    root, row = json.loads(Path("item.json").read_text("utf-8"))
    try:
        counts = _decode(Path(root), Item.parse(row))
    except FileNotFoundError:
        return 3  # missing input, not a decoded count of zero
    if counts is None:
        return 3  # no covered work
    Path("counts.json").write_text(json.dumps(_numbers(counts), allow_nan=False), "utf-8")
    return 0


def _stop(child: subprocess.Popen) -> None:
    # Give the CLI a chance to close its own worker pools before killing the group.
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGINT)
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def _run(root: Path, row: object, timeout: int, stop: threading.Event):
    """Confine all decoder output, including native writes and child tracebacks."""
    try:
        item = Item.parse(row)
    except ValueError, TypeError:
        return "invalid", None, None
    try:
        with tempfile.TemporaryDirectory(prefix="airsweeper-counts-") as folder:
            work = Path(folder)
            (work / "item.json").write_text(json.dumps([str(root), row]), "utf-8")
            env = dict(os.environ, OTEL_SDK_DISABLED="true", HOME=folder, TMPDIR=folder)
            env.pop("AIRSWEEPER_DMR_KEYRING", None)
            env.pop("_AIRSWEEPER_PARENT", None)
            env.setdefault("OPENBLAS_NUM_THREADS", "1")
            with subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "from airsweeper.corpus import _worker; raise SystemExit(_worker())",
                ],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as child:
                deadline = time.monotonic() + timeout
                try:
                    while not stop.is_set() and (remaining := deadline - time.monotonic()) > 0:
                        try:
                            code = child.wait(timeout=min(remaining, 0.25))
                        except subprocess.TimeoutExpired:
                            continue
                        break
                    else:
                        return "timeout", item, None
                finally:
                    if child.returncode is None:
                        _stop(child)
            if code == 3:
                return "missing", item, None
            if code != 0:
                return "failed", item, None
            counts = _numbers(json.loads((work / "counts.json").read_text("utf-8")))
            if counts.keys() != set(METRICS):
                return "failed", item, None
            return "read", item, counts
    except OSError, ValueError, RecursionError:
        return "failed", item, None


def _matches(item: Item, counts: dict[str, int | float]) -> bool:
    # Decimal arithmetic keeps an exact boundary such as 3.2 +/- 0.3 inclusive.
    return all(
        abs(Decimal(str(counts[key])) - Decimal(str(expected)))
        <= Decimal(str(item.tolerance.get(key, 0)))
        for key, expected in item.expected.items()
    )


def _report(number, status, item: Item | None = None, counts=None):
    details = (
        ""
        if item is None or counts is None
        else "".join(
            f" {key}={counts[key]}/{item.expected[key]}" for key in METRICS if key in item.expected
        )
    )
    print(f"{number} {status}{details}")


def _compare(args, root: Path, rows: list) -> int:
    selected = [
        (i, row)
        for i, row in enumerate(rows, 1)
        if not args.reader
        or not isinstance(row, dict)
        or not isinstance(row.get("reader"), str)
        or row["reader"] in args.reader
    ]
    stop = threading.Event()
    passed = 0
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        pending = [pool.submit(_run, root, row, args.timeout, stop) for _, row in selected]
        try:
            for (number, _), future in zip(selected, pending, strict=True):
                status, item, counts = future.result()
                if item is not None and counts is not None:
                    status = "ok" if _matches(item, counts) else "different"
                passed += status == "ok"
                _report(number, status, item, counts)
        finally:
            stop.set()
            for future in pending:
                future.cancel()
    failed = len(selected) - passed
    print(f"{len(selected)} checked, {passed} ok, {failed} failed")
    return int(not selected or failed != 0)


def _replace(path: Path, original: str, doc: dict) -> None:
    # A check or a failed update never modifies the manifest. Do not truncate
    # the old file before the new expected values and reason are both ready.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as out:
        draft = Path(out.name)
        try:
            json.dump(doc, out, indent=2, ensure_ascii=True, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
            out.close()
            # Serialize the compare-and-replace with other updates without leaving a sidecar.
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if path.is_symlink() or path.read_text("utf-8") != original:
                    raise ValueError
                draft.replace(path)
            finally:
                os.close(fd)
        finally:
            draft.unlink(missing_ok=True)


def _update(args, root: Path, original: str, doc: dict) -> int:
    number = args.item
    if not 1 <= number <= len(doc["items"]) or not args.reason.strip():
        print("invalid update", file=sys.stderr)
        return 2
    row = doc["items"][number - 1]
    status, item, counts = _run(root, row, args.timeout, threading.Event())
    if item is None or counts is None:
        _report(number, status)
        return 1
    expected = {key: counts[key] for key in item.expected}
    changed = expected != item.expected
    if changed:
        row["expected"] = expected
        doc.setdefault("updates", []).append(
            {
                "item": number,
                "before": item.expected,
                "after": expected,
                "reason": args.reason,
            }
        )
        _replace(args.manifest, original, doc)
    _report(number, "updated" if changed else "ok", item, counts)
    return 0


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Argparse errors can quote arbitrary input values, even with a fixed prog.
        self.exit(2, "invalid arguments; see help\n")


def main(argv: list[str] | None = None) -> int:
    """Check a private corpus, or explicitly replace one baseline and record why."""
    parser = _Parser(prog="python -m airsweeper.corpus", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    check = commands.add_parser("check", help="compare counts without changing the manifest")
    update = commands.add_parser("update", help="replace one item's counts and record a reason")
    for command in (check, update):
        command.add_argument("root", type=Path, help="folder containing the recordings")
        command.add_argument("manifest", type=Path, help="private JSON manifest")
        command.add_argument("--timeout", type=int, default=240, help="seconds per item")
    check.add_argument("--jobs", type=int, default=1, help="parallel items (1 to 64)")
    check.add_argument(
        "--reader", action="append", help="exact reader name; repeat to include more"
    )
    update.add_argument("item", type=int, help="one-based item number from the report")
    update.add_argument("--reason", required=True, help="private reason for changing the baseline")
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 3600 or (args.action == "check" and not 1 <= args.jobs <= 64):
        parser.error("out of range")
    try:
        root = args.root.resolve(strict=True)
        original = args.manifest.read_text("utf-8")
        doc = json.loads(original)
        if (
            not root.is_dir()
            or not isinstance(doc, dict)
            or doc.keys() - {"version", "items", "updates"}
            or type(doc.get("version")) is not int
            or doc["version"] != 1
            or not isinstance(doc.get("items"), list)
            or not isinstance(doc.get("updates", []), list)
        ):
            raise ValueError
    except OSError, ValueError, RuntimeError:
        print("invalid corpus or manifest", file=sys.stderr)
        return 2
    try:
        if args.action == "check":
            return _compare(args, root, doc["items"])
        return _update(args, root, original, doc)
    except OSError, ValueError, RuntimeError:
        print("corpus operation failed", file=sys.stderr)
        return 2


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        sys.exit(130)
