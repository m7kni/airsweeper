-- Private to the search database. Neither documents nor viewer edits carry voice data.
CREATE TABLE radio.voice_policy (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0,
    enabled boolean NOT NULL DEFAULT true,
    exclude_hz bigint[] NOT NULL DEFAULT '{}',
    exclude_protocols text[] NOT NULL DEFAULT '{}',
    configured boolean NOT NULL DEFAULT true,
    blocked_hz bigint[] NOT NULL DEFAULT '{}',
    blocked_protocols text[] NOT NULL DEFAULT '{}'
);
INSERT INTO radio.voice_policy DEFAULT VALUES;

CREATE TABLE radio.voice_profile (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    freq_hz bigint NOT NULL, protocol text NOT NULL, model text NOT NULL,
    name text CHECK (length(name) BETWEEN 1 AND 80),
    exemplar halfvec(256) NOT NULL
);
CREATE INDEX voice_partition ON radio.voice_profile(freq_hz,protocol,model);
CREATE INDEX voice_near ON radio.voice_profile USING hnsw(exemplar halfvec_cosine_ops);

-- Group identifiers change on regrouping. Attach to the original call and check the group on read.
CREATE TABLE radio.voice_turn (
    event_id bigint NOT NULL REFERENCES radio.call(event_id) ON DELETE CASCADE,
    ordinal integer NOT NULL, conversation text NOT NULL, model text NOT NULL,
    label text, first_sample integer, stop_sample integer,
    profile uuid REFERENCES radio.voice_profile ON DELETE SET NULL,
    PRIMARY KEY(event_id,ordinal),
    CHECK ((first_sample IS NULL) = (stop_sample IS NULL)),
    CHECK (first_sample >= 0 AND stop_sample > first_sample)
);
CREATE INDEX voice_members ON radio.voice_turn(profile) WHERE profile IS NOT NULL;

-- A reload can remove the old turns before a profile is deleted. Keep just the
-- recording and time covered by each match, independently of the current call rows.
CREATE TABLE radio.voice_source (
    recording uuid NOT NULL, span tstzrange NOT NULL,
    profile uuid REFERENCES radio.voice_profile ON DELETE SET NULL,
    UNIQUE(recording,span,profile)
);
CREATE INDEX voice_source_profile ON radio.voice_source(profile) WHERE profile IS NOT NULL;

CREATE FUNCTION radio.voice_span(t timestamptz, seconds real, audio_seconds real)
RETURNS tstzrange LANGUAGE sql STABLE AS $$
    SELECT tstzrange(t, t + greatest(seconds,audio_seconds,0.000001) * interval '1 second', '[)')
$$;

CREATE FUNCTION radio.remember_voice_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO radio.voice_source(recording,span,profile)
    SELECT r.uid,radio.voice_span(e.t,e.seconds,c.audio_seconds),NEW.profile
    FROM radio.event e JOIN radio.recording r ON r.id=e.recording_id
    JOIN radio.call c ON c.event_id=e.id WHERE e.id=NEW.event_id
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END
$$;
CREATE TRIGGER remember_voice_source AFTER INSERT ON radio.voice_turn
FOR EACH ROW WHEN (NEW.profile IS NOT NULL) EXECUTE FUNCTION radio.remember_voice_source();

-- The foreign key clears the link on deletion. No voice data remains in the mark.
CREATE VIEW radio.voice_forgotten AS
    SELECT DISTINCT recording,span FROM radio.voice_source WHERE profile IS NULL;
