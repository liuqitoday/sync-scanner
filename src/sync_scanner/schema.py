"""SQLite schema definitions shared by the manifest and migration tools.

Only this module owns table DDL. `db.Manifest` owns connection lifecycle and
transactions; `endpoint_migration` may inspect the table registry but not
redefine schema strings.
"""

GUARD_SCHEMA = """
CREATE TABLE guard_baseline (
 source_id INTEGER PRIMARY KEY REFERENCES source(id), fingerprint TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE guard_file (
 source_id INTEGER NOT NULL REFERENCES source(id), rel_path TEXT NOT NULL,
 size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, PRIMARY KEY(source_id,rel_path));
CREATE TABLE guard_hold (id INTEGER PRIMARY KEY CHECK(id=1), paused_at REAL NOT NULL, details TEXT NOT NULL);
"""

RETRY_SCHEMA = """
CREATE TABLE retry_file (
 file_id INTEGER NOT NULL REFERENCES file(id), dest_id INTEGER NOT NULL REFERENCES destination(id),
 fingerprint TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
 failures INTEGER NOT NULL, next_retry_at REAL NOT NULL, stopped INTEGER NOT NULL,
 reason TEXT NOT NULL, PRIMARY KEY(file_id,dest_id));
CREATE TABLE retry_destination (
 dest_id INTEGER PRIMARY KEY REFERENCES destination(id), fingerprint TEXT NOT NULL,
 failures INTEGER NOT NULL, next_retry_at REAL NOT NULL, stopped INTEGER NOT NULL, reason TEXT NOT NULL);
"""

SCHEMA = """
CREATE TABLE source (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, local_root TEXT NOT NULL, device INTEGER);
CREATE TABLE destination (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, remote TEXT NOT NULL);
CREATE TABLE source_dest (
 source_id INTEGER NOT NULL REFERENCES source(id), dest_id INTEGER NOT NULL REFERENCES destination(id),
 remote_base TEXT NOT NULL, fingerprint TEXT NOT NULL, parity_at REAL, adopted_at REAL,
 PRIMARY KEY(source_id,dest_id));
CREATE TABLE file (
 id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES source(id), rel_path TEXT NOT NULL,
 size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, inode INTEGER,
 first_seen REAL NOT NULL, last_seen REAL NOT NULL, present INTEGER NOT NULL DEFAULT 1,
 UNIQUE(source_id,rel_path));
CREATE TABLE upload (
 file_id INTEGER NOT NULL REFERENCES file(id), dest_id INTEGER NOT NULL REFERENCES destination(id),
 fingerprint TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
 uploaded_at REAL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
 PRIMARY KEY(file_id,dest_id));
CREATE TABLE remote_only (
 source_id INTEGER NOT NULL, dest_id INTEGER NOT NULL, rel_path TEXT NOT NULL, size INTEGER NOT NULL,
 PRIMARY KEY(source_id,dest_id,rel_path));
CREATE TABLE run (
 id INTEGER PRIMARY KEY, command TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL,
 scanned INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0,
 changed_count INTEGER NOT NULL DEFAULT 0, missing_count INTEGER NOT NULL DEFAULT 0,
 uploaded_count INTEGER NOT NULL DEFAULT 0, uploaded_bytes INTEGER NOT NULL DEFAULT 0,
 error_count INTEGER NOT NULL DEFAULT 0, summary TEXT);
CREATE TABLE run_dest (
 run_id INTEGER NOT NULL REFERENCES run(id), dest_id INTEGER NOT NULL REFERENCES destination(id),
 planned INTEGER NOT NULL DEFAULT 0, uploaded INTEGER NOT NULL DEFAULT 0,
 failed INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id,dest_id));
CREATE TABLE batch (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES run(id), source_id INTEGER NOT NULL,
 dest_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, log_path TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'running', started_at REAL NOT NULL);
CREATE TABLE batch_item (
 batch_id INTEGER NOT NULL REFERENCES batch(id), file_id INTEGER NOT NULL REFERENCES file(id),
 rel_path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, inode INTEGER,
 PRIMARY KEY(batch_id,file_id));
CREATE INDEX upload_status ON upload(dest_id,status);
CREATE INDEX file_present ON file(source_id,present);
""" + GUARD_SCHEMA + RETRY_SCHEMA + "PRAGMA user_version=3;"


CORE_TABLES = ("source", "destination", "source_dest", "file", "upload", "remote_only", "run", "run_dest", "batch", "batch_item")
GUARD_TABLES = ("guard_baseline", "guard_file", "guard_hold")
RETRY_TABLES = ("retry_file", "retry_destination")
FINGERPRINT_TABLES = ("source_dest", "upload", "batch", "retry_file", "retry_destination")
