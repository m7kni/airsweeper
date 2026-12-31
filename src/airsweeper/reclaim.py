"""Automatic reclamation policy for the recorder and analyser."""

from __future__ import annotations

from airsweeper.catalogue import Catalogue
from airsweeper.config import Config
from airsweeper.storage import Folder, _remove, lacks_room


def remove_oldest(folder: Folder, config: Config, catalogue: Catalogue, wanted: float = 0) -> int:
    """Only when the user asked for it: make room for wanted bytes by deleting the oldest analysed samples."""
    count = 0
    while config.storage.delete_oldest and lacks_room(folder, config, wanted, paused=True):
        with catalogue.transaction():
            # Another recorder may already have made room while we waited for the write lock.
            if not lacks_room(folder, config, wanted, paused=True):
                break
            rows = catalogue.rows(
                "SELECT id, start_utc(start) AS at FROM recording WHERE state = 'done'"
                " ORDER BY at NULLS LAST, id LIMIT 1"
            )
            if not rows or rows[0]["at"] is None:
                break
            if config.storage.require_loss_report:
                from airsweeper.loss import report

                # Never reuse a preview or skip a blocked recording to delete a newer one.
                if not report(folder, catalogue.db, rows[0]["id"]).passed:
                    break
            _remove(folder, catalogue, rows[0]["id"])
        count += 1
    return count
