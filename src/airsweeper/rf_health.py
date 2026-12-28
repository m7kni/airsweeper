"""Opt-in RF summaries for a Prometheus textfile collector, separate from job telemetry."""

from __future__ import annotations

import math
import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

from airsweeper.catalogue import Catalogue
from airsweeper.detectors.artefact import CLIPPED

type SliceKey = tuple[int, int, int, int, float | None, int]


class RFHealth:
    """Publish the latest aggregate for each local radio and comparable tuning."""

    def __init__(self) -> None:
        directory = os.getenv("AIRSWEEPER_RF_HEALTH_DIR")
        self.directory = Path(directory) if directory else None
        self.slots: dict[SliceKey, int] = {}
        self.counts: dict[int, int] = defaultdict(int)
        self.latest = 0
        self.warned = False

    def _slot(self, catalogue: Catalogue, key: SliceKey) -> int:
        if key not in self.slots:
            # The catalogue keeps recording rows even when samples are removed.
            # Order by first insertion so new tunings never renumber older slots.
            for row in catalogue.db.execute(
                "SELECT radio, centre_hz, rate_hz, usable_hz, gain, synthetic, max(id)"
                " FROM recording WHERE id > ?"
                " GROUP BY radio, centre_hz, rate_hz, usable_hz, gain, synthetic ORDER BY min(id)",
                (self.latest,),
            ):
                self.latest = max(self.latest, row[6])
                tuning: SliceKey = tuple(row[:6])
                if tuning not in self.slots:
                    self.counts[row[0]] += 1
                    self.slots[tuning] = self.counts[row[0]]
        return self.slots[key]

    def publish(self, catalogue: Catalogue, recording: int, *, analysed: bool = False) -> None:
        directory = self.directory
        if directory is None:
            return
        row = catalogue.db.execute(
            "SELECT radio, centre_hz, rate_hz, usable_hz, gain, synthetic,"
            " unixepoch(start, 'subsec') + seconds AS ended, dropped, floor_db, clip"
            " FROM recording LEFT JOIN analysis ON recording.id = analysis.recording"
            " WHERE recording.id = ?",
            (recording,),
        ).fetchone()
        if row is None or row["ended"] is None:
            return
        key: SliceKey = tuple(row[:6])
        radio, slice_ = key[0], self._slot(catalogue, key)
        labels = f'{{radio_slot="{radio}",slice_slot="{slice_}"}}'
        values: dict[str, int | float]
        if analysed:
            floor, clip = row["floor_db"], row["clip"]
            if floor is None or clip is None or not (math.isfinite(floor) and math.isfinite(clip)):
                return
            values = {"floor_db": floor, "clip": clip, "overload": int(clip > CLIPPED)}
            stage, clock = "analysis", "floor_timestamp_seconds"
        else:
            dropped = row["dropped"]
            values = {"dropped": dropped} if type(dropped) is int and dropped >= 0 else {}
            stage, clock = "capture", "capture_timestamp_seconds"
        target = directory / f"airsweeper-rf-{radio}-{slice_}-{stage}.prom"
        try:
            self._write(target, labels, values, clock, row["ended"])
        except OSError:
            if not self.warned:
                print("Could not write RF health metrics", file=sys.stderr)
                self.warned = True

    @staticmethod
    def _write(
        target: Path, labels: str, values: dict[str, int | float], clock: str, ended: float
    ) -> None:
        try:
            # The last value is the capture time, not when analysis happened.
            last = target.read_text(encoding="ascii").rpartition(" ")[2]
            if ended <= float(last):
                return
        except FileNotFoundError, ValueError:
            pass
        values[clock] = ended
        data = "".join(
            f"# TYPE airsweeper_rf_{name} gauge\nairsweeper_rf_{name}{labels} {value}\n"
            for name, value in values.items()
        )
        with tempfile.NamedTemporaryFile(dir=target.parent, delete_on_close=False) as draft:
            draft.write(data.encode("ascii"))
            draft.close()
            temporary = Path(draft.name)
            temporary.chmod(0o644)
            temporary.replace(target)
