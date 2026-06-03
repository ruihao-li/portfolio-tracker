import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "portfolio.db"
SCHEMA_PATH = ROOT / "schema.sql"


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript(SCHEMA_PATH.read_text())
        # idempotent column-add migrations for pre-existing DBs
        for stmt in (
            "ALTER TABLE instruments ADD COLUMN auto_price INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE accounts    ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE instruments ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass  # column already exists
        # backfill sort_order = id for any rows still at the default 0
        for table in ("accounts", "instruments"):
            rows = conn.execute(
                f"SELECT id FROM {table} WHERE sort_order = 0 ORDER BY id"
            ).fetchall()
            if len(rows) > 1:  # leave a single-row table alone (its 0 is fine)
                for order, r in enumerate(rows, start=1):
                    conn.execute(
                        f"UPDATE {table} SET sort_order = ? WHERE id = ?",
                        (order, r[0]),
                    )
        conn.execute(
            """
            INSERT OR IGNORE INTO account_instrument_horizons
              (account_id, instrument_id, horizon)
            SELECT DISTINCT s.account_id, s.instrument_id, i.horizon
            FROM snapshots s
            JOIN instruments i ON i.id = s.instrument_id
            """
        )
        conn.commit()
    finally:
        conn.close()


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
