"""Private pass transport. Never open a database or unpickle objects from a share."""

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path

import numpy as np

from . import bundles, checkpoint, decode, progress

IDENTITY_LIMIT = 4096
ROW_LIMIT = 4 << 20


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
    floor = spec["settings"].get("floor_bytes", 0)
    with tempfile.TemporaryFile(dir=staging) as copy:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("invalid pass link")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("invalid pass link") from None
            raise
        with os.fdopen(fd, "rb") as src:
            if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                raise ValueError("invalid pass link")
            while chunk := src.read(1 << 20):
                if shutil.disk_usage(staging).free < floor + len(chunk):
                    raise OSError("pass disk floor")
                copy.write(chunk)
                decode.completed(window=False)
        copy.seek(0)
        if _digest(copy) != answer["digest"]:
            raise ValueError("pass digest mismatch")
        with zipfile.ZipFile(copy) as archive:
            infos = archive.infolist()
            names = set()
            for member in infos:
                if (
                    member.compress_type != zipfile.ZIP_STORED
                    or member.flag_bits & 1
                    or member.compress_size != member.file_size
                    or member.filename in names
                ):
                    raise ValueError("invalid pass member")
                names.add(member.filename)
            if "identity" not in names:
                raise ValueError("invalid pass member")
            identity = archive.getinfo("identity")
            if identity.file_size > IDENTITY_LIMIT:
                raise ValueError("invalid pass member")
            key, actual, part, seconds = json.loads(archive.read(identity))
            if (key, actual, part) != (settings, source, index):
                raise ValueError("pass identity mismatch")
            rows = {}
            for item in infos:
                if item.filename == "identity":
                    continue
                if item.filename.startswith("audio/"):
                    name = checkpoint.plain_name(item.filename.removeprefix("audio/"))
                    folder = staging / "audio"
                    folder.mkdir(mode=0o700, exist_ok=True)
                    if folder.is_symlink():
                        raise ValueError("invalid pass media")
                    total_bytes = 0
                    with tempfile.NamedTemporaryFile(dir=folder) as tmp, archive.open(item) as src:
                        while chunk := src.read(1 << 20):
                            if shutil.disk_usage(folder).free < floor + len(chunk):
                                raise OSError("pass disk floor")
                            tmp.write(chunk)
                            total_bytes += len(chunk)
                            decode.completed(window=False)
                        if total_bytes != item.file_size:
                            raise ValueError("invalid pass member")
                        tmp.flush()
                        try:
                            os.link(tmp.name, folder / name)
                        except FileExistsError:
                            if not checkpoint.valid(folder / name, bundles.sha(Path(tmp.name))):
                                raise ValueError("pass media collision") from None
                    continue
                parts = item.filename.split("/")
                if len(parts) != 3:
                    raise ValueError("invalid pass member")
                kind, request, offset = parts
                if kind not in {"row", "trace"}:
                    raise ValueError("invalid pass member")
                try:
                    req = work.requests[int(request)]
                    position = int(offset)
                except ValueError, IndexError:
                    raise ValueError("invalid pass member") from None
                if kind == "row":
                    if item.file_size > ROW_LIMIT:
                        raise ValueError("invalid pass member")
                    restored = checkpoint.restore(archive.read(item))
                    for _ in checkpoint._files(restored, staging):
                        pass
                    if any(cut.get("sigmf") for cut in restored.cuts):
                        raise ValueError("invalid pass member")
                    if (req, position) in rows:
                        raise ValueError("invalid pass member")
                    rows[req, position] = restored
                elif (
                    kind == "trace"
                    and item.file_size <= neighbours.remaining
                    and req.tuning in neighbours.needed
                ):
                    if (req.tuning, position) in neighbours.traces:
                        raise ValueError("invalid pass member")
                    neighbours.traces[req.tuning, position] = np.frombuffer(
                        archive.read(item), dtype=np.int8
                    )
                    neighbours.remaining -= item.file_size
                else:
                    raise ValueError("invalid pass member")
    return rows, {}, seconds, None, source
