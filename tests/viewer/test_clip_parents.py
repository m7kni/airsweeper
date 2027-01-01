"""A clip is a separate result, with an explicit link to its original recording."""

import uuid
from datetime import timedelta

import numpy as np
import pytest

from airsweeper import listen_dmr, listen_search, listen_store
from airsweeper.harvest import replica, store
from airsweeper.synth.dmr_data import packet
from tests.viewer import data
from tests.viewer.test_edits import digest, world
from tests.viewer.test_explained import URL
from tests.viewer.test_media_catalogue import CENTRE, RATE, START, Made, Shelf, shelf
from tests.viewer.test_refresh import catch_up, remove

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["shelf", "world"]

HZ = CENTRE + 5000


def energy(second, width=12500):
    return (
        "",
        "observations",
        "unknown",
        HZ,
        second,
        {"width_hz": width, "duration_s": 0.1, "snr_db": 20, "timing": "energy"},
    )


def result(shelf, clip, folder, rows, version="1", *, single=False):
    source = {
        "path": str(folder / "clips" / f"{clip.key}.sigmf-data.zst"),
        "uid": digest("clip"),
        "start": (START + timedelta(seconds=clip.start)).isoformat(),
        "seconds": clip.seconds,
        "hz": clip.centre,
        "fs": clip.rate,
    }
    folder = shelf.world.folder / f"clip-{version}"
    path = folder / "harvest.db"
    with store.connect(folder, {}) as (db, run):
        found = []
        for second, kind, protocol, fields in rows:
            row = {
                "utc": (START + timedelta(seconds=clip.start + second)).isoformat(),
                "sample_offset": round(second * clip.rate),
                "frequency_hz": HZ,
                "mode": protocol,
                "width_hz": 12500,
                "duration_s": 0.1,
                "decoder": "packet-" + protocol,
            }
            if kind == "messages" and not ({"passed", "check"} & fields.keys()):
                row.update(passed=True, check="example")
            found.append((kind, row | fields))
        listen_store.insert(db, run, data.AUDIO, found, source)
    if single:
        pg = shelf.world.pg
        replica.clips(pg, "example", path)
        replica.compare(pg, {}, "example", None, path)
        return
    listen_search.sync(
        shelf.world.pg,
        path,
        owner=digest("owner clip"),
        part="events",
        digest=digest("seal" + version),
    )


def test_witness_tracks_clip_load_replacement_and_removal(shelf: Shelf):
    shelf.load(energy(1), energy(11), energy(12, 40000), energy(13), energy(14))
    clip = Made(10, 5, centre=HZ, rate=64000, width=50000)
    folder = shelf.write([clip])
    assert shelf.read()
    catch_up(shelf.world)
    client = shelf.world.browser()
    assert not client.get(URL).json()["explained"]
    checked = (1, "messages", "dmr", {})
    measured = {"timing": "measurement"}
    result(
        shelf,
        clip,
        folder,
        [
            checked,
            (
                2,
                "messages",
                "polled-20000",
                measured
                | {
                    "width_hz": 40000,
                    "passed": None,
                    "partial_decode": {
                        "reason": "repeat_only",
                        "corrected": 0,
                        "fields": ["symbol_rate"],
                    },
                    "decoded": {
                        "frame_hex": "00aa",
                        "frame_bits": 114,
                        "symbol_rate": 20000,
                        "blank": True,
                    },
                },
            ),
            (3, "observations", "qam-10000", measured),
            (4, "observations", "qam-10000", {"timing": "window"}),
        ],
    )
    catch_up(shelf.world)
    items = client.get(URL, params={"explained": 1}).json()["items"]
    assert [r.get("overlap", {}).get("reason") for r in items] == [
        None,
        "measured",
        "measured",
        "overlap",
        None,
    ]
    for row in items[1:4]:
        match = row["overlap"]
        assert match["recording"] == digest("clip")[:32] != row["recording"]
        assert (
            client.get(
                "/api/v1/items/" + match["key"], params={"recording": match["recording"]}
            ).status_code
            == 200
        )
    result(shelf, clip, folder, [(4, *checked[1:])], "2")
    catch_up(shelf.world)
    items = client.get(URL, params={"explained": 1}).json()["items"]
    assert ["overlap" in i for i in items] == [True, False, False, False, False]
    remove(shelf.world, "clip")
    catch_up(shelf.world)
    assert not client.get(URL).json()["explained"]


def test_late_catalogue_and_wrong_attempt(shelf: Shelf):
    shelf.load(energy(11))
    clip = Made(10, 2, centre=HZ)
    folder = shelf.write([clip])
    result(shelf, clip, folder, [(1, "messages", "dmr", {})])
    catch_up(shelf.world)
    client = shelf.world.browser()
    assert not client.get(URL).json()["explained"]
    assert shelf.read()
    catch_up(shelf.world)
    assert client.get(URL).json()["explained"][0]["protocol"] == "dmr"
    shelf.write([clip], attempt=2)
    assert shelf.read()
    catch_up(shelf.world)
    assert not client.get(URL).json()["explained"]


def test_repeat_reader_counts_only_new_transmissions(shelf: Shelf):
    call = {"decoder": "packet-dmr", "seconds": 0.4, "status": "no audio", "slot": 1}
    page = {"decoder": "packet-flex", "duration_s": 0.1}
    shelf.load(
        ("", "calls", "dmr", HZ, 11, call), ("EX-one", "messages", "flex", HZ, 12, page), energy(13)
    )
    clip = Made(10, 5, centre=HZ)
    folder = shelf.write([clip])
    assert shelf.read()
    repeated = {"decoded": {"text": "EX-one"}}
    result(
        shelf,
        clip,
        folder,
        [
            (1.0002, "calls", "dmr", call),
            (2, "messages", "flex", repeated),
            (3.0002, "observations", "unknown", {"timing": "energy", "snr_db": 25}),
            (4, "messages", "flex", repeated),
        ],
        single=True,
    )
    catch_up(shelf.world)
    replica.refresh(shelf.world.pg, "test")
    assert shelf.world.pg.execute("SELECT count(*) FROM radio.conversation_members").fetchone() == (
        1,
    )
    assert shelf.world.pg.execute(
        "SELECT kind::text,sum(events) FROM radio.recording_activity GROUP BY 1 ORDER BY 1"
    ).fetchall() == [("call", 1), ("message", 2), ("signal", 1)]
    assert shelf.world.pg.execute(
        "SELECT kind,sum(events) FROM viewer_derived.channel GROUP BY 1 ORDER BY 1"
    ).fetchall() == [("call", 1), ("message", 2), ("signal", 1)]
    assert [r["recording"] for r in shelf.world.browser().get(URL).json()["items"]] == [
        shelf.recording().hex
    ]


def data_packet(*lost):
    """What the reader keeps of one invented packet without a text. A lost burst ends it early."""
    iq = packet(
        np.random.default_rng(23), confirmed=True, service=(4012, b"\x01\x02", False), lost=lost
    )
    [(_, _, fields)] = listen_dmr.read(iq, 48000)[0]
    assert "text" not in fields
    return {"decoder": "packet-dmr", "duration_s": 0.1, "decoded": {"text": None} | fields}


@pytest.mark.parametrize(
    ("before", "after", "kept"),
    [
        ((2,), (), 1),  # the clip has the message, its original only the header
        ((2,), (2,), 0),
        ((), (), 0),
        ((), (2,), 0),
    ],
)
def test_a_packet_completed_by_a_clip_is_no_repeat(shelf: Shelf, before, after, kept):
    original, again = data_packet(*before), data_packet(*after)
    assert original["decoded"]["frame_hex"] == again["decoded"]["frame_hex"]
    shelf.load(("", "messages", "dmr", HZ, 11, original))
    clip = Made(10, 5, centre=HZ)
    folder = shelf.write([clip])
    assert shelf.read()
    result(shelf, clip, folder, [(1, "messages", "dmr", again)], single=True)
    assert (
        shelf.world.pg.execute(
            """SELECT e.fields->'decoded'->>'payload_state' FROM radio.event e
        JOIN radio.recording r ON r.id=e.recording_id WHERE r.uid::text=%s""",
            (str(uuid.UUID(hex=digest("clip")[:32])),),
        ).fetchall()
        == [("complete",)] * kept
    )


def test_checked_clip_vetoes_both_clocks_until_removed(shelf: Shelf):
    # A clock harmonic and a receiver line, both beside the clip's tuning.
    shelf.load(
        *[
            (
                "",
                "observations",
                "unknown",
                hz,
                0,
                {
                    "width_hz": 2000,
                    "duration_s": 60,
                    "snr_db": 20,
                    "timing": "energy",
                    "modulation": "carrier",
                },
            )
            for hz in (CENTRE, CENTRE + RATE // 10)
        ]
    )
    clip = Made(10, 2, centre=HZ, rate=64000, width=50000)
    folder = shelf.write([clip])
    assert shelf.read()
    client = shelf.world.browser()

    def reasons():
        catch_up(shelf.world)
        items = client.get(URL, params={"explained": 1}).json()["items"]
        return {item["freq_hz"]: item.get("overlap", {}).get("reason") for item in items}

    clocks = {CENTRE: "steady", CENTRE + RATE // 10: "receiver"}
    assert reasons() == clocks
    # A wide checked message cannot be a direct narrow overlap.
    result(shelf, clip, folder, [(1, "messages", "dmr", {"width_hz": 40000})])
    assert reasons() == dict.fromkeys(clocks)
    remove(shelf.world, "clip")
    assert reasons() == clocks


def test_clip_measurement_outranks_a_packet_but_not_a_checked_overlap(shelf: Shelf):
    shelf.load(energy(11), energy(12), energy(13))
    clip = Made(10, 5, centre=HZ, rate=64000, width=50000)
    folder = shelf.write([clip])
    assert shelf.read()
    result(
        shelf,
        clip,
        folder,
        [
            (1, "messages", "dmr", {"frequency_hz": HZ + 1000}),
            *(
                (second, "observations", "qam-10000", {"timing": "measurement"})
                for second in (1, 2)
            ),
            *((second, "messages", "si443x", {"frequency_hz": HZ + 12500}) for second in (1, 2, 3)),
        ],
    )
    catch_up(shelf.world)
    items = shelf.world.browser().get(URL, params={"explained": 1}).json()["items"]
    matches = [i["overlap"] for i in reversed(items)]
    assert [m["reason"] for m in matches] == ["overlap", "measured", "packet"]
    assert all(m["recording"] == digest("clip")[:32] and m["clock"] is None for m in matches)
