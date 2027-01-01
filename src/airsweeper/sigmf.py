"""Reading and writing recordings: SigMF metadata, plain sample files and our compressed archive.

The archive is a series of zstd frames of one second each, so any second can be read without the rest. Its name ends
in .sigmf-data.zst, which is not part of the SigMF standard; export_pair() writes a standard pair.
Each archive or export hashes its own file and marks known losses on the original sample clock.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from compression import zstd
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import file_digest, sha512
from itertools import pairwise
from pathlib import Path
from tempfile import NamedTemporaryFile, mkstemp
from typing import Any, Self

import numpy as np
from numpy.typing import NDArray

from airsweeper import __version__
from airsweeper.config import ANTENNA_TYPES, valid_calibration

DTYPES = {
    "ci16_le": np.dtype("<i2"),
    "ci8": np.dtype("i1"),
    "cu8": np.dtype("u1"),
    "cf32_le": np.dtype("<f4"),
    "ci16_be": np.dtype(">i2"),
    "cf32_be": np.dtype(">f4"),
    "ci32_le": np.dtype("<i4"),
}
FULL_SCALE = {
    "ci16_le": 32768.0,
    "ci8": 128.0,
    "cu8": 127.5,
    "cf32_le": 1.0,
    "ci16_be": 32768.0,
    "cf32_be": 1.0,
    "ci32_le": 2147483648.0,
}
LEVEL = 1
# Never copy a hardware description from a foreign file. It may include a serial number.
DRIVERS = ("airspy", "airspyhf", "hydrasdr", "ka9q", "rtlsdr", "soapy", "sdrplay")


def file_sha512(path: Path) -> str:
    """Digest of a stored dataset or a collection member's exact metadata bytes."""
    with path.open("rb") as source:
        return file_digest(source, "sha512").hexdigest()


class RecordingError(Exception):
    """The files of a recording are damaged or make no sense."""


@dataclass(frozen=True, slots=True)
class Meta:
    """What the .sigmf-meta file of a recording says."""

    name: str
    format: str
    rate_hz: int
    centre_hz: int
    samples: int
    start: str  # ISO 8601, UTC
    file: str
    radio: str = "import"
    usable_hz: int = 0
    gain: float | None = None
    dropped: int | None = None  # samples lost while recording; None if nobody checked
    gaps: tuple[
        tuple[int, int], ...
    ] = ()  # where: place in the file, and how many are missing there
    pass_name: str = ""
    visit: int = 0
    part: int = 0
    synthetic: bool = False
    removed: bool = False
    scale: float = 1.0  # stored value = round(original value x scale)
    scale_reason: str = ""
    full_scale: float = 0.0  # of the original values
    frames: tuple[int, ...] = ()  # byte offsets of the zstd frames; empty for a plain file
    rf_chain: dict[str, object] | None = None  # private, omitted from cuts and exports
    global_index: int | None = None  # hardware index of the first retained sample, never UTC
    follows: str = ""  # the recording that this one continues from the very next sample
    driver: str = ""
    antenna_type: str = ""
    acq_scale_factor: float | None = None
    attenuation_db: float | None = None

    @property
    def calibrated(self) -> bool:
        return self.synthetic or (
            self.acq_scale_factor is not None and self.attenuation_db is not None
        )

    @property
    def seconds(self) -> float:
        return self.samples / self.rate_hz

    @property
    def sample_bytes(self) -> int:
        return 2 * DTYPES[self.format].itemsize

    def utc_at(self, sample: int) -> datetime:
        """Map a stored sample to the recording clock, counting known loss at its boundary."""
        lost = sum(count for at, count in self.gaps if at <= sample)
        return datetime.fromisoformat(self.start) + timedelta(
            seconds=(sample + lost) / self.rate_hz
        )


def recording_name(start: datetime, centre_hz: int, radio: str) -> str:
    """The time goes down to a millisecond, because short captures of one frequency can follow within a second."""
    at = start.astimezone(UTC)
    return f"{at:%Y%m%dT%H%M%S}{at.microsecond // 1000:03d}Z_{round(centre_hz / 1000)}_{radio}"


def meta_path(folder: Path, name: str) -> Path:
    return folder / f"{name}.sigmf-meta"


def known_loss(meta: Meta) -> int | None:
    """A reported total can include losses whose positions were not recorded."""
    if meta.dropped is not None and meta.dropped < 0:
        raise RecordingError("negative sample loss")
    if not meta.gaps:
        return meta.dropped
    if any(not 0 <= at <= meta.samples or count <= 0 for at, count in meta.gaps):
        raise RecordingError("invalid sample loss marker")
    return max(meta.dropped or 0, sum(count for _, count in meta.gaps))


def _captures(meta: Meta, *, index_gaps: bool) -> list[dict[str, Any]]:
    first: dict[str, Any] = {
        "core:sample_start": 0,
        "core:frequency": meta.centre_hz,
        "core:datetime": meta.start,
    }
    captures = [first]
    if meta.global_index is not None:
        first["core:global_index"] = meta.global_index
    if index_gaps:
        # SigMF 1.2.6 indexes each discontinuity on the original sample clock.
        # Only placed losses count. The total can include losses with no known position.
        origin = meta.global_index or 0
        missing = 0
        first["core:global_index"] = origin
        for at, count in sorted(dict(meta.gaps).items()):
            if not 0 <= at < meta.samples or count <= 0:
                continue
            # The hardware has already counted losses before the first kept sample.
            if at == 0 and meta.global_index is not None:
                continue
            missing += count
            if at == 0:
                first["core:global_index"] = missing
            else:
                captures.append(
                    {
                        "core:sample_start": at,
                        "core:global_index": origin + at + missing,
                        "core:frequency": meta.centre_hz,
                    }
                )
    return captures


def _details(meta: Meta, captures: list[dict[str, Any]], source_file: str) -> None:
    """SigMF v1.2.6 extensions/capture_details v1.0.0. Never infer attenuation from gain."""
    epoch = datetime.fromisoformat(meta.start)
    if epoch.tzinfo is None:
        raise RecordingError("capture details require a UTC clock")
    epoch = epoch.astimezone(UTC)

    def clock(index: int) -> str:
        return (epoch + timedelta(seconds=index / meta.rate_hz)).strftime("%Y-%m-%dT%H:%M:%SZ")

    for i, capture in enumerate(captures):
        first = capture["core:sample_start"]
        stop = captures[i + 1]["core:sample_start"] if i + 1 < len(captures) else meta.samples
        at = capture.get("core:global_index", first) - (meta.global_index or 0)
        capture.update(
            {
                "capture_details:acq_scale_factor": 1.0
                if meta.synthetic
                else meta.acq_scale_factor,
                "capture_details:attenuation": 0.0 if meta.synthetic else meta.attenuation_db,
                "capture_details:acquisition_bandwidth": meta.usable_hz or meta.rate_hz,
                "capture_details:start_capture": clock(at),
                "capture_details:stop_capture": clock(at + stop - first - 1),
                "capture_details:source_file": source_file,
            }
        )


def write_meta(
    folder: Path,
    meta: Meta,
    annotations: Sequence[Mapping[str, Any]] = (),
    *,
    dataset_sha512: str | None = None,
    source_name: str | None = None,
    public: bool = False,
    previous: dict[str, Any] | None = None,
    moved: bool = False,
) -> None:
    """Replace the sidecar atomically. A supplied digest covers the exact dataset file."""
    if public:
        meta = replace(meta, rf_chain=None, global_index=None, follows="")
    extra = {
        "airsweeper:file": meta.file,
        "airsweeper:radio": meta.radio,
        "airsweeper:usable_hz": meta.usable_hz,
        "airsweeper:gain": meta.gain,
        "airsweeper:rf_chain": meta.rf_chain,
        "airsweeper:acq_scale_factor": meta.acq_scale_factor,
        "airsweeper:attenuation_db": meta.attenuation_db,
        "airsweeper:dropped": meta.dropped,
        "airsweeper:gaps": [list(gap) for gap in meta.gaps] or None,
        "airsweeper:pass": meta.pass_name,
        "airsweeper:visit": meta.visit,
        "airsweeper:part": meta.part,
        "airsweeper:follows": meta.follows or None,
        "airsweeper:synthetic": meta.synthetic,
        "airsweeper:removed": meta.removed,
        "airsweeper:scale": meta.scale,
        "airsweeper:scale_reason": meta.scale_reason,
        "airsweeper:full_scale": meta.full_scale or FULL_SCALE[meta.format],
        "airsweeper:frames": list(meta.frames),
        "airsweeper:samples": meta.samples,
    }
    if moved:
        extra["airsweeper:moved"] = True
    core: dict[str, Any] = {"core:version": "1.2.0"}
    if meta.driver in DRIVERS:
        core["core:hw"] = meta.driver
    if meta.removed:
        core.update({"core:version": "1.2.6", "core:metadata_only": True})
    indexed = dataset_sha512 is not None and not meta.removed
    if indexed:
        core.update(
            {
                "core:version": "1.2.6",
                "core:sha512": dataset_sha512,
                "core:hw": "airsweeper software simulation (no hardware)"
                if meta.synthetic
                else core.get("core:hw", "unknown"),
            }
        )
        if meta.frames:
            # Zstd is a Non-Conforming Dataset. The digest covers the file on disk, not decoded IQ.
            core["core:dataset"] = meta.file
    index_gaps = indexed and (not public or bool(meta.gaps))
    if meta.global_index is not None:
        extra["airsweeper:index_reference"] = "hardware"
    elif index_gaps:
        extra["airsweeper:index_reference"] = "relative"
    captures = _captures(meta, index_gaps=index_gaps)
    namespaces = ["airsweeper"]
    if meta.synthetic or meta.antenna_type in ANTENNA_TYPES:
        namespaces.append("antenna")
        core["antenna:model"] = "software simulation (no antenna)" if meta.synthetic else "unknown"
        if meta.antenna_type in ANTENNA_TYPES:
            core["antenna:type"] = meta.antenna_type
    if (
        meta.calibrated
        and (indexed or annotations)
        and meta.samples > 0
        and not meta.removed
        and all("capture_details:SNRdB" in note for note in annotations)
    ):
        namespaces.append("capture_details")
        _details(meta, captures, f"{source_name or meta.name}.sigmf-data")
    if any("signal:detail" in note for note in annotations):
        namespaces.append("signal")
    document: dict[str, Any] = {
        "global": {
            "core:datatype": meta.format,
            "core:sample_rate": meta.rate_hz,
            **core,
            "core:num_channels": 1,
            "core:recorder": f"airsweeper {__version__}",
            "core:extensions": [
                {"name": namespace, "version": "1.0.0", "optional": True}
                for namespace in namespaces
            ],
            **{key: value for key, value in extra.items() if value is not None},
        },
        "captures": captures,
        "annotations": list(annotations),
    }
    if previous is not None:
        document = _inherit(previous, document)
    _publish_meta(folder, meta.name, document)


def _inherit(previous: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    """Only local handovers inherit fields. Import and public export start afresh."""
    old, new = previous["global"], document["global"]
    extensions = {item["name"]: item for item in new["core:extensions"]}
    extensions.update({item["name"]: item for item in old.get("core:extensions", [])})
    new["core:extensions"] = list(extensions.values())
    for key in ("core:recorder", "core:hw", "antenna:model"):
        if key in old:
            new[key] = old[key]
    document["global"] = old | new
    by_start = {item["core:sample_start"]: item for item in previous["captures"]}
    for capture in document["captures"]:
        for key, value in by_start.pop(capture["core:sample_start"], {}).items():
            capture.setdefault(key, value)
    if by_start:
        raise RecordingError("archive would lose capture information")
    return previous | document


def _publish_meta(folder: Path, name: str, document: dict[str, Any]) -> None:
    with NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(document, handle, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(meta_path(folder, name))
        except OSError, TypeError, ValueError:
            temporary.unlink(missing_ok=True)
            raise
    sync_folder(folder)


def mark_removed(folder: Path, meta: Meta) -> None:
    """Preserve local history, including the format of any separately kept raw file."""
    document = json.loads(meta_path(folder, meta.name).read_text("utf-8"))
    info = document["global"]
    info.update(
        {
            "airsweeper:removed": True,
            "airsweeper:samples": meta.samples,
            "core:version": "1.2.6",
            "core:metadata_only": True,
        }
    )
    info.pop("core:dataset", None)
    info.pop("core:sha512", None)
    _publish_meta(folder, meta.name, document)


def sync_folder(folder: Path) -> None:
    handle = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def import_sidecar(path: Path) -> Path:
    """Check the supplied pair member and its sidecar before import or conversion."""
    sidecar = path.with_suffix(".sigmf-meta")
    if path.is_symlink() or (sidecar != path and sidecar.is_symlink()):
        raise RecordingError(f"{path.name}: cannot import a symbolic link")
    return sidecar


def _check_index(meta: Meta, size: int | None = None) -> None:
    if type(meta.samples) is not int or meta.samples < 0:
        raise RecordingError(f"{meta.file}: invalid sample count")
    offsets = meta.frames
    if not offsets:
        return
    rate = meta.rate_hz
    if (
        type(rate) is not int
        or rate <= 0
        or len(offsets) != (meta.samples + rate - 1) // rate
        or any(type(offset) is not int for offset in offsets)
        or offsets[0] != 0
        or any(b <= a for a, b in pairwise(offsets))
        or (size is not None and offsets[-1] >= size)
    ):
        raise RecordingError(f"{meta.file}: invalid frame index")


def read_meta(path: Path, *, sequential: bool = False, allow_missing_data: bool = False) -> Meta:
    """Read a single tuning, allowing our gap markers within it.

    Sequential imports allow unindexed zstd with unknown length. When inspecting candidate
    sidecars, allow missing data to leave an inferred length at zero.
    The caller must check that the resolved sample file is present before using the capture.
    """
    name = path.name.removesuffix(".sigmf-meta")
    try:
        document = json.loads(path.read_text("utf-8"))
        info: dict[str, Any] = document["global"]
        captures = document["captures"]
        capture: dict[str, Any] = captures[0]
        format_ = str(info["core:datatype"])
        rate = round(float(info["core:sample_rate"]))
        centre = round(float(capture["core:frequency"]))
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        raise RecordingError(f"{path.name}: not a usable SigMF file ({error})") from error

    synthetic = bool(info.get("airsweeper:synthetic", False))
    if info.get("core:num_channels", 1) != 1:
        raise RecordingError(f"{path.name}: only recordings with one channel are supported")
    if format_ not in DTYPES:
        raise RecordingError(f"{path.name}: sample format {format_} is not supported")
    if not 1000 <= rate <= 1_000_000_000 or centre < 0:
        raise RecordingError(f"{path.name}: impossible sample rate or frequency")
    file_name = str(info.get("airsweeper:file", f"{name}.sigmf-data"))
    if "/" in file_name or "\\" in file_name or file_name.startswith("."):
        raise RecordingError(f"{path.name}: the sample file must be in the same folder")
    data = path.parent / file_name
    if sequential and not data.exists() and not file_name.endswith(".zst"):
        data = data.with_name(file_name + ".zst")
        file_name = data.name
    frames = info.get("airsweeper:frames", [])
    if not isinstance(frames, list):
        raise RecordingError(f"{file_name}: invalid frame index")
    if "airsweeper:samples" in info:
        samples = info["airsweeper:samples"]
    elif frames:
        raise RecordingError(f"{file_name}: missing sample count")
    else:
        if not allow_missing_data and not data.exists():
            raise RecordingError(f"{file_name} is missing")
        samples = 0
        if not (sequential and file_name.endswith(".zst")):
            try:
                samples = data.stat().st_size // (2 * DTYPES[format_].itemsize)
            except FileNotFoundError:
                if not allow_missing_data:
                    raise
    factor = info.get("airsweeper:acq_scale_factor")
    attenuation = info.get("airsweeper:attenuation_db")
    if not valid_calibration(factor, attenuation):
        raise RecordingError("invalid capture calibration")
    origin = capture.get("core:global_index")
    if origin is not None and (type(origin) is not int or origin < 0):
        raise RecordingError("invalid capture sample index")
    reference = info.get("airsweeper:index_reference")
    if reference == "relative":
        origin = None
    elif reference not in (None, "hardware") or (reference == "hardware" and origin is None):
        raise RecordingError("invalid capture clock reference")
    meta = Meta(
        name=name,
        format=format_,
        rate_hz=rate,
        centre_hz=centre,
        samples=samples,
        start=str(capture.get("core:datetime", "1970-01-01T00:00:00Z")),
        file=file_name,
        radio=str(info.get("airsweeper:radio", "import")),
        usable_hz=int(info.get("airsweeper:usable_hz", 0)),
        gain=info.get("airsweeper:gain"),
        rf_chain=info.get("airsweeper:rf_chain"),
        global_index=origin,
        dropped=info.get("airsweeper:dropped"),
        gaps=tuple((int(at), int(count)) for at, count in info.get("airsweeper:gaps", ())),
        pass_name=str(info.get("airsweeper:pass", "")),
        visit=int(info.get("airsweeper:visit", 0)),
        part=int(info.get("airsweeper:part", 0)),
        follows=str(info.get("airsweeper:follows", "")),
        synthetic=synthetic,
        driver=info["core:hw"] if info.get("core:hw") in DRIVERS else "",
        antenna_type=info["antenna:type"] if info.get("antenna:type") in ANTENNA_TYPES else "",
        acq_scale_factor=factor,
        attenuation_db=attenuation,
        removed=bool(info.get("airsweeper:removed", False)),
        scale=float(info.get("airsweeper:scale", 1.0)),
        scale_reason=str(info.get("airsweeper:scale_reason", "")),
        full_scale=float(info.get("airsweeper:full_scale", FULL_SCALE[format_])),
        frames=tuple(frames),
    )
    _check_index(meta)
    if (len(captures) != 1 or reference == "relative") and (
        not all(isinstance(cap, dict) for cap in captures)
        or [
            {
                key: value
                for key, value in cap.items()
                if key.startswith("core:")
                and (
                    "airsweeper:staging" not in info
                    or key
                    in ("core:sample_start", "core:frequency", "core:datetime", "core:global_index")
                )
            }
            for cap in captures
        ]
        != _captures(meta, index_gaps=True)
    ):
        raise RecordingError(f"{path.name}: only recordings with one capture are supported")
    return meta


def sequential_blocks(
    folder: Path,
    meta: Meta,
    size: int,
    on_bytes: Callable[[bytes], None] | None = None,
    on_disk: Callable[[bytes], None] | None = None,
    *,
    job=None,
) -> Iterator[NDArray[np.complex64]]:
    """Read one plain or concatenated zstd stream and check its declared length at EOF."""
    path = folder / meta.file
    total = 0

    class Input(io.BufferedReader):
        # The slicer identifies the stored stream, while the event store uses
        # the unpacked samples. Collect both identities during the same read.
        def read(self, size=-1):
            if job is None:
                data = super().read(size)
            else:
                with job.input_read():
                    data = super().read(size)
            if on_disk and data:
                on_disk(data)
            return data

    with ExitStack() as stack:
        raw = stack.enter_context(Input(io.FileIO(path, "rb")))
        stream = stack.enter_context(zstd.open(raw, "rb")) if path.suffix == ".zst" else raw
        while chunk := stream.read(size * meta.sample_bytes):
            if on_bytes is not None:
                on_bytes(chunk)
            if len(chunk) % meta.sample_bytes:
                raise RecordingError("incomplete final sample")
            values = np.frombuffer(chunk, DTYPES[meta.format]).astype(np.float32)
            total += len(values) // 2
            yield _normalise(values, meta)
    if not total or (meta.samples and total != meta.samples):
        raise RecordingError("sample count does not match metadata")


def _normalise(values: NDArray[np.float32], meta: Meta) -> NDArray[np.complex64]:
    if meta.format == "cu8":
        values -= 127.5
    values *= 1.0 / (meta.scale * (meta.full_scale or FULL_SCALE[meta.format]))
    return values.view(np.complex64)


class Reader:
    """Random access to the samples of one recording, as complex64 with full scale at 1.0."""

    def __init__(self, folder: Path, meta: Meta) -> None:
        self.meta = meta
        self.folder = folder
        self._path = folder / meta.file
        self._cached: tuple[int, NDArray[Any]] | None = None
        try:
            size = self._path.stat().st_size
        except OSError as error:
            raise RecordingError(f"{meta.file} is missing") from error
        self._size = size
        _check_index(meta, size)
        if not meta.frames and size < meta.samples * meta.sample_bytes:
            raise RecordingError(f"{meta.file} is shorter than its metadata says")
        self._file = self._path.open("rb")

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _frame(self, index: int) -> NDArray[Any]:
        if self._cached and self._cached[0] == index:
            return self._cached[1]
        offsets = self.meta.frames
        end = offsets[index + 1] if index + 1 < len(offsets) else self._size
        span = end - offsets[index]
        rate = self.meta.rate_hz
        expected = min(rate, self.meta.samples - index * rate) * self.meta.sample_bytes
        # Allow the same overhead as the bit-shuffled archive, including a short last second.
        if span > expected + expected // 4 + 1024:
            raise RecordingError(f"{self.meta.file}: second {index} is too large")
        try:
            self._file.seek(offsets[index])
            packed = self._file.read(span)
            decoder = zstd.ZstdDecompressor()
            raw = decoder.decompress(packed, expected + 1)
        except (OSError, zstd.ZstdError, ValueError) as error:
            raise RecordingError(f"{self.meta.file}: second {index} is damaged") from error
        if len(packed) != span or len(raw) != expected or not decoder.eof or decoder.unused_data:
            raise RecordingError(f"{self.meta.file}: second {index} has the wrong length")
        data = np.frombuffer(raw, DTYPES[self.meta.format])
        self._cached = (index, data)
        return data

    def section(self, start: int, stop: int, *, dropped: int | None) -> Reader:
        """Borrow a bounded view, with sample zero at the first retained sample."""
        if not 0 <= start < stop <= self.meta.samples:
            raise ValueError("invalid recording interval")
        return _Section(self, start, stop, dropped)

    def raw(self, start: int, count: int) -> NDArray[Any]:
        """Stored values, I and Q interleaved. Short at the end of the recording."""
        start = max(0, start)
        count = max(0, min(count, self.meta.samples - start))
        if not self.meta.frames:
            self._file.seek(start * self.meta.sample_bytes)
            data = np.frombuffer(
                self._file.read(count * self.meta.sample_bytes), DTYPES[self.meta.format]
            )
            if data.size != 2 * count:
                raise RecordingError(f"{self.meta.file} ended early")
            return data
        rate = self.meta.rate_hz
        parts = []
        while count > 0:
            index, offset = divmod(start, rate)
            taken = min(count, rate - offset)
            parts.append(self._frame(index)[2 * offset : 2 * (offset + taken)])
            start += taken
            count -= taken
        if not parts:
            return np.empty(0, DTYPES[self.meta.format])
        return (
            parts[0] if len(parts) == 1 else np.concatenate(parts, dtype=DTYPES[self.meta.format])
        )

    def read(self, start: int, count: int) -> NDArray[np.complex64]:
        values = self.raw(start, count).astype(np.float32)
        return _normalise(values, self.meta)

    def blocks(self, size: int) -> Iterator[NDArray[np.complex64]]:
        for start in range(0, self.meta.samples, size):
            yield self.read(start, size)


class _Section(Reader):
    """Read through the parent so compressed frame offsets stay on the file clock."""

    def __init__(self, parent: Reader, start: int, stop: int, dropped: int | None) -> None:
        self.parent = parent
        self.start = start
        self.folder = parent.folder
        self.meta = replace(parent.meta, samples=stop - start, frames=(), gaps=(), dropped=dropped)

    def raw(self, start: int, count: int) -> NDArray[Any]:
        start = min(self.meta.samples, max(0, start))
        return self.parent.raw(self.start + start, min(count, self.meta.samples - start))

    def close(self) -> None:
        """The owner of the full recording closes it."""


def choose_scale(
    reader: Reader, noise_rms: float, *, step: Callable[[str], None] | None = None
) -> tuple[float, str]:
    """Pick the factor from 16 to 8 bits. noise_rms is the quiet floor of one of I or Q, full scale 1.0.

    The floor must keep enough steps that rounding adds almost nothing, and strong bursts must not clip.
    """
    floor = noise_rms * reader.meta.full_scale if reader.meta.full_scale else noise_rms * 32768.0
    if floor < 3.0:
        return 0.0, "the quiet floor is already under 3 steps"
    block = max(1, reader.meta.rate_hz // 20)
    worst = {6.0: 0.0, 3.0: 0.0}
    for start in range(0, reader.meta.samples, block):
        values = np.abs(reader.raw(start, block).astype(np.int32))
        if step:
            step("scale")
        if values.max(initial=0) * 3.0 / floor <= 127:
            if values.max(initial=0) * 6.0 / floor > 127:
                worst[6.0] = max(worst[6.0], float(np.mean(values * (6.0 / floor) > 127)))
            continue
        for steps, before in worst.items():
            worst[steps] = max(before, float(np.mean(values * (steps / floor) > 127)))
    for steps, clipped in worst.items():
        if clipped <= 1e-4:
            return steps / floor, f"the quiet floor is kept at {steps:.0f} steps"
    return 0.0, "strong signals would clip in 8 bits"


def _scaled(values: NDArray[Any], scale: float) -> NDArray[Any]:
    scaled = np.rint(values.astype(np.float32) * np.float32(scale))
    return np.clip(scaled, -127, 127).astype(np.int8)


@contextmanager
def archive_draft(folder: Path) -> Generator[tuple[int, Path]]:
    """Own the temporary link until the writer exits, even if it dies mid-frame."""
    fd, name = mkstemp(dir=folder, suffix=".zst.tmp")
    path = Path(name)
    try:
        yield fd, path
    finally:
        try:
            if os.path.samestat(path.lstat(), os.fstat(fd)):
                path.unlink()
        except FileNotFoundError:
            pass
        finally:
            os.close(fd)


def archive(
    folder: Path,
    meta: Meta,
    noise_rms: float,
    lossless: bool,
    *,
    keep_raw: bool = False,
    step: Callable[[str], None] | None = None,
    draft: tuple[int, Path] | None = None,
) -> Meta:
    """Compress a plain recording, check it, and switch the metadata over to it."""
    if meta.frames:
        return meta
    sidecar = meta_path(folder, meta.name)
    snapshot = sidecar.read_bytes()
    previous = json.loads(snapshot)
    info = previous["global"]
    source = folder / meta.file
    if (
        meta.removed
        or meta.samples <= 0
        or source.stat().st_size != meta.samples * meta.sample_bytes
    ):
        raise RecordingError(f"{meta.file}: sample count does not match metadata; raw file kept")
    digest, original = sha512(), sha512()
    scale, reason = 0.0, "lossless storage is on"
    lossless = lossless or info.get("airsweeper:moved", False)
    target = f"{meta.name}.sigmf-data.zst"
    if draft:
        fd, path = draft
        opened = os.fstat(fd)
        if opened.st_size or not os.path.samestat(path.lstat(), opened):
            raise RecordingError(f"{target}: expected an empty temporary file; raw file kept")
    with (
        nullcontext(draft) if draft else archive_draft(folder) as (fd, path),
        os.fdopen(fd, "wb", closefd=False) as out,
        Reader(folder, meta) as reader,
    ):
        if meta.format == "ci16_le" and not lossless:
            if step:
                step("scale")
            scale, reason = choose_scale(reader, noise_rms, step=step)
        elif meta.format != "ci16_le":
            reason = "stored as recorded"
        if step:
            step("compress")
        frames: list[int] = []
        sums: list[bytes] = []
        for start in range(0, meta.samples, meta.rate_hz):
            values = reader.raw(start, meta.rate_hz)
            original.update(values.tobytes())
            raw = (_scaled(values, scale) if scale else values).tobytes()
            frames.append(out.tell())
            sums.append(sha512(raw).digest())
            frame = zstd.compress(raw, LEVEL)
            out.write(frame)
            digest.update(frame)
            if step:
                step("compress")
        out.flush()
        os.fsync(out.fileno())
        if info.get("core:sha512", original.hexdigest()) != original.hexdigest():
            raise RecordingError(f"{meta.file}: dataset hash mismatch; raw file kept")
        packed = replace(
            meta,
            file=target,
            format="ci8" if scale else meta.format,
            full_scale=meta.full_scale or FULL_SCALE[meta.format],
            scale=scale or meta.scale,
            scale_reason=reason if scale or not meta.scale_reason else meta.scale_reason,
            frames=tuple(frames),
        )
        if step:
            step("verify")
        with Reader(folder, replace(packed, file=path.name)) as check:
            for index, expected in enumerate(sums):
                if (
                    sha512(check.raw(index * meta.rate_hz, meta.rate_hz).tobytes()).digest()
                    != expected
                ):
                    raise RecordingError(
                        f"{target}: second {index} did not read back as written; raw file kept"
                    )
                if step:
                    step("verify")
        if step:
            step("publish")
        # Publish without replacing an earlier recording, even after a crash.
        if not os.path.samestat(path.lstat(), os.fstat(fd)):
            raise RecordingError(f"{target}: temporary file changed; raw file kept")
        os.link(path, folder / target)
    sync_folder(folder)
    if sidecar.read_bytes() != snapshot:
        raise RecordingError(f"{sidecar.name} changed while archiving; raw file kept")
    if meta.file == f"{meta.name}.sigmf-data":
        info["airsweeper:staging"] = {
            "format": meta.format,
            "sha512": original.hexdigest(),
            "keep": keep_raw,
        }
    write_meta(
        folder,
        packed,
        previous.get("annotations", []),
        dataset_sha512=digest.hexdigest(),
        previous=previous,
    )
    return packed


def finish_staging(folder: Path, meta: Meta, *, keep_raw: bool) -> None:
    """Release only this preparation's checked staging file."""
    raw = folder / f"{meta.name}.sigmf-data"
    if not meta.frames or not raw.exists():
        return
    sidecar = meta_path(folder, meta.name)
    data = folder / meta.file
    paths = (raw, data, sidecar)

    def identities() -> list[tuple[int, int, int, int]]:
        return [(s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns) for s in (p.stat() for p in paths)]

    before = identities()
    document = json.loads(sidecar.read_text("utf-8"))
    info = document["global"]
    receipt = info.get("airsweeper:staging")
    if (
        not isinstance(receipt, dict)
        or receipt.get("format") not in DTYPES
        or data.name != raw.name + ".zst"
        or any(p.is_symlink() for p in paths)
        or meta.removed
        or read_meta(sidecar) != meta
    ):
        raise RecordingError("no matching staging record")
    source = replace(meta, file=raw.name, frames=(), format=receipt["format"])
    scaled = source.format == "ci16_le" and meta.format == "ci8"
    if (
        (not scaled and source.format != meta.format)
        or meta.samples <= 0
        or (
            raw.stat().st_size != source.sample_bytes * meta.samples
            or len(meta.frames) != (meta.samples + meta.rate_hz - 1) // meta.rate_hz
            or meta.frames[0] != 0
            or any(b <= a for a, b in zip(meta.frames, meta.frames[1:], strict=False))
        )
    ):
        raise RecordingError("sample count or frame index mismatch")
    if file_sha512(data) != info.get("core:sha512"):
        raise RecordingError("archive hash mismatch")
    original = sha512()
    with Reader(folder, source) as plain, Reader(folder, meta) as packed:
        for start in range(0, meta.samples, meta.rate_hz):
            values = plain.raw(start, meta.rate_hz)
            original.update(values.tobytes())
            expected = _scaled(values, meta.scale) if scaled else values
            actual = packed.raw(start, meta.rate_hz)
            if sha512(actual.tobytes()).digest() != sha512(expected.tobytes()).digest():
                raise RecordingError("archive samples do not match raw file")
    if original.hexdigest() != receipt.get("sha512"):
        raise RecordingError("raw file changed")
    if receipt.get("keep") is not False:
        return
    if keep_raw:
        if before != identities():
            raise RecordingError("files changed during verification")
        receipt["keep"] = True
        _publish_meta(folder, meta.name, document)
        return
    # A previous run may have stopped at any sync, even the last directory sync.
    for path in (data, sidecar):
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    sync_folder(folder)
    if before != identities():
        raise RecordingError("files changed during verification")
    raw.unlink()


def export_pair(
    reader: Reader, folder: Path, name: str, annotations: Sequence[Mapping[str, Any]] = ()
) -> Meta:
    """Write a recording as a standard, uncompressed SigMF pair."""
    folder.mkdir(parents=True, exist_ok=True)
    if folder.samefile(reader.folder):
        raise RecordingError("a copy cannot go in the folder that holds the recording")
    meta = replace(
        reader.meta,
        name=name,
        file=f"{name}.sigmf-data",
        frames=(),
        rf_chain=None,
        global_index=None,
        follows="",
    )
    digest = sha512()
    with (folder / meta.file).open("wb") as out:
        for start in range(0, meta.samples, meta.rate_hz):
            raw = reader.raw(start, meta.rate_hz).tobytes()
            out.write(raw)
            digest.update(raw)
    write_meta(
        folder,
        meta,
        annotations,
        dataset_sha512=digest.hexdigest(),
        source_name=reader.meta.name,
        public=True,
    )
    return meta


def write_iq(folder: Path, meta: Meta, iq: NDArray[np.complex64]) -> Meta:
    """Write samples held in memory as a plain recording in meta.format."""
    folder.mkdir(parents=True, exist_ok=True)
    full = FULL_SCALE[meta.format]
    values = iq.astype(np.complex64, copy=False).view(np.float32)
    if meta.format == "cu8":
        data = np.clip(np.rint(values * full + 127.5), 0, 255).astype(np.uint8)
    elif meta.format in ("cf32_le", "cf32_be"):
        data = values.astype(DTYPES[meta.format])
    elif meta.format == "ci32_le":
        data = np.clip(np.rint(values.astype(np.float64) * full), -full, full - 1).astype("<i4")
    else:
        limit = full - 1
        data = np.clip(np.rint(values * full), -limit, limit).astype(DTYPES[meta.format])
    meta = replace(meta, samples=iq.size, full_scale=full, file=f"{meta.name}.sigmf-data")
    with (folder / meta.file).open("wb") as out:
        out.write(data.tobytes())
        out.flush()
        os.fsync(out.fileno())
    write_meta(folder, meta)
    return meta
