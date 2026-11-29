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
    pledged_lots INTEGER NOT NULL DEFAULT 0
        CHECK (pledged_lots >= 0 AND issued_lots + pledged_lots <= lots),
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

CREATE TABLE IF NOT EXISTS pledges (
    id TEXT PRIMARY KEY,
    pledge_no TEXT NOT NULL UNIQUE,
    request_key TEXT NOT NULL UNIQUE,
    body_key TEXT NOT NULL UNIQUE,
    request_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    bond_lot_code TEXT NOT NULL REFERENCES bond_lots(code),
    lots INTEGER NOT NULL CHECK (lots > 0),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'released')),
    created_at TEXT NOT NULL,
    released_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_pledges_lot ON pledges(bond_lot_code);

CREATE TABLE IF NOT EXISTS pledge_releases (
    pledge_no TEXT PRIMARY KEY REFERENCES pledges(pledge_no),
    pledge_id TEXT NOT NULL REFERENCES pledges(id),
    request_key TEXT NOT NULL UNIQUE,
    response_json TEXT NOT NULL,
    released_at TEXT NOT NULL
);
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply small additive migrations to databases created by older versions."""

    columns = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(bond_lots)").fetchall()
    }
    if "pledged_lots" not in columns:
        # SQLite cannot add a CHECK constraint via ALTER TABLE; the invariant
        # ``issued + pledged <= lots`` is enforced in the service layer and is
        # part of the schema for freshly created databases.
        conn.execute(
            "ALTER TABLE bond_lots ADD COLUMN pledged_lots INTEGER NOT NULL DEFAULT 0"
        )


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
        _migrate(conn)
