"""Tenant-scoped storage (SQLite).

Every row that holds customer data carries a tenant_id, and every read takes one, so a
tenant can only ever see its own posts, tickets, audit events and usage. Rows are stored
as JSON documents with a few indexed columns, which keeps a later move to Postgres simple.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("DATABASE_PATH") or ROOT / "var" / "app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, industry TEXT NOT NULL,
  profile TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, config TEXT NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (tenant_id, kind)
);
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  source_key TEXT, status TEXT NOT NULL, tier TEXT, received_at REAL NOT NULL,
  data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS items_by_tenant ON items (tenant_id, received_at);
CREATE UNIQUE INDEX IF NOT EXISTS items_by_source ON items (tenant_id, source_key) WHERE source_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS tickets (
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  id TEXT NOT NULL, item_id TEXT, created_at REAL NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS audit_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  item_id TEXT, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT, at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_by_tenant ON audit_events (tenant_id, seq);
CREATE TABLE IF NOT EXISTS usage (
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  day TEXT NOT NULL, metric TEXT NOT NULL, amount INTEGER NOT NULL,
  PRIMARY KEY (tenant_id, day, metric)
);
CREATE TABLE IF NOT EXISTS pull_jobs (
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  kind TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, interval_min INTEGER NOT NULL DEFAULT 60,
  next_run_at REAL, last_run_at REAL, last_status TEXT, failures INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tenant_id, kind)
);
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, name TEXT NOT NULL, pw_hash TEXT NOT NULL,
  is_superadmin INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  role TEXT NOT NULL, created_at REAL NOT NULL,
  PRIMARY KEY (user_id, tenant_id)
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at REAL NOT NULL, expires_at REAL NOT NULL
);
"""

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _conn.executescript(SCHEMA)
    return _conn


def _x(sql: str, args: tuple = ()) -> None:
    with _lock:
        conn().execute(sql, args)


def _q(sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return conn().execute(sql, args).fetchall()


def _one(sql: str, args: tuple = ()) -> Optional[sqlite3.Row]:
    rows = _q(sql, args)
    return rows[0] if rows else None


# --------------------------------------------------------------------------- #
# Tenants and sources
# --------------------------------------------------------------------------- #
def list_tenants() -> list[dict]:
    return [json.loads(r["profile"]) for r in _q("SELECT profile FROM tenants ORDER BY name")]


def get_tenant(tenant_id: str) -> Optional[dict]:
    r = _one("SELECT profile FROM tenants WHERE id = ?", (tenant_id,))
    return json.loads(r["profile"]) if r else None


def save_tenant(profile: dict) -> None:
    now = time.time()
    _x("""INSERT INTO tenants (id, name, industry, profile, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)
          ON CONFLICT(id) DO UPDATE SET name = excluded.name, industry = excluded.industry,
          profile = excluded.profile, updated_at = excluded.updated_at""",
       (profile["id"], profile["name"], profile["industry"], json.dumps(profile, ensure_ascii=False), now, now))


def get_source(tenant_id: str, kind: str) -> dict:
    r = _one("SELECT config FROM sources WHERE tenant_id = ? AND kind = ?", (tenant_id, kind))
    return json.loads(r["config"]) if r else {}


def save_source(tenant_id: str, kind: str, config: dict) -> None:
    _x("""INSERT INTO sources (tenant_id, kind, config, updated_at) VALUES (?, ?, ?, ?)
          ON CONFLICT(tenant_id, kind) DO UPDATE SET config = excluded.config, updated_at = excluded.updated_at""",
       (tenant_id, kind, json.dumps(config), time.time()))


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #
def save_item(item: dict) -> None:
    tier = (item.get("result") or {}).get("final_tier")
    _x("""INSERT INTO items (id, tenant_id, source_key, status, tier, received_at, data) VALUES (?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(id) DO UPDATE SET status = excluded.status, tier = excluded.tier, data = excluded.data""",
       (item["id"], item["tenant_id"], item.get("source_key"), item["status"], tier, item["received_at"],
        json.dumps(item, ensure_ascii=False)))


def get_item(tenant_id: str, item_id: str) -> Optional[dict]:
    r = _one("SELECT data FROM items WHERE tenant_id = ? AND id = ?", (tenant_id, item_id))
    return json.loads(r["data"]) if r else None


def list_items(tenant_id: str, limit: int = 500) -> list[dict]:
    rows = _q("SELECT data FROM items WHERE tenant_id = ? ORDER BY received_at DESC LIMIT ?", (tenant_id, limit))
    return [json.loads(r["data"]) for r in rows]


def seen_source_keys(tenant_id: str, keys: list[str]) -> set[str]:
    if not keys:
        return set()
    marks = ",".join("?" * len(keys))
    rows = _q(f"SELECT source_key FROM items WHERE tenant_id = ? AND source_key IN ({marks})", (tenant_id, *keys))
    return {r["source_key"] for r in rows}


def fail_stuck_items() -> int:
    """Items left 'processing' by a restart go to a person instead of waiting forever."""
    n = 0
    for r in _q("SELECT data FROM items WHERE status = 'processing'"):
        item = json.loads(r["data"])
        item.update(status="needs_human", error="Server restarted while the agents were working. Routed to human queue.")
        save_item(item)
        n += 1
    return n


def reset_tenant(tenant_id: str) -> None:
    with _lock:
        _x("DELETE FROM items WHERE tenant_id = ?", (tenant_id,))
        _x("DELETE FROM tickets WHERE tenant_id = ?", (tenant_id,))


# --------------------------------------------------------------------------- #
# Tickets, audit, usage
# --------------------------------------------------------------------------- #
def create_ticket(tenant_id: str, prefix: str, ticket: dict) -> dict:
    with _lock:
        n = _one("SELECT COUNT(*) FROM tickets WHERE tenant_id = ?", (tenant_id,))[0]
        ticket = {**ticket, "id": f"{prefix}-{1001 + n}", "created_at": time.time()}
        _x("INSERT INTO tickets (tenant_id, id, item_id, created_at, data) VALUES (?, ?, ?, ?, ?)",
           (tenant_id, ticket["id"], ticket.get("item_id"), ticket["created_at"], json.dumps(ticket, ensure_ascii=False)))
    return ticket


def list_tickets(tenant_id: str) -> list[dict]:
    rows = _q("SELECT data FROM tickets WHERE tenant_id = ? ORDER BY created_at DESC", (tenant_id,))
    return [json.loads(r["data"]) for r in rows]


def audit(tenant_id: str, actor: str, action: str, detail: str = "", item_id: Optional[str] = None) -> None:
    _x("INSERT INTO audit_events (tenant_id, item_id, actor, action, detail, at) VALUES (?, ?, ?, ?, ?, ?)",
       (tenant_id, item_id, actor, action, detail, time.time()))


def list_audit(tenant_id: str, limit: int = 200) -> list[dict]:
    rows = _q("""SELECT item_id, actor, action, detail, at FROM audit_events
                 WHERE tenant_id = ? ORDER BY seq DESC LIMIT ?""", (tenant_id, limit))
    return [dict(r) for r in rows]


def add_usage(tenant_id: str, metric: str, amount: int) -> None:
    if not amount:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    _x("""INSERT INTO usage (tenant_id, day, metric, amount) VALUES (?, ?, ?, ?)
          ON CONFLICT(tenant_id, day, metric) DO UPDATE SET amount = amount + excluded.amount""",
       (tenant_id, day, metric, int(amount)))


def usage_totals(tenant_id: str, since_day: Optional[str] = None) -> dict[str, int]:
    rows = _q("SELECT metric, SUM(amount) AS total FROM usage WHERE tenant_id = ? AND day >= ? GROUP BY metric",
              (tenant_id, since_day or "0000"))
    return {r["metric"]: r["total"] for r in rows}


def usage_by_day(tenant_id: str, since_day: str) -> list[dict]:
    rows = _q("SELECT day, metric, amount FROM usage WHERE tenant_id = ? AND day >= ? ORDER BY day",
              (tenant_id, since_day))
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Scheduled pulls
# --------------------------------------------------------------------------- #
_JOB_DEFAULT = {"enabled": False, "interval_min": 60, "next_run_at": None, "last_run_at": None,
                "last_status": None, "failures": 0}


def get_job(tenant_id: str, kind: str) -> dict:
    r = _one("SELECT * FROM pull_jobs WHERE tenant_id = ? AND kind = ?", (tenant_id, kind))
    job = {**_JOB_DEFAULT, "tenant_id": tenant_id, "kind": kind}
    if r:
        job.update(dict(r))
        job["enabled"] = bool(job["enabled"])
    return job


def save_job(job: dict) -> None:
    _x("""INSERT INTO pull_jobs (tenant_id, kind, enabled, interval_min, next_run_at, last_run_at, last_status, failures)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(tenant_id, kind) DO UPDATE SET enabled = excluded.enabled, interval_min = excluded.interval_min,
          next_run_at = excluded.next_run_at, last_run_at = excluded.last_run_at,
          last_status = excluded.last_status, failures = excluded.failures""",
       (job["tenant_id"], job["kind"], int(bool(job["enabled"])), int(job["interval_min"]), job.get("next_run_at"),
        job.get("last_run_at"), job.get("last_status"), int(job.get("failures") or 0)))


def due_jobs(now: float) -> list[dict]:
    rows = _q("SELECT tenant_id, kind FROM pull_jobs WHERE enabled = 1 AND (next_run_at IS NULL OR next_run_at <= ?)",
              (now,))
    return [get_job(r["tenant_id"], r["kind"]) for r in rows]


# --------------------------------------------------------------------------- #
# Users, memberships, sessions
# --------------------------------------------------------------------------- #
def _user(r) -> Optional[dict]:
    if not r:
        return None
    u = dict(r)
    u["is_superadmin"] = bool(u["is_superadmin"])
    return u


def get_user_by_email(email: str) -> Optional[dict]:
    return _user(_one("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)))


def get_user(user_id: str) -> Optional[dict]:
    return _user(_one("SELECT * FROM users WHERE id = ?", (user_id,)))


def count_users() -> int:
    return _one("SELECT COUNT(*) FROM users")[0]


def create_user(user_id: str, email: str, name: str, pw_hash: str, is_superadmin: bool = False) -> dict:
    _x("INSERT INTO users (id, email, name, pw_hash, is_superadmin, created_at) VALUES (?, ?, ?, ?, ?, ?)",
       (user_id, email.strip().lower(), name, pw_hash, int(is_superadmin), time.time()))
    return get_user(user_id)


def set_password(user_id: str, pw_hash: str) -> None:
    _x("UPDATE users SET pw_hash = ? WHERE id = ?", (pw_hash, user_id))


def set_membership(user_id: str, tenant_id: str, role: str) -> None:
    _x("""INSERT INTO memberships (user_id, tenant_id, role, created_at) VALUES (?, ?, ?, ?)
          ON CONFLICT(user_id, tenant_id) DO UPDATE SET role = excluded.role""", (user_id, tenant_id, role, time.time()))


def remove_membership(user_id: str, tenant_id: str) -> None:
    _x("DELETE FROM memberships WHERE user_id = ? AND tenant_id = ?", (user_id, tenant_id))


def get_role(user_id: str, tenant_id: str) -> Optional[str]:
    r = _one("SELECT role FROM memberships WHERE user_id = ? AND tenant_id = ?", (user_id, tenant_id))
    return r["role"] if r else None


def user_tenant_roles(user_id: str) -> dict[str, str]:
    return {r["tenant_id"]: r["role"] for r in _q("SELECT tenant_id, role FROM memberships WHERE user_id = ?", (user_id,))}


def list_members(tenant_id: str) -> list[dict]:
    rows = _q("""SELECT u.id, u.email, u.name, m.role, m.created_at FROM memberships m JOIN users u ON u.id = m.user_id
                 WHERE m.tenant_id = ? ORDER BY u.email""", (tenant_id,))
    return [dict(r) for r in rows]


def create_session(token_hash: str, user_id: str, ttl: float) -> None:
    now = time.time()
    _x("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
       (token_hash, user_id, now, now + ttl))


def session_user(token_hash: str) -> Optional[dict]:
    r = _one("""SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ? AND s.expires_at > ?""", (token_hash, time.time()))
    return _user(r)


def delete_session(token_hash: str) -> None:
    _x("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


def delete_user_sessions(user_id: str, keep: Optional[str] = None) -> None:
    _x("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep or ""))
