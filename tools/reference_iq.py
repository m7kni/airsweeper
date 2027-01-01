"""Check aggregate reader invariants on private golden IQ slices. Never print received fields.

Run `just reference-iq PATH` with a private TOML manifest outside the checkout.
Only use files you have permission to fetch and keep. Verify source terms and
pins independently. Do not commit the manifest, cache or recordings.

Legacy [[sample]] rows name a raw GitHub URL for merbanan/rtl_433_tests at a
full commit (tests/<group>/<name>.cu8), sha256 (lowercase hex), licence,
reader (sensor-rtl433 or telemetry-crc8), rate (samples per second) and
expected (positive event count).

Local [[sample]] rows use path (relative to the manifest folder, outside the
checkout), sha256 (the sample file digest), reader and at least one aggregate
invariant: expected_types, min_checked, min_measured, certainty, fields,
calls or audio. Optional keys are engine (detector, listen or harvest),
licence, rate, hz, width_hz and expected (legacy listen_sensors event count).
Cache entries live under ~/.local/share/airsweeper-reference/<manifest SHA256>/<sample SHA256>.

Use `python -m tools.reference_iq extract` to write private narrowband SigMF
slices and a matching manifest entry outside the checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from contextlib import closing, suppress
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from airsweeper import listen_sensors
from airsweeper.live.dsp import samples
from airsweeper.sigmf import RecordingError

ROOT = Path(__file__).resolve().parents[1]
HOST = "raw.githubusercontent.com"
SOURCE = re.compile(
    rf"https://{re.escape(HOST)}/merbanan/rtl_433_tests/[a-f0-9]{{40}}/tests/"
    r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+\.cu8"
)
LIMIT = 1_000_000
ENGINES = ("detector", "listen", "harvest")
CERTAINTY = {"unknown": 0, "likely": 1, "measured": 2, "decoded": 3}
LOCAL_SUFFIXES = (".sigmf-meta", ".sigmf-data", ".sigmf-data.zst", ".cu8")
NAME = re.compile(r"[a-zA-Z0-9_.-]{1,80}")
KEY = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,79}")
LEGACY_KEYS = {"url", "sha256", "licence", "reader", "rate", "expected"}
LOCAL_KEYS = {
    "path",
    "sha256",
    "licence",
    "reader",
    "engine",
    "rate",
    "hz",
    "width_hz",
    "expected",
    "expected_types",
    "min_checked",
    "min_measured",
    "certainty",
    "fields",
    "calls",
    "audio",
}
INVARIANTS = {
    "expected_types",
    "min_checked",
    "min_measured",
    "certainty",
    "fields",
    "calls",
    "audio",
}


@cache
def _registries() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    from airsweeper.cli import _LISTEN_MODE_GROUPS
    from airsweeper.detectors import detectors
    from airsweeper.harvest.decode import EXTRA, registry

    detector_names = frozenset(detector.name for detector in detectors())
    listen_names = frozenset(mode for modes in _LISTEN_MODE_GROUPS.values() for mode in modes)
    harvest_names = frozenset(set(registry()) | set(EXTRA))
    return detector_names, listen_names, harvest_names


def _engine_for(reader: str, engine: str | None, suffix: str) -> str | None:
    detector_names, listen_names, harvest_names = _registries()
    if engine is not None:
        if engine not in ENGINES:
            return None
        names = {
            "detector": detector_names,
            "listen": listen_names,
            "harvest": harvest_names,
        }[engine]
        return engine if reader in names else None
    if suffix == ".cu8":
        return "sensor" if reader in listen_sensors.MODES else None
    if reader in detector_names and reader not in harvest_names:
        return "detector"
    if reader in harvest_names:
        return "harvest"
    if reader in listen_names:
        return "listen"
    if reader in detector_names:
        return "detector"
    return None


def _suffix(path: Path) -> str:
    return ".sigmf-data.zst" if path.name.endswith(".sigmf-data.zst") else path.suffix


def _local_path(base_dir: Path, name: object) -> Path:
    if not isinstance(name, str) or not name:
        raise ValueError
    path = Path(name)
    if _suffix(path) not in LOCAL_SUFFIXES:
        raise ValueError
    resolved = (
        path.resolve(strict=False)
        if path.is_absolute()
        else (base_dir / path).resolve(strict=False)
    )
    if resolved.is_relative_to(ROOT):
        raise ValueError
    return resolved


def _int(value: object, *, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _string_list(value: object, pattern: re.Pattern[str]) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError
    if any(not isinstance(item, str) or not pattern.fullmatch(item) for item in value):
        raise ValueError
    if len(set(value)) != len(value):
        raise ValueError
    return value


def _row(raw: object, base_dir: Path) -> dict:
    if not isinstance(raw, dict):
        raise TypeError
    if "url" in raw:
        if (
            raw.keys() != LEGACY_KEYS
            or not isinstance(raw["url"], str)
            or not SOURCE.fullmatch(raw["url"])
            or not isinstance(raw["sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", raw["sha256"])
            or not isinstance(raw["licence"], str)
            or not raw["licence"].strip()
            or raw["reader"] not in ("sensor-rtl433", "telemetry-crc8")
            or not _int(raw["rate"], low=250_000, high=2_400_000)
            or not _int(raw["expected"], low=1, high=2**31 - 1)
        ):
            raise ValueError
        return {**raw, "_kind": "remote"}
    if "path" not in raw or raw.keys() - LOCAL_KEYS:
        raise ValueError
    path = _local_path(base_dir, raw.get("path"))
    if (
        not isinstance(raw.get("sha256"), str)
        or not re.fullmatch("[a-f0-9]{64}", raw["sha256"])
        or not isinstance(raw.get("reader"), str)
        or not NAME.fullmatch(raw["reader"])
    ):
        raise ValueError
    if "licence" in raw and (not isinstance(raw["licence"], str) or not raw["licence"].strip()):
        raise ValueError
    if "rate" in raw and not _int(raw["rate"], low=1, high=1_000_000_000):
        raise ValueError
    if _suffix(path) == ".cu8" and not _int(raw.get("rate"), low=250_000, high=2_400_000):
        raise ValueError
    if "hz" in raw and not _int(raw["hz"], low=1, high=2**63 - 1):
        raise ValueError
    if "width_hz" in raw and not _int(raw["width_hz"], low=1, high=2**63 - 1):
        raise ValueError
    engine = raw.get("engine")
    if engine is not None and not isinstance(engine, str):
        raise ValueError
    suffix = _suffix(path)
    if "expected" in raw:
        if (
            suffix == ".sigmf-data"
            or suffix == ".sigmf-data.zst"
            or not _int(raw["expected"], low=1, high=2**31 - 1)
            or raw["reader"] not in listen_sensors.MODES
            or raw.keys() & INVARIANTS
        ):
            raise ValueError
        return {**raw, "_kind": "local-sensor", "_path": path, "_engine": "sensor"}
    kind = _engine_for(raw["reader"], engine, suffix)
    if kind in (None, "sensor"):
        raise ValueError
    if kind == "harvest" and "width_hz" not in raw:
        raise ValueError
    if kind == "listen" and "width_hz" in raw:
        raise ValueError
    if not raw.keys() & INVARIANTS:
        raise ValueError
    if "expected_types" in raw:
        _string_list(raw["expected_types"], NAME)
    for key in ("min_checked", "min_measured"):
        if key in raw and not _int(raw[key], low=0, high=2**31 - 1):
            raise ValueError
    if "certainty" in raw and raw["certainty"] not in CERTAINTY:
        raise ValueError
    if "fields" in raw:
        _string_list(raw["fields"], KEY)
    for key in ("calls", "audio"):
        if key in raw and type(raw[key]) is not bool:
            raise ValueError
    return {
        **raw,
        "_kind": "local",
        "_path": path,
        "_engine": kind if engine is not None else _engine_for(raw["reader"], None, suffix),
    }


def entries(raw: bytes, base_dir: Path | None = None) -> list[dict]:
    """Validate the whole list before allowing any request or file access."""
    manifest = tomllib.loads(raw.decode())
    rows = manifest.get("sample")
    if manifest.keys() != {"sample"} or not isinstance(rows, list) or not rows:
        raise ValueError
    folder = (base_dir or Path.cwd()).resolve()
    if folder.is_relative_to(ROOT):
        raise ValueError
    seen = set()
    checked = []
    for row in rows:
        item = _row(row, folder)
        if item["_kind"] == "remote":
            key = ("remote", item["sha256"], item["reader"])
        else:
            key = (
                "local",
                item["sha256"],
                item["reader"],
                item["_engine"],
                item.get("hz"),
                item.get("width_hz"),
                item.get("rate"),
            )
        if key in seen:
            raise ValueError
        seen.add(key)
        checked.append(item)
    return checked


def download(url: str) -> bytes:
    """Fetch a bounded response from a validated source."""
    # A fixed host, no credentials, redirects or automatic decompression.
    with closing(http.client.HTTPSConnection(HOST, timeout=20)) as connection:
        connection.request("GET", url.removeprefix(f"https://{HOST}"))
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError
            return response.read(LIMIT + 1)


def verified(row: dict, folder: Path) -> bytes:
    """Check the same bounded bytes on a cache hit as on a download."""
    path = folder / row["sha256"]
    try:
        info = path.lstat()
    except FileNotFoundError:
        data = download(row["url"])
        cold = True
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
        cold = False
    if (
        not data
        or len(data) > LIMIT
        or len(data) % 2
        or hashlib.sha256(data).hexdigest() != row["sha256"]
    ):
        raise ValueError
    if cold:
        fd, name = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    return data


@dataclass(frozen=True)
class Local:
    path: Path
    meta: Path | None
    data: Path


def _regular(path: Path) -> None:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or path.resolve().is_relative_to(ROOT):
        raise ValueError


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def local_files(row: dict) -> Local:
    """Resolve a local slice and check its sample digest before reading it."""
    from airsweeper.sigmf import read_meta

    path = row["_path"]
    _regular(path)
    suffix = _suffix(path)
    if suffix == ".cu8":
        if _digest(path) != row["sha256"]:
            raise ValueError
        return Local(path, None, path)
    if suffix == ".sigmf-meta":
        meta_path = path
        data_path = path
    else:
        name = path.name.removesuffix(".sigmf-data.zst").removesuffix(".sigmf-data")
        meta_path = path.with_name(name + ".sigmf-meta")
        if not meta_path.exists():
            raise ValueError
        data_path = path
    _regular(meta_path)
    meta = read_meta(meta_path, sequential=True, allow_missing_data=True)
    if row.get("_engine") == "listen":
        from airsweeper.listen.recordings import sample_path

        document = json.loads(meta_path.read_text("utf-8"))
        info = document.get("global")
        if not isinstance(info, dict):
            raise ValueError
        resolved = sample_path(meta_path, info).resolve(strict=True)
    else:
        resolved = (meta_path.parent / meta.file).resolve(strict=True)
    if suffix != ".sigmf-meta" and resolved != data_path.resolve():
        raise ValueError
    if resolved.parent != meta_path.parent.resolve() or not resolved.is_file():
        raise ValueError
    _regular(resolved)
    if _digest(resolved) != row["sha256"]:
        raise ValueError
    return Local(resolved, meta_path, resolved)


def source(operator: Path) -> tuple[list[dict], Path | None]:
    """Keep private manifests and the cache outside the checkout."""
    if not stat.S_ISREG(operator.lstat().st_mode) or operator.resolve(strict=True).is_relative_to(
        ROOT
    ):
        raise ValueError
    raw = operator.read_bytes()
    rows = entries(raw, operator.parent)
    parent = (Path.home() / ".local/share/airsweeper-reference").resolve()
    if parent.is_relative_to(ROOT):
        raise ValueError
    if not any(row["_kind"] == "remote" for row in rows):
        return rows, None
    cache = parent / hashlib.sha256(raw).hexdigest()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise ValueError
    return rows, cache


def _safe_name(value: object) -> bool:
    return isinstance(value, str) and bool(NAME.fullmatch(value))


def _field_keys(raw: object) -> set[str]:
    try:
        document = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError, TypeError:
        return set()
    if not isinstance(document, dict):
        return set()
    keys = set(document)
    for name in ("decoded", "facts"):
        nested = document.get(name)
        if isinstance(nested, dict):
            keys.update(nested)
    return {key for key in keys if isinstance(key, str) and KEY.fullmatch(key)}


def _certainty(document: dict, passed: object = None) -> int:
    for source in (document, document.get("decoded"), document.get("facts")):
        if isinstance(source, dict):
            value = source.get("certainty")
            if isinstance(value, str) and value.lower() in CERTAINTY:
                return CERTAINTY[value.lower()]
    if passed == 1:
        return CERTAINTY["decoded"]
    if passed == 0:
        return CERTAINTY["likely"]
    return CERTAINTY["measured"]


def _collect(records: list[tuple[str, int, set[str]]], calls: int, audio: int) -> dict:
    types: set[str] = set()
    fields: set[str] = set()
    certainty: dict[str, int] = {}
    checked = measured = 0
    for protocol, rank, keys in records:
        if not _safe_name(protocol):
            continue
        types.add(protocol)
        fields.update(keys)
        certainty[protocol] = max(certainty.get(protocol, 0), rank)
        checked += rank >= CERTAINTY["decoded"]
        measured += rank >= CERTAINTY["measured"]
    return {
        "types": sorted(types),
        "fields": sorted(fields),
        "certainty_by_type": certainty,
        "checked": checked,
        "measured": measured,
        "calls": calls,
        "audio": audio,
    }


def _detector(spec: dict) -> dict:
    from airsweeper.detectors import detectors, missing_programs
    from airsweeper.examine import Examiner
    from airsweeper.sigmf import Reader, read_meta

    name = spec["reader"]
    detector = next((item for item in detectors() if item.name == name), None)
    if detector is None or missing_programs(detector):
        raise ValueError
    meta_path = Path(spec["meta"])
    meta = read_meta(meta_path)
    records: list[tuple[str, int, set[str]]] = []
    with Reader(meta_path.parent, meta) as reader:
        result = Examiner(reader, only=(name,), store_content_for=()).run()
    if result.errors:
        raise ValueError
    for observation in result.observations:
        for finding in observation.findings:
            evidence = finding.evidence
            if evidence is None:
                continue
            keys = {key for key in evidence.facts if KEY.fullmatch(key)}
            records.append((evidence.type, int(evidence.certainty), keys))
    return _collect(records, 0, 0)


def _database(path: Path, engine: str) -> tuple[list[tuple[str, int, set[str]]], int, int]:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if engine == "harvest":
            if (
                db.execute("select state from work").fetchall() != [("done",)]
                or not db.execute("select 1 from result limit 1").fetchone()
            ):
                raise ValueError
        elif not db.execute("select 1 from listen_inputs limit 1").fetchone():
            raise ValueError
        records: list[tuple[str, int, set[str]]] = []
        for protocol, passed, fields in db.execute("select protocol, passed, fields from messages"):
            try:
                document = json.loads(fields)
            except ValueError, TypeError:
                document = {}
            if not isinstance(document, dict):
                document = {}
            records.append((protocol, _certainty(document, passed), _field_keys(document)))
        for protocol, fields in db.execute("select protocol, fields from observations"):
            try:
                document = json.loads(fields)
            except ValueError, TypeError:
                document = {}
            if not isinstance(document, dict):
                document = {}
            records.append((protocol, _certainty(document), _field_keys(document)))
        calls = audio = 0
        for protocol, status, mp3, fields in db.execute(
            "select protocol, status, mp3, fields from calls"
        ):
            if status == "failed":
                continue
            try:
                document = json.loads(fields)
            except ValueError, TypeError:
                document = {}
            if not isinstance(document, dict):
                document = {}
            calls += 1
            if isinstance(mp3, str) and mp3.strip():
                audio += 1
            records.append((protocol, _certainty(document), _field_keys(document)))
        return records, calls, audio


def _command(spec: dict) -> dict:
    from airsweeper import cli
    from airsweeper.sigmf import read_meta

    engine, reader = spec["engine"], spec["reader"]
    meta_path = Path(spec["meta"])
    if engine == "listen":
        meta = read_meta(meta_path, sequential=True, allow_missing_data=True)
    else:
        meta = read_meta(meta_path)
    hz = meta.centre_hz if spec.get("hz") is None else spec["hz"]
    out = Path.cwd() / "out"
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    if engine == "harvest":
        width = spec.get("width_hz")
        if width is None:
            raise ValueError
        args = [
            "harvest",
            "--data",
            str(out),
            "--retain",
            "--channel",
            f"{hz}:{width}:{reader}",
            str(meta_path),
        ]
        database = out / "harvest.db"
    else:
        mhz, remainder = divmod(hz, 1_000_000)
        args = [
            "listen",
            f"{mhz}.{remainder:06d}",
            "--mode",
            reader,
            "--in",
            str(meta_path),
            "--data",
            str(out),
            "--out",
            str(out),
            "--database",
            str(out / "listen.db"),
            "--save-data",
        ]
        database = out / "listen.db"
    if cli.main(args) != 0:
        raise ValueError
    records, calls, audio = _database(database, engine)
    return _collect(records, calls, audio)


def _execute(spec: dict) -> dict:
    engine = spec["engine"]
    if engine == "detector":
        return _detector(spec)
    return _command(spec)


def _worker() -> int:
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    try:
        spec = json.loads(Path("item.json").read_text("utf-8"))
        result = _execute(spec)
    except BaseException:  # noqa: BLE001 - no private exception text crosses the boundary
        return 1
    try:
        Path("result.json").write_text(
            json.dumps(result, ensure_ascii=True, allow_nan=False), "utf-8"
        )
    except OSError, ValueError, TypeError:
        return 1
    return 0


def _kill_group(child: subprocess.Popen) -> None:
    with suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGINT)
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def _run_worker(spec: dict, timeout: float = 240.0) -> dict | None:
    """Confine decoder output, including native writes and child tracebacks."""
    try:
        with tempfile.TemporaryDirectory(prefix="airsweeper-reference-") as folder:
            work = Path(folder)
            (work / "item.json").write_text(json.dumps(spec), "utf-8")
            env = dict(os.environ, OTEL_SDK_DISABLED="true", HOME=folder, TMPDIR=folder)
            env.pop("AIRSWEEPER_DMR_KEYRING", None)
            env.pop("_AIRSWEEPER_PARENT", None)
            env.setdefault("OPENBLAS_NUM_THREADS", "1")
            bootstrap = (
                f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                "from tools.reference_iq import _worker; raise SystemExit(_worker())"
            )
            with subprocess.Popen(
                [sys.executable, "-I", "-c", bootstrap],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            ) as child:
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        _kill_group(child)
                        return None
                    try:
                        child.wait(timeout=min(remaining, 0.25))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            if child.returncode != 0:
                return None
            result = json.loads((work / "result.json").read_text("utf-8"))
            if (
                not isinstance(result, dict)
                or result.keys()
                != {
                    "types",
                    "fields",
                    "certainty_by_type",
                    "checked",
                    "measured",
                    "calls",
                    "audio",
                }
                or not isinstance(result["types"], list)
                or not isinstance(result["fields"], list)
                or not isinstance(result["certainty_by_type"], dict)
                or any(
                    type(result[key]) is not int or result[key] < 0
                    for key in ("checked", "measured", "calls", "audio")
                )
            ):
                return None
            return result
    except OSError, ValueError, TypeError, json.JSONDecodeError:
        return None


def _matches(row: dict, result: dict) -> bool:
    if "expected_types" in row and any(
        name not in result["types"] for name in row["expected_types"]
    ):
        return False
    if result["checked"] < row.get("min_checked", 0):
        return False
    if result["measured"] < row.get("min_measured", 0):
        return False
    if "certainty" in row:
        required = CERTAINTY[row["certainty"]]
        by_type = result["certainty_by_type"]
        if row.get("expected_types"):
            if not all(by_type.get(name, 0) >= required for name in row["expected_types"]):
                return False
        elif not any(rank >= required for rank in by_type.values()):
            return False
    if "fields" in row and any(key not in result["fields"] for key in row["fields"]):
        return False
    if "calls" in row and bool(result["calls"]) != row["calls"]:
        return False
    return not ("audio" in row and bool(result["audio"]) != row["audio"])


def _legacy(row: dict, data: bytes | None, iq, rate: int) -> tuple[bool, str]:
    reader = row["reader"]
    events = listen_sensors.read(samples(data, "cu8") if iq is None else iq, rate, reader)
    count = sum(1 for _ in events)
    line = f"{reader} events: {count}, expected {row['expected']}"
    return count == row["expected"], line


def main(operator: Path) -> int:
    """Fail unless every named reader satisfies its aggregate invariants."""
    try:
        rows, folder = source(operator)
    except OSError, ValueError, TypeError:
        print("No approved samples or invalid reference source", file=sys.stderr)
        return 1
    passed = failed = 0
    for number, row in enumerate(rows, 1):
        reader = row["reader"]
        kind = row["_kind"]
        if kind == "remote":
            try:
                data = verified(row, folder)  # type: ignore[arg-type]
            except OSError, ValueError, http.client.HTTPException:
                print(f"Sample {number}: fetch or verification failed", file=sys.stderr)
                failed += 1
                continue
            try:
                ok, detail = _legacy(row, data, None, row["rate"])
            except ValueError, OSError, LookupError, TypeError, RuntimeError, ArithmeticError:
                print(f"Sample {number}: {reader} failed", file=sys.stderr)
                failed += 1
                continue
            print(f"Sample {number}: {detail}")
            if ok:
                passed += 1
            else:
                failed += 1
            continue
        try:
            files = local_files(row)
        except OSError, ValueError, TypeError, KeyError, RecordingError:
            print(f"Sample {number}: verification failed", file=sys.stderr)
            failed += 1
            continue
        if kind == "local-sensor" and files.meta is None:
            try:
                ok, detail = _legacy(row, files.data.read_bytes(), None, row["rate"])
            except ValueError, OSError, LookupError, TypeError, RuntimeError, ArithmeticError:
                print(f"Sample {number}: {reader} failed", file=sys.stderr)
                failed += 1
                continue
            print(f"Sample {number}: {detail}")
            if ok:
                passed += 1
            else:
                failed += 1
            continue
        if kind == "local-sensor":
            from airsweeper.sigmf import Reader, read_meta

            try:
                meta = read_meta(files.meta)
                with Reader(files.meta.parent, meta) as source_reader:
                    iq = source_reader.read(0, meta.samples)
                rate = row.get("rate", meta.rate_hz)
                if rate != meta.rate_hz:
                    raise ValueError
                ok, detail = _legacy(row, None, iq, rate)
            except (
                ValueError,
                OSError,
                LookupError,
                TypeError,
                RuntimeError,
                ArithmeticError,
                KeyError,
                RecordingError,
            ):
                print(f"Sample {number}: {reader} failed", file=sys.stderr)
                failed += 1
                continue
            print(f"Sample {number}: {detail}")
            if ok:
                passed += 1
            else:
                failed += 1
            continue
        spec = {
            "engine": row["_engine"],
            "reader": reader,
            "meta": str(files.meta),
            "data": str(files.data),
            "hz": row.get("hz"),
            "width_hz": row.get("width_hz"),
        }
        result = _run_worker(spec)
        if result is None:
            print(f"Sample {number}: {reader} failed", file=sys.stderr)
            failed += 1
            continue
        if _matches(row, result):
            print(
                f"Sample {number}: {reader} ok checked={result['checked']}"
                f" measured={result['measured']}"
            )
            passed += 1
        else:
            print(
                f"Sample {number}: {reader} failed checked={result['checked']}"
                f" measured={result['measured']}",
                file=sys.stderr,
            )
            failed += 1
    print(f"{len(rows)} checked, {passed} passed, {failed} failed")
    return int(bool(failed))


def _safe_name_arg(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", value):
        raise ValueError
    return value


def _strip_meta(meta):
    from dataclasses import replace

    return replace(
        meta,
        radio="slice",
        start="1970-01-01T00:00:00Z",
        driver="",
        antenna_type="",
        rf_chain=None,
        global_index=None,
        gain=None,
        pass_name="",
        visit=0,
        part=0,
        acq_scale_factor=None,
        attenuation_db=None,
    )


def _extract_slice(
    source_path: Path,
    outdir: Path,
    *,
    frequency: int,
    offset: int,
    duration: float,
    bandwidth: int,
    name: str,
    strip: bool,
    reader: str,
    engine: str | None,
    width_hz: int | None,
    licence: str,
    manifest: Path | None,
) -> tuple[dict, Path]:
    import numpy as np
    from scipy import signal

    from airsweeper.channel import channel_rate
    from airsweeper.sigmf import Reader, read_meta, write_meta

    source_path = source_path.resolve(strict=True)
    if source_path.is_relative_to(ROOT) or not source_path.is_file():
        raise ValueError
    if outdir.resolve(strict=False).is_relative_to(ROOT):
        raise ValueError
    outdir = outdir.resolve(strict=False)
    if not 0 < duration <= 3600:
        raise ValueError
    if type(frequency) is not int or frequency < 0:
        raise ValueError
    if type(offset) is not int or offset < 0:
        raise ValueError
    if type(bandwidth) is not int or bandwidth <= 0:
        raise ValueError
    meta = read_meta(source_path)
    if meta.removed:
        raise ValueError
    if 2 * bandwidth > meta.rate_hz:
        raise ValueError
    if abs(frequency - meta.centre_hz) + bandwidth / 2 > meta.rate_hz / 2:
        raise ValueError
    count = round(duration * meta.rate_hz)
    if count <= 0 or offset + count > meta.samples:
        raise ValueError
    if any(offset < at < offset + count for at, _ in meta.gaps):
        raise ValueError
    outdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    target_data = outdir / f"{name}.sigmf-data.zst"
    target_meta = outdir / f"{name}.sigmf-meta"
    if target_data.exists() or target_meta.exists():
        raise ValueError
    with Reader(source_path.parent, meta) as source_reader:
        iq = source_reader.read(offset, count)
    delta = frequency - meta.centre_hz
    if delta:
        block = 32_768
        start = 0
        while start < iq.size:
            stop = iq.size if iq.size - start < 2 * block else start + block
            part = iq[start:stop]
            turns = (delta / meta.rate_hz) * np.arange(start, start + part.size, dtype=np.float64)
            turns -= np.floor(turns)
            part[:] = part * np.exp(-2j * np.pi * turns).astype(np.complex64)
            start = stop
    if bandwidth < 0.95 * meta.rate_hz:
        taps = signal.firwin(255, bandwidth / 2, fs=meta.rate_hz).astype(np.float32)
        iq = signal.oaconvolve(iq, taps, mode="same").astype(np.complex64)
    out_rate = channel_rate(bandwidth, meta.rate_hz)
    if out_rate != meta.rate_hz:
        divisor = int(np.gcd(round(out_rate), meta.rate_hz))
        iq = signal.resample_poly(iq, round(out_rate) // divisor, meta.rate_hz // divisor)
    iq = iq.astype(np.complex64, copy=False)
    values = iq.view(np.float32)
    raw = np.clip(np.rint(values.astype(np.float64) * 32768.0), -32767, 32767).astype("<i2")
    payload = raw.tobytes()
    sample_bytes = 4 * out_rate
    frames: list[int] = []
    chunks: list[bytes] = []
    for start in range(0, len(payload), sample_bytes):
        frames.append(sum(len(chunk) for chunk in chunks))
        chunks.append(zstd_compress(payload[start : start + sample_bytes]))
    compressed = b"".join(chunks)
    digest = hashlib.sha256(compressed).hexdigest()
    sha512 = hashlib.sha512(compressed).hexdigest()
    fd, temporary = tempfile.mkstemp(dir=outdir, suffix=".tmp")
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(compressed)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target_data)
    finally:
        temp_path.unlink(missing_ok=True)
    from airsweeper.sigmf import Meta

    start = meta.utc_at(offset).isoformat() if offset else meta.start
    out_meta = Meta(
        name=name,
        format="ci16_le",
        rate_hz=out_rate,
        centre_hz=frequency,
        samples=len(raw) // 2,
        start=start,
        file=target_data.name,
        radio=meta.radio,
        usable_hz=bandwidth,
        gain=meta.gain,
        dropped=0,
        pass_name=meta.pass_name,
        visit=meta.visit,
        part=meta.part,
        synthetic=meta.synthetic,
        rf_chain=None,
        global_index=None,
        driver=meta.driver,
        antenna_type=meta.antenna_type,
        acq_scale_factor=meta.acq_scale_factor,
        attenuation_db=meta.attenuation_db,
        scale=1.0,
        scale_reason="",
        full_scale=32768.0,
        frames=tuple(frames),
    )
    if strip:
        out_meta = _strip_meta(out_meta)
    annotations = [
        {
            "core:sample_start": 0,
            "core:sample_count": out_meta.samples,
            **(
                {}
                if strip
                else {
                    "airsweeper:source_first": offset,
                    "airsweeper:source_rate": meta.rate_hz,
                    "airsweeper:source_centre_hz": meta.centre_hz,
                    "airsweeper:flat_width_hz": bandwidth,
                }
            ),
        }
    ]
    write_meta(outdir, out_meta, annotations, dataset_sha512=sha512, public=True)
    with Reader(outdir, out_meta) as check:
        check.read(0, out_meta.samples)
    resolved_engine = _engine_for(reader, engine, ".sigmf-meta")
    if resolved_engine in (None, "sensor"):
        raise ValueError
    entry: dict = {
        "path": (
            os.path.relpath(target_meta, manifest.parent)
            if manifest is not None
            else str(target_meta)
        ),
        "sha256": digest,
        "licence": licence,
        "reader": reader,
        "engine": resolved_engine,
    }
    if resolved_engine == "harvest":
        entry["width_hz"] = bandwidth if width_hz is None else width_hz
    spec = {
        "engine": resolved_engine,
        "reader": reader,
        "meta": str(target_meta),
        "data": str(target_data),
        "hz": None,
        "width_hz": entry.get("width_hz"),
    }
    baseline = _run_worker(spec)
    if baseline is None:
        raise ValueError
    if baseline["types"]:
        entry["expected_types"] = baseline["types"]
    entry["min_checked"] = baseline["checked"]
    entry["min_measured"] = baseline["measured"]
    if baseline["calls"]:
        entry["calls"] = True
    if baseline["audio"]:
        entry["audio"] = True
    return entry, target_meta


def zstd_compress(data: bytes) -> bytes:
    from compression import zstd

    return zstd.compress(data, 1)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise ValueError


def _entry_text(entry: dict) -> str:
    lines = ["[[sample]]"]
    for key in (
        "path",
        "sha256",
        "licence",
        "reader",
        "engine",
        "width_hz",
        "expected_types",
        "min_checked",
        "min_measured",
        "calls",
        "audio",
    ):
        if key in entry:
            lines.append(f"{key} = {_toml_value(entry[key])}")
    return "\n".join(lines) + "\n"


def _write_manifest(path: Path, entry: dict) -> None:
    resolved = path.resolve(strict=False)
    if resolved.is_relative_to(ROOT):
        raise ValueError
    existing = ""
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError
        existing = path.read_text("utf-8")
    text = existing + ("" if not existing or existing.endswith("\n") else "\n") + _entry_text(entry)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    temp_path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "invalid arguments; see help\n")


def _export_items(path: Path) -> list[dict]:
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(ROOT):
        raise ValueError
    document = json.loads(resolved.read_text("utf-8"))
    items = document.get("items") if isinstance(document, dict) else document
    if not isinstance(items, list) or not items:
        raise ValueError
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise TypeError
        recording = item.get("recording")
        if (
            not isinstance(recording, str)
            or Path(recording).is_absolute()
            or ".." in Path(recording).parts
        ):
            raise ValueError
        source = (resolved.parent / recording).resolve(strict=True)
        if source.suffix != ".sigmf-meta" or source.is_relative_to(ROOT):
            raise ValueError
        out.append({**item, "_source": source})
    return out


def extract(argv: list[str]) -> int:
    parser = _Parser(prog="python -m tools.reference_iq extract", description=__doc__)
    parser.add_argument("source", type=Path, help="private SigMF metadata file or JSON export")
    parser.add_argument("outdir", type=Path, help="private slice folder outside the checkout")
    parser.add_argument("--frequency", type=int, help="slice centre in Hz")
    parser.add_argument("--offset", type=int, help="first source sample")
    parser.add_argument("--duration", type=float, help="slice seconds")
    parser.add_argument("--bandwidth", type=int, help="slice passband in Hz")
    parser.add_argument("--reader", help="reader name for the baseline manifest entry")
    parser.add_argument("--engine", choices=ENGINES)
    parser.add_argument("--width-hz", type=int, help="harvest channel width")
    parser.add_argument("--name", help="slice name")
    parser.add_argument("--licence", default="Private local slice")
    parser.add_argument("--strip-metadata", action="store_true")
    parser.add_argument("--manifest", type=Path, help="private TOML manifest outside the checkout")
    args = parser.parse_args(argv)
    try:
        if not args.licence.strip():
            raise ValueError
        manifest = args.manifest.resolve(strict=False) if args.manifest is not None else None
        if manifest is not None and manifest.is_relative_to(ROOT):
            raise ValueError
        outdir = args.outdir
        if outdir.resolve(strict=False).is_relative_to(ROOT):
            raise ValueError
        if args.source.suffix == ".json":
            if any(
                value is not None
                for value in (args.frequency, args.offset, args.duration, args.bandwidth)
            ):
                raise ValueError
            items = _export_items(args.source)
        else:
            if any(
                value is None
                for value in (args.frequency, args.offset, args.duration, args.bandwidth)
            ):
                raise ValueError
            items = [
                {
                    "recording": str(args.source),
                    "_source": args.source.resolve(strict=True),
                    "frequency_hz": args.frequency,
                    "sample_offset": args.offset,
                    "duration_s": args.duration,
                    "bandwidth_hz": args.bandwidth,
                }
            ]
        entries_out = []
        for index, item in enumerate(items, 1):
            reader = item.get("reader") or args.reader
            if not isinstance(reader, str):
                raise TypeError
            engine = item.get("engine") or args.engine
            if engine is not None and engine not in ENGINES:
                raise ValueError
            name = item.get("name") or args.name
            if name is None:
                base = (
                    f"slice-{item['frequency_hz']}-{item['sample_offset']}"
                    if "frequency_hz" in item and "sample_offset" in item
                    else f"slice-{index}"
                )
                name = _safe_name_arg(base)
            else:
                name = _safe_name_arg(name)
            entry, _ = _extract_slice(
                item["_source"],
                outdir,
                frequency=item.get("frequency_hz"),
                offset=item.get("sample_offset"),
                duration=item.get("duration_s"),
                bandwidth=item.get("bandwidth_hz"),
                name=name,
                strip=args.strip_metadata,
                reader=reader,
                engine=engine,
                width_hz=item.get("width_hz", args.width_hz),
                licence=item.get("licence") or args.licence,
                manifest=manifest,
            )
            entries_out.append(entry)
        if manifest is not None:
            for entry in entries_out:
                _write_manifest(manifest, entry)
            print(f"{len(entries_out)} slices extracted, {len(entries_out)} manifest entries added")
        else:
            for entry in entries_out:
                print(_entry_text(entry), end="")
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        json.JSONDecodeError,
        RecursionError,
        RecordingError,
    ):
        print("extract failed", file=sys.stderr)
        return 1


def cli(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if values[:1] == ["extract"]:
        return extract(values[1:])
    if values[:1] == ["check"]:
        values = values[1:]
    if len(values) != 1:
        print("Expected one private operator manifest", file=sys.stderr)
        return 1
    return main(Path(values[0]))


if __name__ == "__main__":
    # Unexpected exceptions must fail the task without echoing received fields.
    sys.excepthook = lambda *_: print("Reference check failed", file=sys.stderr)
    sys.exit(cli())
