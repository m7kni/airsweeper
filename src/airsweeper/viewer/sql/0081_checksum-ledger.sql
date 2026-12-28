CREATE TABLE migration (
    name text PRIMARY KEY,
    checksum text NOT NULL CHECK (checksum ~ '^[0-9a-f]{64}$'),
    at timestamptz NOT NULL DEFAULT now()
);
