-- The import describes the traffic at the time of the review. Never join
-- proposals into viewer.name, which is also read by Search and the worker.
CREATE TABLE name_target (
    subject text PRIMARY KEY,
    uses bigint NOT NULL,
    frames bigint NOT NULL,
    tunings text[] NOT NULL
);
CREATE TABLE name_candidate (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    subject text NOT NULL REFERENCES name_target ON DELETE CASCADE,
    priority int NOT NULL,
    fingerprint text NOT NULL,
    proposal jsonb NOT NULL,
    UNIQUE (subject,priority)
);

-- Keep this even if a later import leaves the candidate out altogether.
CREATE TABLE name_refusal (fingerprint text PRIMARY KEY);

CREATE VIEW open_candidate AS
    SELECT c.* FROM name_candidate c
    WHERE NOT EXISTS (SELECT FROM name_refusal r WHERE r.fingerprint=c.fingerprint)
      AND NOT EXISTS (SELECT FROM name n WHERE n.identity=c.subject);
