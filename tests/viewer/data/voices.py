"""Invented profile rows only, on the dedicated replica schema."""


def prepare(pg):
    assert pg.execute("SELECT count(*) FROM radio.voice_policy").fetchone() == (1,)


def seed(pg, key):
    """Attach one named-profile candidate and a separate short turn to a clear call."""
    vector = [1] + [0] * 255
    return pg.execute(
        """WITH target AS (
        SELECT e.id,e.freq_hz,p.name,m.conversation FROM radio.event e
        JOIN radio.protocol p ON p.id=e.protocol_id JOIN radio.conversation_members m ON m.call=e.id
        WHERE e.event_key=%s), profile AS (
        INSERT INTO radio.voice_profile(freq_hz,protocol,model,exemplar)
        SELECT freq_hz,name,'fixture',%s::halfvec FROM target RETURNING id)
        INSERT INTO radio.voice_turn(event_id,ordinal,conversation,model,label,first_sample,stop_sample,profile)
        SELECT t.id,i,t.conversation,'fixture','speaker '||i,48000*(i-1),48000*i,
            CASE WHEN i=1 THEN profile.id END FROM target t,profile,generate_series(1,2) i
        RETURNING profile""",
        (key, str(vector)),
    ).fetchall()
