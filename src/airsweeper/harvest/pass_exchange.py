"""Private pass transport. Never open a database or unpickle objects from a share."""

import hashlib
import json
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

import numpy as np

from . import bundles, checkpoint, decode, progress


def location(target, attempt, part, generation):
    return target.parent / ".passes" / f"{attempt}-{part}-{generation}.zip"


def _identity(staging):
    return progress.read(staging / "settings.json")["key"]


def _digest(stream):
    # A large shared-folder readback can take longer than the idle budget.
    # Account for completed chunks, never time spent waiting for the next one.
    digest = hashlib.sha256()
    while chunk := stream.read(1 << 20):
        digest.update(chunk)
        decode.completed(window=False)
    return digest.hexdigest()


def publish(root, staging, work, rows, seconds, neighbours, source):
    """Seal one private bank. Only its digest goes to the supervisor."""
    spec = progress.read(root / "attempt.json")
    lease = spec["lease"]
    if source != lease["source"] or _identity(staging) != lease["settings"]:
        raise ValueError("pass identity mismatch")
    dest = location(Path(spec["target"]), lease["attempt"], lease["part"], lease["generation"])
    if not Path(spec["settings"]["results"]).is_dir():
        raise OSError("result mount unavailable")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if dest.parent.is_symlink() or dest.parent.stat().st_mode & 0o077:
        raise ValueError("private pass directory required")
    indices = {r: i for i, r in enumerate(work.requests)}
    tunes = {r.tuning: i for r, i in indices.items()}
    with tempfile.TemporaryFile(dir=staging) as out:
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(
                "identity", json.dumps([lease["settings"], source, lease["part"], seconds])
            )
            files = set()
            for (req, minute), row in rows.items():
                archive.writestr(
                    f"row/{indices[req]}/{minute}", json.dumps(vars(row), allow_nan=False)
                )
                files.update(checkpoint._files(row, staging))
            for file in files:
                if file.is_symlink() or file.parent != staging / "audio":
                    raise ValueError("invalid pass media")
                archive.write(file, "audio/" + file.name)
            for (tune, first), trace in neighbours.traces.items():
                archive.writestr(f"trace/{tunes[tune]}/{first}", memoryview(trace))
        out.seek(0)
        digest = _digest(out)
        out.seek(0)
        with tempfile.NamedTemporaryFile(dir=dest.parent) as upload:
            while chunk := out.read(1 << 20):
                if shutil.disk_usage(dest.parent).free < spec["settings"][
                    "result_floor_bytes"
                ] + len(chunk):
                    raise OSError("pass disk floor")
                upload.write(chunk)
                decode.completed(window=False)
            upload.flush()
            os.fsync(upload.fileno())
            with Path(upload.name).open("rb") as readback:
                if _digest(readback) != digest:
                    raise ValueError("pass digest mismatch")
            # A kill between linking and reporting must leave cleanup evidence,
            # not an accepted receipt. Bind the intent to this upload's inode so
            # a failed exclusive link cannot authorise removing a pre-existing file.
            info = os.fstat(upload.fileno())
            progress.write(
                root / "pending.json",
                {"digest": digest, "device": info.st_dev, "inode": info.st_ino},
            )
            bundles.sync_folder(root)
            os.link(upload.name, dest)
            bundles.sync_folder(dest.parent)
    os.replace(root / "pending.json", root / "receipt.json")
    bundles.sync_folder(root)


def receive(root, staging, work, index, total, source, neighbours, saved):
    """Wait for the parent reservation or restore a verified helper receipt."""
    settings = _identity(staging)
    progress.write(
        root / "request.json",
        {
            "part": index,
            "total": total,
            "source": source,
            "settings": settings,
            "saved": checkpoint.completed_parts() if index == 2 else [],
        },
    )
    while (answer := progress.read(root / "answer.json")).get("part") != index:
        time.sleep(0.05)
    if answer.get("error"):
        raise ValueError("changed pass settings")
    if saved or not answer["digest"]:
        return saved
    spec = progress.read(root / "attempt.json")
    path = location(Path(spec["target"]), answer["artifact"], index, answer["generation"])
    with tempfile.TemporaryFile(dir=staging) as copy:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("invalid pass link")
        with path.open("rb") as src:
            while chunk := src.read(1 << 20):
                if shutil.disk_usage(staging).free < spec["settings"].get("floor_bytes", 0) + len(
                    chunk
                ):
                    raise OSError("pass disk floor")
                copy.write(chunk)
                decode.completed(window=False)
        copy.seek(0)
        if _digest(copy) != answer["digest"]:
            raise ValueError("pass digest mismatch")
        with zipfile.ZipFile(copy) as archive:
            key, actual, part, seconds = json.loads(archive.read("identity"))
            if (key, actual, part) != (settings, source, index):
                raise ValueError("pass identity mismatch")
            rows = {}
            for item in archive.infolist():
                if item.filename == "identity":
                    continue
                if item.filename.startswith("audio/"):
                    name = item.filename.removeprefix("audio/")
                    if not name or Path(name).name != name:
                        raise ValueError("invalid pass media")
                    folder = staging / "audio"
                    folder.mkdir(mode=0o700, exist_ok=True)
                    with tempfile.NamedTemporaryFile(dir=folder) as tmp, archive.open(item) as src:
                        while chunk := src.read(1 << 20):
                            tmp.write(chunk)
                            decode.completed(window=False)
                        tmp.flush()
                        try:
                            os.link(tmp.name, folder / name)
                        except FileExistsError:
                            if not checkpoint.valid(folder / name, bundles.sha(Path(tmp.name))):
                                raise ValueError("pass media collision") from None
                    continue
                kind, request, offset = item.filename.split("/")
                req = work.requests[int(request)]
                if kind == "row":
                    rows[req, int(offset)] = checkpoint.restore(archive.read(item))
                elif (
                    kind == "trace"
                    and item.file_size <= neighbours.remaining
                    and req.tuning in neighbours.needed
                ):
                    neighbours.traces[req.tuning, int(offset)] = np.frombuffer(
                        archive.read(item), dtype=np.int8
                    )
                    neighbours.remaining -= item.file_size
                else:
                    raise ValueError("invalid pass member")
    return rows, {}, seconds, None, source
