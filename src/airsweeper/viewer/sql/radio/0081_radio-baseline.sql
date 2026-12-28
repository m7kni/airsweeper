-- Why a signal has a row: a detector named it, structure was measured, or only strong energy.
ALTER TABLE signal_shape ADD COLUMN occupied_hz real, ADD COLUMN line_hz real,
    ADD COLUMN layout text, ADD COLUMN evidence text
    CHECK(evidence IN ('named','structured','strong'));
COMMENT ON TABLE event IS NULL;
