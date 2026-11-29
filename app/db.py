"""SQLite persistence for the offline delivery-allocation ledger."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS bond_lots (
    code TEXT PRIMARY KEY,
    bond_type TEXT NOT NULL,
    lots INTEGER NOT NULL CHECK (lots > 0),
    issued_lots INTEGER NOT NULL DEFAULT 0
        CHECK (issued_lots >= 0 AND issued_lots <= lots),
    earliest_delivery_date TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_batches (
    code TEXT PRIMARY KEY,
    delivery_date TEXT NOT NULL,
    required_lots INTEGER NOT NULL CHECK (required_lots > 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'issued')),
    created_at TEXT NOT NULL,
    issued_at TEXT
);

CREATE TABLE IF NOT EXISTS batch_costs (
    batch_code TEXT NOT NULL REFERENCES delivery_batches(code),
    bond_type TEXT NOT NULL,
    cost_cents_per_lot INTEGER NOT NULL,
    PRIMARY KEY (batch_code, bond_type)
);

CREATE TABLE IF NOT EXISTS trials (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    result_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issuances (
    id TEXT PRIMARY KEY,
    request_key TEXT NOT NULL UNIQUE,
    body_key TEXT NOT NULL UNIQUE,
    request_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    batch_code TEXT NOT NULL UNIQUE REFERENCES delivery_batches(code),
    trial_id TEXT,
    total_cost_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issuance_allocations (
    issuance_id TEXT NOT NULL REFERENCES issuances(id),
    bond_lot_code TEXT NOT NULL REFERENCES bond_lots(code),
    lots INTEGER NOT NULL CHECK (lots > 0),
    cost_cents_per_lot INTEGER NOT NULL,
    cost_cents INTEGER NOT NULL,
    PRIMARY KEY (issuance_id, bond_lot_code)
);

CREATE INDEX IF NOT EXISTS idx_issuance_alloc_lot
    ON issuance_allocations(bond_lot_code);

CREATE INDEX IF NOT EXISTS idx_batches_status_date
    ON delivery_batches(status, delivery_date, code);
"""


def database_path() -> str:
    """Return the database path, honouring ``LEDGER_DB_PATH`` at call time."""

    configured = os.environ.get("LEDGER_DB_PATH")
    if configured:
        return configured
    return str(Path(__file__).resolve().parent.parent / "data" / "ledger.db")


def _ensure_parent(path: str) -> None:
    if path == ":memory:":
        return
    Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def connect(path: str | None = None) -> sqlite3.Connection:
    target = path or database_path()
    _ensure_parent(target)
    conn = sqlite3.connect(target, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def connection(path: str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a write transaction with ``BEGIN IMMEDIATE`` semantics."""

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def init_db(path: str | None = None) -> None:
    with connection(path) as conn:
        conn.executescript(SCHEMA)
