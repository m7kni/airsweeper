-- Apply as the administrator after the loader's embedding preparation.
BEGIN;
GRANT CONNECT ON DATABASE search TO radio_embedding;
GRANT USAGE ON SCHEMA radio TO radio_embedding;
GRANT SELECT ON radio.recording, radio.event, radio.document, radio.protocol, radio.call,
    radio.position, radio.transcript, radio.embedding_control, radio.embedding_model,
    radio.embedding, radio.embedding_send, radio.budget TO radio_embedding;
GRANT INSERT ON radio.embedding_model, radio.embedding, radio.embedding_send TO radio_embedding, viewer_edit;
GRANT INSERT, UPDATE (tokens, dollars) ON radio.budget TO radio_embedding, viewer_edit;
-- Only the viewer can change the shared permission to send.
GRANT UPDATE (enabled, speech, allowed, daily, revision, gateway) ON radio.embedding_control TO viewer_edit;
COMMIT;
