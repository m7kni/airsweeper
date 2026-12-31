"""Local SigMF interchange. A tar holds one plain pair, a collection links several."""

from __future__ import annotations

import json
import shutil
import tarfile
from collections.abc import Generator, Sequence
from compression import zstd
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha512
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from airsweeper import iq_bitshuffle, maintain
from airsweeper.catalogue import Catalogue
from airsweeper.sigmf import (
    DTYPES,
    Meta,
    Reader,
    RecordingError,
    export_pair,
    file_sha512,
    import_sidecar,
    meta_path,
    read_meta,
    write_meta,
)
from airsweeper.storage import Folder

BUNDLES = (".sigmf", ".sigmf-collection", ".iqz")
_MAX_JSON = 16 << 20
_CONVERSIONS = {
    "ri16_le": ("<i2", "ci16_le"),
    "rf32_le": ("<f4", "cf32_le"),
    "cu16_le": ("<u2", "ci16_le"),
}


def _document(path: Path) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(_MAX_JSON + 1)
    if len(raw) > _MAX_JSON:
        raise RecordingError("recording metadata too large")
    return json.loads(raw.decode("utf-8"))


def _metadata_bytes(document: dict) -> bytes:
    raw = json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()
    if len(raw) > _MAX_JSON:
        raise RecordingError("recording metadata too large")
    return raw


def _space(stage: Path, size: int) -> None:
    if size < 0 or size > shutil.disk_usage(stage).free:
        raise RecordingError("not enough temporary space for recording")


def _check_size(info: dict, size: int) -> None:
    kind = info["core:datatype"]
    width = (
        np.dtype(_CONVERSIONS[kind][0]).itemsize * (2 if kind == "cu16_le" else 1)
        if kind in _CONVERSIONS
        else 2 * DTYPES[kind].itemsize
    )
    samples = info.get("airsweeper:samples", size // width)
    if type(samples) is not int or samples <= 0 or samples * width != size:
        raise RecordingError("incomplete SigMF dataset")


def _name(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith(".")
        or "/" in value
        or "\\" in value
    ):
        raise RecordingError("expected a recording basename")
    return value


def write_collection(output: Path, names: Sequence[str]) -> None:
    """Publish a collection only after all the referenced sidecars exist."""
    streams = [
        {"name": name, "hash": file_sha512(meta_path(output.parent, _name(name)))} for name in names
    ]
    with output.open("x", encoding="utf-8") as handle:
        json.dump(
            {"collection": {"core:version": "1.2.6", "core:streams": streams}}, handle, indent=1
        )


def _compressed(reader: Reader, stage: Path, output: Path, notes: list[dict]) -> None:
    meta = reader.meta
    if meta.format != "ci16_le":
        raise RecordingError("IQZ requires ci16_le samples")
    plain = replace(meta, file=f"{meta.name}.sigmf-data", frames=())
    digest = sha512()
    with (stage / output.name).open("xb") as target:
        offsets = [0]
        for start in range(0, meta.samples, meta.rate_hz):
            raw = reader.raw(start, meta.rate_hz).tobytes()
            digest.update(raw)
            index = iq_bitshuffle.write_frames(target, raw, meta.rate_hz)
            offsets.append(index.offsets[-1])
        write_meta(stage, plain, notes, dataset_sha512=digest.hexdigest(), public=True)
        document = json.loads(meta_path(stage, meta.name).read_text("utf-8"))
        try:
            iq_bitshuffle.finish(target, offsets, document)
        except ValueError as error:
            raise RecordingError(str(error)) from error
    output.hardlink_to(stage / output.name)


def _restore(path: Path, stage: Path) -> Path:
    with path.open("rb") as source:
        index, document = iq_bitshuffle.read_index(source)
        filename = _name(document["global"]["airsweeper:file"])
        data = stage / filename
        if data.suffix != ".sigmf-data":
            raise RecordingError("invalid IQZ dataset name")
        metadata = _metadata_bytes(document)
        _space(stage, index.samples * 4 + len(metadata))
        with data.open("xb") as out:
            for second in range(len(index.offsets) - 1):
                for block in index.blocks(source, second):
                    out.write(block)
        sidecar = data.with_suffix(".sigmf-meta")
        sidecar.write_bytes(metadata)
        return sidecar


def _windows(meta: Meta, spans: str) -> Generator[tuple[float, float]]:
    """Keep an eighth of a second either side. Join overlapping rolls of one observation."""
    ranges = sorted(json.loads(spans)) or [(0, meta.seconds)]
    start, stop = 0.0, -1.0
    for begin, end in ranges:
        low, high = max(0.0, begin - 0.125), min(meta.seconds, end + 0.125)
        if low >= high:
            raise RecordingError("observation outside recording")
        if low > stop:
            if stop > start:
                yield start, stop
            start = low
        stop = max(stop, high)
    yield start, stop


def _clips(folder: Folder, catalogue: Catalogue, meta: Meta, stage: Path) -> list[str]:
    rows = catalogue.rows(
        "SELECT o.low_hz, o.high_hz, o.spans FROM observation o JOIN recording r ON r.id=o.recording"
        " WHERE r.name=? AND r.state='done' ORDER BY o.id",
        (meta.name,),
    )
    if not rows:
        raise RecordingError("no observations from a finished analysis")
    names = []
    for row in rows:
        low, high = row["low_hz"], row["high_hz"]
        width = high - low
        # Leave transition room and keep even thin lines wide enough for a listener.
        guard = max(2000, width // 10, (24_001 - width) // 2)
        for start, stop in _windows(meta, row["spans"]):
            # cut() measures from the first stored sample. Earlier gaps move its UTC origin.
            first = round(start * meta.rate_hz)
            lost = sum(count for at, count in meta.gaps if at <= first)
            origin = datetime.fromisoformat(meta.start) + timedelta(seconds=lost / meta.rate_hz)
            made = maintain.cut(
                folder,
                replace(meta, start=origin.isoformat()),
                low - guard,
                high + guard,
                stage,
                start,
                stop - start,
                catalogue,
                clip_number=len(names) + 1,
            )
            names.append(made.name)
    return names


def export(
    folder: Folder, catalogue: Catalogue, names: Sequence[str], output: Path, *, clips: bool = False
) -> None:
    """Stage an annotated copy. Publish the manifest last and never replace a file."""
    recordings = folder.recordings
    if clips and (len(names) != 1 or output.suffix != ".sigmf-collection"):
        raise RecordingError("clips need one recording and a .sigmf-collection output")
    if len(names) > 1 and output.suffix != ".sigmf-collection":
        raise RecordingError("use a .sigmf-collection output for several recordings")
    if len(set(names)) != len(names):
        raise RecordingError("duplicate recording")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.parent.samefile(recordings):
        raise RecordingError("keep exports outside the recordings folder")
    if output.exists() or output.is_symlink():
        raise RecordingError("choose fresh names for the export")
    with TemporaryDirectory(dir=output.parent) as work:
        stage = Path(work)
        members = []
        for name in names:
            meta = read_meta(meta_path(recordings, _name(name)))
            if meta.removed:
                raise RecordingError("recording has no samples")
            if clips:
                members.extend(_clips(folder, catalogue, meta, stage))
                continue
            members.append(name)
            with Reader(recordings, meta) as reader:
                notes = maintain.annotations(catalogue, name, meta)
                if output.name.endswith(".analysis.json"):
                    # A companion, not another recording for automatic discovery. Rebuild only
                    # the allowlisted metadata, not arbitrary fields from an imported sidecar.
                    digest = file_sha512(recordings / meta.file)
                    write_meta(stage, meta, notes, dataset_sha512=digest, public=True)
                    output.hardlink_to(meta_path(stage, name))
                    return
                if output.suffix == ".iqz":
                    _compressed(reader, stage, output, notes)
                    return
                export_pair(reader, stage, name, notes)
        if output.suffix == ".sigmf":
            name = names[0]
            with tarfile.open(stage / output.name, "x:") as tar:
                for suffix in (".sigmf-meta", ".sigmf-data"):
                    path = stage / (name + suffix)
                    member = tarfile.TarInfo(f"{name}/{path.name}")
                    member.size = path.stat().st_size
                    with path.open("rb") as handle:
                        tar.addfile(member, handle)
        else:
            write_collection(stage / output.name, members)
            destinations = [
                output.parent / (name + suffix)
                for name in members
                for suffix in (".sigmf-data", ".sigmf-meta")
            ]
            if any(path.exists() or path.is_symlink() for path in destinations):
                raise RecordingError("choose fresh names for the export")
            for dest in destinations:
                dest.hardlink_to(stage / dest.name)
        output.hardlink_to(stage / output.name)


def _collection(path: Path) -> list[Path]:
    streams = _document(path)["collection"]["core:streams"]
    if not isinstance(streams, list) or not streams:
        raise RecordingError("empty or invalid SigMF collection")
    pairs: list[Path] = []
    for stream in streams:
        sidecar = meta_path(path.parent, _name(stream["name"]))
        if sidecar.is_symlink() or file_sha512(sidecar) != stream["hash"]:
            raise RecordingError("collection metadata hash mismatch")
        if sidecar in pairs:
            raise RecordingError("duplicate collection stream")
        pairs.append(sidecar)
    return pairs


def _unpack(path: Path, stage: Path) -> Path:
    # Only copy regular files to fresh basenames. Never restore tar attributes or links.
    files: dict[str, tarfile.TarInfo] = {}
    length = path.stat().st_size
    with tarfile.TarFile(path, "r", stream=True) as archive:
        for member in archive:
            parts = Path(member.name).parts
            if member.issparse():
                raise RecordingError("expected plain SigMF files")
            if member.isdir() and len(parts) == 1:
                continue
            suffix = Path(member.name).suffix
            if not member.isfile() or len(parts) != 2 or suffix in files:
                raise RecordingError("expected a single SigMF pair in the archive")
            name = _name(parts[0])
            if parts[1] not in (name + ".sigmf-meta", name + ".sigmf-data"):
                raise RecordingError("invalid SigMF archive member")
            if member.size < 0 or member.size > length - member.offset_data:
                raise RecordingError("invalid SigMF archive size")
            files[suffix] = member
        if len(files) != 2:
            raise RecordingError("incomplete SigMF archive")
        meta, data = files[".sigmf-meta"], files[".sigmf-data"]
        if Path(meta.name).stem != Path(data.name).stem or meta.size > _MAX_JSON:
            raise RecordingError("invalid SigMF pair")
        _space(stage, meta.size + data.size)
        sidecar = stage / Path(meta.name).name
        # Always read the metadata first, regardless of the order in the tar.
        for member in (meta, data):
            if member is data:
                _check_size(_document(sidecar)["global"], data.size)
            source = archive.extractfile(member)
            if source is None:
                raise RecordingError("missing SigMF archive member")
            target = stage / Path(member.name).name
            with source, target.open("xb") as handle:
                remaining = member.size
                while remaining:
                    chunk = source.read(min(remaining, 1 << 20))
                    if not chunk:
                        raise RecordingError("incomplete SigMF archive member")
                    handle.write(chunk)
                    remaining -= len(chunk)
        return sidecar


def _convert(sidecar: Path, stage: Path, *, move: bool) -> Path:
    """Present unsigned or real input to every existing reader as ordinary complex IQ."""
    document = _document(sidecar)
    info = document["global"]
    kind = info["core:datatype"]
    if info.get("core:metadata_only"):
        raise RecordingError("metadata only")
    if kind not in _CONVERSIONS:
        return sidecar
    source = sidecar.with_suffix(".sigmf-data")
    if (
        move
        or source.is_symlink()
        or info.get("airsweeper:frames")
        or info.get("core:dataset", source.name) != source.name
        or info.get("airsweeper:file", source.name) != source.name
    ):
        raise RecordingError("conversion requires a plain, local pair and a copy")
    if info.get("core:sha512") is not None and file_sha512(source) != info["core:sha512"]:
        raise RecordingError("dataset hash mismatch")
    size = source.stat().st_size
    _check_size(info, size)
    dtype, info["core:datatype"] = _CONVERSIONS[kind]
    # Reserve the exact encoded size before the converted dataset's digest is known.
    info["core:sha512"] = "0" * 128
    _space(stage, size * (1 if kind == "cu16_le" else 2) + len(_metadata_bytes(document)))
    target = stage / source.name
    with source.open("rb") as src, target.open("xb") as out:
        while size:
            raw = src.read(min(1 << 20, size))
            if not raw:
                raise RecordingError("incomplete SigMF dataset")
            size -= len(raw)
            values = np.frombuffer(raw, dtype)
            if kind == "cu16_le":
                if len(values) % 2:
                    raise RecordingError("incomplete IQ sample")
                converted = np.bitwise_xor(values, 0x8000).astype("<u2")
            else:
                converted = np.zeros(2 * values.size, dtype=dtype)
                converted[::2] = values
            out.write(converted.tobytes())
    info["core:sha512"] = file_sha512(target)
    output = stage / sidecar.name
    output.write_bytes(_metadata_bytes(document))
    return output


@contextmanager
def inputs(path: Path, move: bool) -> Generator[list[Path]]:
    """Expand a local bundle for the ordinary importer without moving any members."""
    bundle = path.suffix in BUNDLES
    if bundle and move:
        raise RecordingError("bundles can only be copied")
    with TemporaryDirectory() as work:
        try:
            stage = Path(work)
            if path.suffix == ".sigmf-collection":
                pairs = _collection(path)
            elif path.suffix == ".iqz":
                pairs = [_restore(path, stage)]
            elif path.suffix == ".sigmf":
                pairs = [_unpack(path, stage)]
            else:
                pairs = [import_sidecar(path)]
            converted = stage / "converted"
            converted.mkdir()
            pairs = [_convert(pair, converted, move=move) for pair in pairs]
            for sidecar in pairs if bundle else []:
                meta = read_meta(sidecar)
                data = sidecar.parent / meta.file
                if data.is_symlink() or data != sidecar.with_suffix(".sigmf-data") or meta.frames:
                    raise RecordingError("expected a plain SigMF pair")
                if data.stat().st_size != meta.samples * meta.sample_bytes:
                    raise RecordingError("incomplete SigMF dataset")
        except (
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
            RecursionError,
            tarfile.TarError,
            zstd.ZstdError,
        ) as error:
            raise RecordingError("invalid SigMF input") from error
        yield pairs
