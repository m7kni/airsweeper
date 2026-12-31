"""Progress inside a dense recording when the database sorts before LIMIT."""

from dataclasses import replace

from psycopg.conninfo import make_conninfo

from tests.viewer.data import trunked
from tests.viewer.test_edits import World, world

pytest_plugins = ["tests.test_listen_search"]
__all__ = ["world"]


def test_frame_burst_continuation(world: World) -> None:
    made = trunked.recording("ex-burst")
    made.heard("dmr", 0, decoded={"type": "busy"})
    trunked.install(world.pg, world.folder, made, replica=True)
    world.pg.execute("""INSERT INTO radio.event(t,freq_hz,uid,event_key_bytes,recording_id,
            protocol_id,decoder_id,kind,checked,frame_type)
        SELECT t+n*interval '1 millisecond',freq_hz,left(k,32)::uuid,decode(k,'hex'),recording_id,
            protocol_id,decoder_id,kind,checked,'busy' FROM radio.event,
            (SELECT n,encode(sha256(int8send(n)),'hex') k FROM generate_series(1,200000) n) numbers""")
    world.pg.execute("ANALYSE radio.event")
    client = world.browser()
    query = {"view": "frames", "frame": "busy", "protection": "false"}
    first = client.get("/api/v1/trunked/items", params=query).json()
    assert first["after"]
    # Exercise a full sort regardless of whether the planner favours the time index here.
    dsn = make_conninfo(world.settings.read_dsn, options="-c enable_incremental_sort=off")
    world.settings = replace(world.settings, read_dsn=dsn)
    response = world.browser().get(
        "/api/v1/trunked/summary", params={**query, "after": first["after"]}
    )
    assert response.status_code == 200, response.text
    section = response.json()
    assert section["marker"] == first["marker"]
    assert section["after"] and section["events"] > 0
    assert world.pg.execute(
        "SELECT count(*) FROM radio.event WHERE t >= %s AND t < %s",
        (section["searched_back_to"], first["searched_back_to"]),
    ).fetchone() == (section["events"],)
    assert section["breakdown"] == [{"label": "busy", "events": section["events"]}]
