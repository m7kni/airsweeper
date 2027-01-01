"""Write recordings that continue each other, sample by sample, as one recording."""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import numpy as np

from airsweeper.sigmf import Meta, Reader, RecordingError, read_meta, sync_folder, write_meta

ENDING = ".sigmf-meta"


def _chains(paths: Sequence[Path]) -> list[list[tuple[Path, Meta]]]:
    """Group by the link that the recorder wrote. Clock times are too coarse to prove that nothing is missing."""
    sidecars: dict[str, Path] = {}
    for path in paths:
        for sidecar in sorted(path.glob(f"*{ENDING}")) if path.is_dir() else [path]:
            if not sidecar.name.endswith(ENDING):
                raise RecordingError(f"{sidecar.name}: give the {ENDING} file or its folder")
            known = sidecars.setdefault(sidecar.name, sidecar)
            if known.absolute() != sidecar.absolute():
                raise RecordingError(f"{sidecar.name} was given twice")
    metas = {
        meta.name: (path.parent, meta)
        for path in sidecars.values()
        if not (meta := read_meta(path, allow_missing_data=True)).removed
    }
    following: dict[str, str] = {}
    for name, (_, meta) in metas.items():
        if meta.follows in metas and following.setdefault(meta.follows, name) != name:
            raise RecordingError(f"two recordings say that they follow {meta.follows}")
    chains = []
    for name, (_, meta) in metas.items():
        if meta.follows in metas or name not in following:
            continue
        chain = [metas[name]]
        while (name := following.get(name, "")) and metas[name] not in chain:
            chain.append(metas[name])
        chains.append(chain)
    return chains


def _joined(chain: Sequence[tuple[Path, Meta]]) -> Meta:
    metas = [meta for _, meta in chain]
    first = metas[0]
    for meta in metas[1:]:
        if (meta.rate_hz, meta.centre_hz, meta.radio) != (
            first.rate_hz,
            first.centre_hz,
            first.radio,
        ):
            raise RecordingError(f"{meta.name} has another frequency, rate or radio")
    gaps: list[tuple[int, int]] = []
    begin = 0
    for meta in metas:
        gaps += [(begin + at, count) for at, count in meta.gaps]
        begin += meta.samples
    losses = [meta.dropped for meta in metas]
    # The analysis can store each recording in 8 bits with a scale of its own.
    short = {meta.format for meta in metas} <= {"ci8", "ci16_le"}
    even = len({(meta.format, meta.scale, meta.full_scale) for meta in metas}) == 1
    if even:
        sort = (first.format, first.scale, first.full_scale)
    elif short and len({meta.full_scale for meta in metas}) == 1:
        sort = ("ci16_le", 1.0, first.full_scale)
    else:
        sort = ("cf32_le", 1.0, 1.0)
    name = f"{first.name}-joined"
    return replace(
        first,
        name=name,
        file=f"{name}.sigmf-data",
        samples=begin,
        format=sort[0],
        scale=sort[1],
        full_scale=sort[2],
        scale_reason=first.scale_reason if even else "",
        frames=(),
        gaps=tuple(gaps),
        dropped=None if None in losses else sum(loss or 0 for loss in losses),
    )


def join(paths: Sequence[Path], out: Path) -> Iterator[tuple[Meta, int]]:
    """Write one file for each unbroken series, without changing the originals."""
    chains = _chains(paths)
    if not chains:
        raise RecordingError("no two of these recordings follow each other without a break")
    out.mkdir(parents=True, exist_ok=True)
    for chain in chains:
        made = _joined(chain)
        target = out / made.file
        same = all(
            (meta.format, meta.scale, meta.full_scale) == (made.format, made.scale, made.full_scale)
            for _, meta in chain
        )
        with target.open("xb") as handle:
            try:
                for folder, meta in chain:
                    with closing(Reader(folder, meta)) as reader:
                        for start in range(0, meta.samples, meta.rate_hz):
                            if same:
                                handle.write(reader.raw(start, meta.rate_hz).tobytes())
                                continue
                            values = reader.read(start, meta.rate_hz).view(np.float32)
                            if made.format == "ci16_le":
                                values = np.clip(np.rint(values * made.full_scale), -32768, 32767)
                            handle.write(
                                values.astype("<i2" if made.format == "ci16_le" else "<f4")
                            )
                handle.flush()
                os.fsync(handle.fileno())
                write_meta(out, made)
            except BaseException:
                target.unlink()
                raise
        sync_folder(out)
        yield made, len(chain)
