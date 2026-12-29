-- An ordinary guarded edit on the later call. Follow the other call's link too.
-- Nothing here depends on the lifetime of the search copy or an automatic group.
CREATE VIEW conversation_boundary AS
SELECT i.key,i.recording,d.value,p.key AS previous,p.recording AS within_recording,
    (SELECT max(c.id) FROM change c WHERE c.item=i.id AND c.kind='boundary'
        AND c.result='done') AS priority
FROM edit d JOIN item i ON i.id=d.item
LEFT JOIN LATERAL (
    SELECT k.item FROM known_key k WHERE k.key=d.value->>'key'
        AND k.recording=CASE WHEN d.kind='boundary' THEN (d.value->>'recording')::uuid END
    ORDER BY k.link IS NOT NULL,k.link DESC LIMIT 1
) known ON true
LEFT JOIN item p ON p.id=known.item AND p.state='linked'
WHERE d.kind='boundary' AND d.source='hand' AND i.state='linked';
