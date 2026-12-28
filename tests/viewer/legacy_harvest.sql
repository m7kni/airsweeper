-- Frozen from v0.4.0. Do not use the current writer to test old results.
-- Version one. Private offline output, deliberately separate from the web catalogue.
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, program TEXT NOT NULL, version TEXT NOT NULL, settings TEXT NOT NULL,
  started TEXT DEFAULT CURRENT_TIMESTAMP, ended TEXT, result TEXT NOT NULL DEFAULT 'running'
);
CREATE TABLE IF NOT EXISTS recordings (
  id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, radio TEXT, centre_hz INTEGER, rate INTEGER,
  start TEXT, seconds REAL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, run INTEGER NOT NULL REFERENCES runs,
  recording INTEGER NOT NULL REFERENCES recordings, utc TEXT NOT NULL, frequency_hz INTEGER NOT NULL,
  protocol TEXT NOT NULL, variant TEXT, frame_type TEXT, check_kind TEXT, passed INTEGER,
  snr REAL, encrypted INTEGER NOT NULL, text TEXT, fields TEXT NOT NULL,
  raw BLOB, decoder TEXT NOT NULL, version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, run INTEGER NOT NULL REFERENCES runs,
  recording INTEGER NOT NULL REFERENCES recordings, utc TEXT NOT NULL, frequency_hz INTEGER NOT NULL,
  protocol TEXT NOT NULL, status TEXT, slot INTEGER, seconds REAL, source TEXT, destination TEXT,
  encrypted INTEGER NOT NULL, mp3 TEXT, fields TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
  message INTEGER PRIMARY KEY REFERENCES messages ON DELETE CASCADE, call INTEGER REFERENCES calls,
  latitude REAL NOT NULL CHECK(latitude BETWEEN -90 AND 90),
  longitude REAL NOT NULL CHECK(longitude BETWEEN -180 AND 180),
  altitude REAL, speed REAL, course REAL, format TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS checked_position BEFORE INSERT ON positions
WHEN NOT EXISTS (SELECT 1 FROM messages WHERE id=new.message AND passed=1 AND encrypted=0 AND check_kind<>'')
BEGIN SELECT RAISE(ABORT,'position needs a checked clear message'); END;
CREATE INDEX IF NOT EXISTS message_time ON messages(utc);
CREATE INDEX IF NOT EXISTS message_protocol ON messages(protocol,utc);
CREATE INDEX IF NOT EXISTS message_frequency ON messages(frequency_hz,utc);
CREATE INDEX IF NOT EXISTS call_time ON calls(utc);
CREATE INDEX IF NOT EXISTS call_protocol ON calls(protocol,utc);
CREATE INDEX IF NOT EXISTS call_frequency ON calls(frequency_hz,utc);
CREATE VIEW IF NOT EXISTS latest_messages AS SELECT * FROM messages ORDER BY utc DESC;
CREATE VIEW IF NOT EXISTS by_type AS SELECT protocol,count(*) AS total FROM messages GROUP BY protocol;
CREATE VIEW IF NOT EXISTS by_frequency AS SELECT frequency_hz,count(*) AS total FROM messages GROUP BY frequency_hz;
CREATE VIEW IF NOT EXISTS calls_with_positions AS SELECT c.*,p.latitude,p.longitude,p.format
 FROM calls c JOIN positions p ON c.id=p.call;
CREATE INDEX IF NOT EXISTS call_link ON calls(recording,frequency_hz,utc);
CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(text, content='messages', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS index_text AFTER INSERT ON messages WHEN new.text IS NOT NULL BEGIN
 INSERT INTO search(rowid,text) VALUES(new.id,new.text);
END;
CREATE TABLE IF NOT EXISTS progress(key TEXT PRIMARY KEY, batch TEXT NOT NULL);
PRAGMA user_version=1;
COMMIT;
CREATE TABLE IF NOT EXISTS recording_identity(
               uid TEXT PRIMARY KEY, recording INTEGER UNIQUE REFERENCES recordings ON DELETE CASCADE, location TEXT NOT NULL);
-- Radio events keep absolute source samples even across a recording gap.
BEGIN IMMEDIATE;
ALTER TABLE messages ADD COLUMN sample_offset INTEGER GENERATED ALWAYS AS (json_extract(fields,'$.sample_offset')) VIRTUAL;
ALTER TABLE calls ADD COLUMN sample_offset INTEGER GENERATED ALWAYS AS (json_extract(fields,'$.sample_offset')) VIRTUAL;
ALTER TABLE calls ADD COLUMN decoder TEXT GENERATED ALWAYS AS (coalesce(json_extract(fields,'$.decoder'),protocol)) VIRTUAL;
CREATE INDEX message_interval ON messages(recording,frequency_hz,decoder,sample_offset);
CREATE INDEX call_interval ON calls(recording,frequency_hz,decoder,sample_offset);
CREATE TRIGGER remove_text AFTER DELETE ON messages WHEN old.text IS NOT NULL BEGIN
  INSERT INTO search(search,rowid,text) VALUES('delete',old.id,old.text);
END;
CREATE TRIGGER update_text AFTER UPDATE OF text ON messages WHEN old.text IS NOT new.text BEGIN
  INSERT INTO search(search,rowid,text) SELECT 'delete',old.id,old.text WHERE old.text IS NOT NULL;
  INSERT INTO search(rowid,text) SELECT new.id,new.text WHERE new.text IS NOT NULL;
END;
CREATE TABLE observations (
  id INTEGER PRIMARY KEY, event_key TEXT UNIQUE NOT NULL, run INTEGER NOT NULL REFERENCES runs,
  recording INTEGER NOT NULL REFERENCES recordings, sample_offset INTEGER NOT NULL CHECK(sample_offset>=0),
  utc TEXT NOT NULL, frequency_hz INTEGER NOT NULL, protocol TEXT NOT NULL, width_hz REAL,
  duration_s REAL, level_db REAL, modulation TEXT, symbol_rate REAL, deviation_hz REAL, sync TEXT,
  layout TEXT, group_id TEXT, fields TEXT NOT NULL
);
CREATE INDEX observation_interval ON observations(recording,frequency_hz,sample_offset);
CREATE INDEX observation_group ON observations(group_id,utc);
CREATE INDEX observation_time ON observations(utc);
CREATE TABLE decoder_passes (
  recording INTEGER NOT NULL REFERENCES recordings, frequency_hz INTEGER NOT NULL, decoder TEXT NOT NULL,
  first INTEGER NOT NULL, stop INTEGER NOT NULL, generation INTEGER NOT NULL,
  PRIMARY KEY(recording,frequency_hz,decoder,first,stop)
);
PRAGMA user_version=2;
COMMIT;
CREATE VIEW position_matches AS
            SELECT m.id AS message,(SELECT CASE WHEN count(*)=1 THEN min(c.id) END
              FROM calls c WHERE c.recording=m.recording AND c.frequency_hz=m.frequency_hz
              AND c.encrypted=0 AND c.mp3 IS NOT NULL AND c.utc<=m.utc
              AND julianday(c.utc)+c.seconds/86400.0>=julianday(m.utc)) AS matched
            FROM messages m;
CREATE TRIGGER relink_INSERT AFTER INSERT ON calls BEGIN
                 UPDATE positions SET call=(SELECT matched FROM position_matches WHERE message=positions.message) WHERE message IN (SELECT id FROM messages WHERE (recording=new.recording AND frequency_hz=new.frequency_hz AND new.mp3 IS NOT NULL AND utc>=new.utc AND julianday(utc)<=julianday(new.utc)+new.seconds/86400.0));
                 END;
CREATE TRIGGER relink_UPDATE AFTER UPDATE ON calls BEGIN
                 UPDATE positions SET call=(SELECT matched FROM position_matches WHERE message=positions.message) WHERE message IN (SELECT id FROM messages WHERE (recording=old.recording AND frequency_hz=old.frequency_hz AND old.mp3 IS NOT NULL AND utc>=old.utc AND julianday(utc)<=julianday(old.utc)+old.seconds/86400.0) OR (recording=new.recording AND frequency_hz=new.frequency_hz AND new.mp3 IS NOT NULL AND utc>=new.utc AND julianday(utc)<=julianday(new.utc)+new.seconds/86400.0));
                 END;
CREATE TRIGGER relink_DELETE AFTER DELETE ON calls BEGIN
                 UPDATE positions SET call=(SELECT matched FROM position_matches WHERE message=positions.message) WHERE message IN (SELECT id FROM messages WHERE (recording=old.recording AND frequency_hz=old.frequency_hz AND old.mp3 IS NOT NULL AND utc>=old.utc AND julianday(utc)<=julianday(old.utc)+old.seconds/86400.0));
                 END;
pragma journal_mode=WAL;
pragma foreign_keys=on;
create table if not exists indexed_input(path text primary key, stamp text) without rowid;
create table if not exists metadata_only(
 path text,hz integer,width integer,first integer,stop integer,
 primary key(path,hz,width,first,stop)
) without rowid;
create table if not exists work(
 path text, hz integer, width integer, decoder text, version integer, settings text,
 state text, attempts integer, reason text, primary key(path,hz,width,decoder)
) without rowid;
create table if not exists result(
 path text, hz integer, width integer, decoder text, minute integer,
 state text, sampled integer, visits integer, peak_db real, certainty text, protocol text,
 checked_words integer, frames integer,
 primary key(path,hz,width,decoder,minute),
 foreign key(path,hz,width,decoder) references work(path,hz,width,decoder)
) without rowid;
create table if not exists intervals(
 path text,hz integer,width integer,sample_offset integer,meta text,cut text,
 primary key(path,hz,width,sample_offset)
) without rowid;
create table if not exists replays(
 path text,hz integer,width integer,decoder text,version integer,source text,
 primary key(path,hz,width,decoder)
) without rowid;
create table if not exists interval_work(
 path text,hz integer,width integer,first integer,stop integer,decoder text,version integer,build text,digest text,state text,
 primary key(path,hz,width,first,decoder,version,build)
) without rowid;
create table if not exists replay_times(decoder text,build text,seconds real,wall real);
create table if not exists amateur_rejections(
 path text,hz integer,width integer,decoder text,minute integer,from_cache integer,
 reason text,refusal text,attempts integer,
 primary key(path,hz,width,decoder,minute,from_cache,refusal)
) without rowid;
create table if not exists packet_checks(
 path text,hz integer,width integer,decoder text,minute integer,from_cache integer,
 passed integer,failed integer,frames integer,
 primary key(path,hz,width,decoder,minute,from_cache)
) without rowid;
create view if not exists harvest as
 select r.*,w.version,w.settings from result r join work w using(path,hz,width,decoder)
 where w.state='done';
create table if not exists harvest_format(version integer primary key);
insert or ignore into harvest_format values(1);
create index if not exists harvest_message_build on messages(decoder,version);
create index if not exists harvest_call_build on calls(decoder,json_extract(fields,'$.decoder_version'));
create index if not exists harvest_signal_build on observations(json_extract(fields,'$.decoder'),json_extract(fields,'$.decoder_version'));
