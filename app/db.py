"""SQLite persistence layer (WAL mode, short-lived connections so it is thread safe)."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN('citizen','officer','admin')),
  department TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS complaints(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  idempotency_key TEXT,
  raw_text TEXT NOT NULL,
  processed_text TEXT,
  text_hash TEXT,
  status TEXT NOT NULL,
  category TEXT,
  department TEXT,
  severity INTEGER,
  hazard INTEGER DEFAULT 0,
  priority TEXT,
  priority_score REAL,
  location TEXT,
  summary TEXT,
  confidence REAL,
  duplicate_of INTEGER REFERENCES complaints(id),
  report_count INTEGER NOT NULL DEFAULT 1,
  needs_officer_ack INTEGER NOT NULL DEFAULT 0,
  clarification_questions TEXT,
  clarification_rounds INTEGER NOT NULL DEFAULT 0,
  extraction_json TEXT,
  verification_json TEXT,
  rules_json TEXT,
  status_reason TEXT,
  assigned_to INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_complaint_idem ON complaints(user_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_complaint_status ON complaints(status, category);
CREATE TABLE IF NOT EXISTS media(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  complaint_id INTEGER NOT NULL REFERENCES complaints(id),
  kind TEXT NOT NULL CHECK(kind IN('image','audio')),
  path TEXT NOT NULL,
  derived_text TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  complaint_id INTEGER REFERENCES complaints(id),
  user_id INTEGER,
  status TEXT NOT NULL,
  mode TEXT,
  prompt_version TEXT,
  total_tokens INTEGER DEFAULT 0,
  total_cost_usd REAL DEFAULT 0,
  started_at TEXT NOT NULL,
  finished_at TEXT
);
CREATE TABLE IF NOT EXISTS workflow_stages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES workflow_runs(id),
  seq INTEGER NOT NULL,
  stage TEXT NOT NULL,
  status TEXT NOT NULL,
  model_id TEXT,
  validation TEXT,
  detail TEXT,
  duration_ms INTEGER,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  complaint_id INTEGER,
  user_id INTEGER,
  stage TEXT,
  task TEXT,
  model_id TEXT NOT NULL,
  vendor TEXT,
  prompt_version TEXT,
  attempt INTEGER,
  status TEXT NOT NULL,
  error_type TEXT,
  input_tokens INTEGER DEFAULT 0,
  output_tokens INTEGER DEFAULT 0,
  cost_usd REAL DEFAULT 0,
  latency_ms INTEGER,
  temperature REAL,
  top_p REAL,
  max_tokens INTEGER,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_calls_user_day ON llm_calls(user_id, created_at);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  run_id INTEGER,
  complaint_id INTEGER,
  actor TEXT,
  event TEXT NOT NULL,
  model_id TEXT,
  validation TEXT,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS budgets(
  scope TEXT PRIMARY KEY,           -- 'project' or 'user:<id>'
  limit_usd REAL NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_cache(
  cache_key TEXT PRIMARY KEY,
  payload TEXT NOT NULL,
  hits INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS Nikhil(
  cache_key INTEGER PRIMARY KEY
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def tx():
    """Transaction scope: commit on success, rollback on any exception."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def q(sql: str, params=()) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def q1(sql: str, params=()):
    rows = q(sql, params)
    return rows[0] if rows else None


def x(sql: str, params=()) -> int:
    conn = connect()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def audit(event: str, *, run_id=None, complaint_id=None, actor="system", model_id=None,
          validation=None, detail=None) -> None:
    x(
        "INSERT INTO audit_log(ts,run_id,complaint_id,actor,event,model_id,validation,detail) VALUES(?,?,?,?,?,?,?,?)",
        (now(), run_id, complaint_id, actor, event, model_id, validation,
         json.dumps(detail, default=str) if detail is not None else None),
    )


def ticket_no(complaint_id: int) -> str:
    return f"CF-{complaint_id:06d}"
