"""Five invented Saturdays across the spring clock change."""

from datetime import UTC, datetime, timedelta

from tests.viewer.data import Recording

START = datetime(2026, 4, 11, 18, tzinfo=UTC)
HZ = 150_000_000


def weeks(*, full: bool = False) -> list[Recording]:
    recordings = []
    for week, minutes in enumerate((120, 30, 60, 90, 60)):
        rec = Recording(f"evening-{week}", "EX-A", START - timedelta(weeks=week), HZ, minutes)
        if full:
            rec.minutes = 360
            rec.start = rec.start.replace(hour=17 if week < 2 else 18)
        # EX-1 rises from one to four per hour. EX-2 is steady at two.
        # EX-3 is new and EX-4 rises from one to two.
        for channel, n in enumerate(
            (8 if not week else 1, minutes // 30, 6 if not week else 0, 4 if not week else 1)
        ):
            for i in range(n):
                rec.heard(
                    "dmr",
                    10 + channel * 100 + i,
                    channel=channel,
                    decoded={"text": f"example {channel} {i}", "source": f"EX-{channel + 1}"},
                )
        recordings.append(rec)
    return recordings
