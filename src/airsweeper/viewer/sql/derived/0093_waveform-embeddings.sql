-- Derived only. The model space includes the preprocessing version and model SHA-256.
-- A null vector is a deferred attempt, never a neighbour. Refresh removes stale items.
CREATE TABLE signal_embedding (
    recording uuid NOT NULL, key text NOT NULL,
    space text NOT NULL, set_id bigint NOT NULL REFERENCES clip_set ON DELETE CASCADE,
    seal text, clip_hash text, vec public.vector(132),
    tried timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(recording,key),
    FOREIGN KEY(recording,key) REFERENCES unknown_signal ON DELETE CASCADE,
    CHECK ((vec IS NULL) = (clip_hash IS NULL))
);
CREATE INDEX signal_embedding_near ON signal_embedding USING hnsw (vec public.vector_cosine_ops);
CREATE INDEX signal_embedding_set ON signal_embedding(set_id);
