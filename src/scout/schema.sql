CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS listens (
  id INTEGER PRIMARY KEY, listened_at INTEGER NOT NULL, artist_credit TEXT NOT NULL,
  track_name TEXT NOT NULL, title_norm TEXT NOT NULL, recording_mbid TEXT,
  UNIQUE (listened_at, artist_credit, track_name));
CREATE INDEX IF NOT EXISTS ix_listens_ts ON listens(listened_at);
CREATE TABLE IF NOT EXISTS listen_artists (
  listen_id INTEGER NOT NULL REFERENCES listens(id) ON DELETE CASCADE,
  artist_mbid TEXT, name TEXT NOT NULL, name_norm TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_la_mbid ON listen_artists(artist_mbid);
CREATE INDEX IF NOT EXISTS ix_la_norm ON listen_artists(name_norm);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, trigger TEXT NOT NULL,          -- scheduled|manual|eval
  attempt INTEGER NOT NULL DEFAULT 1, started_at INTEGER NOT NULL, finished_at INTEGER,
  status TEXT NOT NULL DEFAULT 'running',                  -- running|success|failed|insufficient
  stage TEXT, error TEXT, warnings TEXT NOT NULL DEFAULT '[]',
  model TEXT, prompt_version TEXT, stats TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS suggestions (
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
  category TEXT NOT NULL, seed TEXT NOT NULL, artist_name TEXT NOT NULL, artist_mbid TEXT NOT NULL,
  title TEXT NOT NULL, recording_mbid TEXT NOT NULL, reason TEXT NOT NULL, confidence TEXT NOT NULL,
  source TEXT NOT NULL,                                    -- llm|fallback
  published_at INTEGER, seen_at INTEGER, liked_at INTEGER,
  verdict TEXT NOT NULL DEFAULT 'pending',                 -- pending|success|failure|void
  verdict_at INTEGER, verdict_signal TEXT);                -- favorite|relisten|superseded|never_downloaded|timeout
CREATE TABLE IF NOT EXISTS rejections (
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), round INTEGER NOT NULL,
  category TEXT NOT NULL, seed TEXT NOT NULL, artist TEXT NOT NULL, titles TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seeds_used (run_id INTEGER NOT NULL REFERENCES runs(id), used_at INTEGER NOT NULL, name_norm TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mb_cache (key TEXT PRIMARY KEY, fetched_at INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS downloads (
  suggestion_id INTEGER PRIMARY KEY REFERENCES suggestions(id),
  status TEXT NOT NULL DEFAULT 'pending',                  -- pending|downloading|done|missing
  pass_no INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0,
  username TEXT, filename TEXT, size INTEGER, transfer_id TEXT,  -- the file being downloaded
  started_at INTEGER, progress_at INTEGER, bytes INTEGER,       -- to cancel a stalled download
  path TEXT, error TEXT, updated_at INTEGER NOT NULL);
