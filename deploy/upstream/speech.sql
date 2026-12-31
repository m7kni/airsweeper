-- Apply as the administrator after the first load and viewer migration.
-- For this example's SQLite search copy, not the shared harvest schema.
BEGIN;
GRANT CONNECT ON DATABASE search TO radio_speech;
GRANT USAGE ON SCHEMA radio, viewer TO radio_speech;
GRANT SELECT ON radio.recording, radio.event, radio.protocol, radio.call,
    radio.conversation_members, radio.document, radio.transcript,
    radio.transcript_model, viewer.reception_choice TO radio_speech;
GRANT INSERT, UPDATE, DELETE ON radio.transcript, radio.transcript_model TO radio_speech;
-- Invoker-rights triggers maintain joined text and notify the viewer worker.
GRANT INSERT (event_id, part, t, freq_hz, protocol_id, text, text_hash),
    UPDATE (text, text_hash), DELETE ON radio.document TO radio_speech;
GRANT SELECT, INSERT, UPDATE (revision, words, calls) ON radio.dirty_recording TO radio_speech;
GRANT SELECT, INSERT, UPDATE (revision) ON radio.model_change TO radio_speech;
COMMIT;
