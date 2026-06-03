import sqlite3
import unittest

from app import analytics


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE accounts (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            custodian TEXT,
            tax_treatment TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE instruments (
            id INTEGER PRIMARY KEY,
            symbol TEXT NOT NULL UNIQUE,
            name TEXT,
            asset_class TEXT NOT NULL,
            horizon TEXT NOT NULL,
            auto_price INTEGER NOT NULL DEFAULT 1,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE account_instrument_horizons (
            account_id INTEGER NOT NULL,
            instrument_id INTEGER NOT NULL,
            horizon TEXT NOT NULL,
            PRIMARY KEY (account_id, instrument_id)
        );
        CREATE TABLE transactions (
            id INTEGER PRIMARY KEY,
            date TEXT NOT NULL,
            account_id INTEGER NOT NULL,
            instrument_id INTEGER,
            type TEXT NOT NULL,
            quantity REAL,
            price REAL,
            amount REAL NOT NULL,
            note TEXT
        );
        CREATE TABLE instrument_composition (
            instrument_id INTEGER NOT NULL,
            asset_class TEXT NOT NULL,
            weight_pct REAL NOT NULL,
            PRIMARY KEY (instrument_id, asset_class)
        );
        CREATE TABLE snapshots (
            id INTEGER PRIMARY KEY,
            date TEXT NOT NULL,
            account_id INTEGER NOT NULL,
            instrument_id INTEGER NOT NULL,
            quantity REAL NOT NULL,
            market_value REAL NOT NULL,
            UNIQUE(date, account_id, instrument_id)
        );
        """
    )
    conn.execute(
        "INSERT INTO accounts (id, name, tax_treatment) VALUES (1, 'Taxable', 'taxable')"
    )
    conn.execute(
        """
        INSERT INTO instruments (id, symbol, asset_class, horizon)
        VALUES (1, 'ABC', 'equity', 'long')
        """
    )
    return conn


class TimeWeightedReturnTest(unittest.TestCase):
    def test_twr_anchors_at_window_start_when_first_snapshot_is_later(self):
        conn = _conn()
        conn.executemany(
            """
            INSERT INTO snapshots
              (date, account_id, instrument_id, quantity, market_value)
            VALUES (?, 1, 1, 1, ?)
            """,
            [
                ("2023-12-31", 100.0),
                ("2024-01-31", 110.0),
                ("2024-02-29", 120.0),
            ],
        )
        conn.execute(
            """
            INSERT INTO transactions
              (date, account_id, instrument_id, type, amount)
            VALUES ('2024-01-16', 1, NULL, 'deposit', 20.0)
            """
        )

        actual = analytics.twr(conn, "2024-01-15", "2024-02-29")

        first_period = (110.0 - 20.0) / 100.0
        second_period = 120.0 / 110.0
        self.assertAlmostEqual(actual, first_period * second_period - 1.0)

    def test_twr_returns_none_without_snapshot_after_window_start(self):
        conn = _conn()
        conn.execute(
            """
            INSERT INTO snapshots
              (date, account_id, instrument_id, quantity, market_value)
            VALUES ('2023-12-31', 1, 1, 1, 100.0)
            """
        )

        self.assertIsNone(analytics.twr(conn, "2024-01-15", "2024-02-29"))


class AllocationTest(unittest.TestCase):
    def test_allocation_does_not_net_liabilities_against_asset_buckets(self):
        conn = _conn()
        conn.executemany(
            """
            INSERT INTO instruments (id, symbol, asset_class, horizon)
            VALUES (?, ?, ?, 'long')
            """,
            [
                (2, "SPAXX", "cash"),
                (3, "BROKER-CASH", "cash"),
            ],
        )
        conn.executemany(
            """
            INSERT INTO snapshots
              (date, account_id, instrument_id, quantity, market_value)
            VALUES ('2024-01-31', 1, ?, 1, ?)
            """,
            [
                (1, 60.0),
                (2, 100.0),
                (3, -40.0),
            ],
        )

        allocation = {
            item["label"]: item
            for item in analytics.allocation(conn, "2024-01-31", "asset_class")
        }

        self.assertEqual(allocation["cash"]["value"], 100.0)
        self.assertEqual(allocation["equity"]["value"], 60.0)
        self.assertAlmostEqual(allocation["cash"]["pct"], 62.5)


if __name__ == "__main__":
    unittest.main()
