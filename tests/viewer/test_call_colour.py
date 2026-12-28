"""The PostgreSQL call projection of invented decoder output."""

from datetime import UTC, datetime

from airsweeper import listen_search, listen_store
from tests.viewer.data import Recording, servers


def test_dmr_colour_code_import(postgres_template, tmp_path):
    # Old call results may have only the display code, with no explicit colour.
    cases: list[tuple[str, str, int | None, int | None]] = [
        ("dmr", f"CC {value:02d}", None, value) for value in range(10)
    ]
    cases += [
        ("DMR", "CC 7", None, 7),
        ("dmr", "CC 15", None, 15),
        ("dmr", "CC 16", None, None),
        ("dmr", "CC 009", None, None),
        ("dmr", "CC 09 extra", None, None),
        ("p25", "CC 7", None, None),
        ("dmr", "CC 7", 0, 0),
    ]
    made = Recording("call-colour", "EX-Receiver", datetime(2025, 1, 1, tzinfo=UTC), 450_000_000)
    for second, (mode, code, colour, _) in enumerate(cases, start=1):
        fields = {} if colour is None else {"colour": colour}
        made.add("calls", mode, second, code=code, status="no audio", **fields)
    path = tmp_path / "calls.db"
    with listen_store.run(path, {}) as (db, run):
        listen_store.insert(db, run, tmp_path, made.rows, made.source)

    with servers.copy(postgres_template, "call_colour") as dsn, servers.connect(dsn) as pg:
        listen_search.initialise(pg)
        listen_search.sync(pg, path)
        stored = pg.execute(
            "SELECT c.colour FROM radio.call c JOIN radio.event e ON e.id=c.event_id ORDER BY e.t"
        ).fetchall()
    assert stored == [(expected,) for _, _, _, expected in cases], (
        "DMR colour code import returned wrong values"
    )
