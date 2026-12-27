"""Invented conversations for the calls screen, on one summer evening. London was one hour ahead of UTC.

The main one has four calls. The search range starts at 18:00 local time, between the second and the
third. The third says "lantern". A second receiver heard the second call too, and nothing was stored
of the fourth. Two calls lie on either side of local midnight.
"""

from __future__ import annotations

from datetime import UTC, datetime

from tests.viewer.data import Recording

DAY = datetime(2025, 7, 11, 9, tzinfo=UTC)  # "now", on the day after
SIX = datetime(2025, 7, 10, 17, tzinfo=UTC)  # 18:00 local time
MIDNIGHT = datetime(2025, 7, 10, 23, tzinfo=UTC)
CHANNEL = 451_000_000
GROUP = "EX-TG-Lamp"
WORDS = "bring the lantern to EX-Mill"
_GROUP = {"slot": 1, "code": "CC 3", "talkgroup": GROUP, "group": True, "status": "audio"}


def _at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2025, 7, day, hour, minute, tzinfo=UTC)


def lamp(second: float, name: str, **row) -> dict:
    """A call to the group of the main conversation, at a second of its first recording."""
    return {"second": second, "file": f"ex-lamp-{name}.mp3", "seconds": 4, **_GROUP, **row}


def recordings(*earlier: dict) -> list[Recording]:
    """Everything. "earlier" adds calls to the first recording, as a better decoder does."""
    talk = Recording("talk", "EX-Receiver-1", _at(16, 59), CHANNEL)
    for row in (
        *earlier,
        lamp(50, "one", source="EX-301"),
        lamp(55, "two", source="EX-302"),
        lamp(61, "three", source="EX-301"),
        lamp(67, "four", source="EX-302", file=""),
    ):
        talk.add("calls", "dmr", **row)
    talk.add("calls", "dmr", 300, 2, slot=2, code="CC 5", source="EX-303", talkgroup="EX-TG-Shut",
             group=True, seconds=9, status="encrypted-skip", encrypted=True, file="")  # fmt: skip
    talk.add("calls", "dmr", 600, 4, slot=1, code="CC 3", status="failed")
    copy = Recording("talk-copy", "EX-Receiver-2", _at(16, 59), CHANNEL)
    copy.add("calls", "dmr", **lamp(55.05, "copy", source="EX-302"))
    night = Recording("night", "EX-Receiver-1", _at(22, 30), CHANNEL)
    for second, name in ((1790, "late"), (1802, "early")):
        night.add("calls", "nfm", second, 8, seconds=8, status="audio", file=f"ex-night-{name}.mp3")
    return [talk, copy, night]


def tuned() -> Recording:
    """Two transmissions of one conversation, each found at three tunings of the same signal."""
    made = Recording("tuned", "EX-Receiver-1", _at(19), CHANNEL + 100_000)
    for second, source, name in ((10, "EX-501", "first"), (16, "EX-502", "second")):
        for step, snr in ((0, 9), (400, 21), (900, 12)):
            row = {**_GROUP, "talkgroup": "EX-TG-Tuned", "seconds": 4, "snr_db": snr}
            made.add("calls", "dmr", second, 4, source=source, file=f"ex-tuned-{name}-{step}.mp3",
                     frequency_hz=CHANNEL + 100_000 + step, **row)  # fmt: skip
    return made


def tuned_words(pg, keys: dict[str, str]) -> None:
    """Two tunings disagree with the preferred one, then all three disagree."""
    for turn, texts in (
        ("first", ("Polish the bowl.", "Polish the bell.", "polish the bowl")),
        ("second", ("Lower the sail.", "Lower the rail.", "Lower the pail.")),
    ):
        for step, text in zip((0, 400, 900), texts, strict=True):
            pg.execute(
                """INSERT INTO radio.transcript(event_key,model,version,state,text,attempts,
                priority,settings,run_started,source,digest)
                VALUES(%s,'model-a','1','done',%s,1,1,'{}',now(),'example','example')""",
                (keys[f"ex-tuned-{turn}-{step}.mp3"], text),
            )


def long(number: int = 450, first: int = 10) -> Recording:
    """One conversation that is too long for one reply. Every call has 2 seconds, then a pause of 2."""
    made = Recording("long", "EX-Receiver-1", _at(20), CHANNEL)
    for i in range(number):
        row = {**_GROUP, "talkgroup": "EX-TG-Long", "seconds": 2, "file": f"ex-long-{i}.mp3"}
        made.add("calls", "dmr", first + i * 4, 12, source=f"EX-4{i % 2}", **row)
    return made


def transcripts(pg, keys: dict[str, str]) -> None:
    """One automatic text in each state. "keys" is the key of a call by the name of its file."""
    pg.execute(
        """INSERT INTO radio.transcript_model(model,version,settings,run_started,source)
        VALUES('model-a','1','{}',now(),'example')"""
    )
    for name, state, text in (
        ("ex-lamp-one.mp3", "failed", None),
        ("ex-lamp-three.mp3", "done", WORDS),
        ("ex-night-late.mp3", "no speech", None),
    ):
        if name in keys:
            pg.execute(
                """INSERT INTO radio.transcript(event_key,model,version,state,text,failure,attempts,
                priority,settings,run_started,source,digest)
                VALUES(%s,'model-a','1',%s,%s,%s,1,1,'{}',now(),'example','example')""",
                (keys[name], state, text, "timeout" if state == "failed" else None),
            )
