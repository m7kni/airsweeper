-- A checked key may belong to a clip. Existing links still name their own recording.
ALTER TABLE unknown_signal ADD COLUMN checked_recording uuid,
    DROP CONSTRAINT unknown_signal_checked_reason_check,
    ADD CONSTRAINT unknown_signal_checked_reason_check
        CHECK (checked_reason IN ('overlap','measured','packet','sideband','steady','receiver'));

-- Only the unknown step depends on the contents of other recordings.
ALTER TABLE loaded ADD COLUMN clips text;
