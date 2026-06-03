import unittest
import sqlite3

from app.main import (
    _backfill_targets,
    _price_correction_for_target,
    _split_adjustment_events,
    _write_snapshot_if_changed,
)


class _Row(dict):
    def __getitem__(self, key):
        return self.get(key)


class BackfillSplitPricingTest(unittest.TestCase):
    def test_split_adjustment_event_is_inferred_from_zero_cash_quantity_row(self):
        txs = [
            _Row(date="2026-01-01", type="buy", qty=1.0, price=80.0, amount=80.0),
            _Row(date="2026-04-21", type="buy", qty=7.0, price=0.0, amount=0.0),
        ]

        self.assertEqual(_split_adjustment_events(txs), [("2026-04-21", 8.0)])

    def test_split_price_correction_stops_after_split_adjusted_quantities(self):
        split_events = [("2026-04-21", 8.0)]

        self.assertEqual(
            _price_correction_for_target(8.0, split_events, "2026-03-31"),
            8.0,
        )
        self.assertEqual(
            _price_correction_for_target(8.0, split_events, "2026-04-30"),
            1.0,
        )

    def test_small_trade_to_close_difference_is_not_treated_as_split_scale(self):
        split_events = [("2026-04-21", 8.0)]

        self.assertEqual(
            _price_correction_for_target(1.02, split_events, "2026-04-30"),
            1.02,
        )


class BackfillSnapshotWriteTest(unittest.TestCase):
    def test_snapshot_write_reports_real_change_state(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE snapshots (
                id INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                account_id INTEGER NOT NULL,
                instrument_id INTEGER NOT NULL,
                quantity REAL NOT NULL,
                market_value REAL NOT NULL,
                UNIQUE(date, account_id, instrument_id)
            )
            """
        )

        self.assertEqual(
            _write_snapshot_if_changed(conn, "2026-01-31", 1, 2, 3.0, 30.0),
            "created",
        )
        self.assertEqual(
            _write_snapshot_if_changed(conn, "2026-01-31", 1, 2, 3.0, 30.0),
            "unchanged",
        )
        self.assertEqual(
            _write_snapshot_if_changed(conn, "2026-01-31", 1, 2, 3.0, 31.0),
            "updated",
        )
        self.assertEqual(
            _write_snapshot_if_changed(
                conn, "2026-01-31", 1, 2, 3.0, 32.0, preserve_existing=True
            ),
            "preserved",
        )
        row = conn.execute(
            """SELECT quantity, market_value FROM snapshots
               WHERE date='2026-01-31' AND account_id=1 AND instrument_id=2"""
        ).fetchone()
        self.assertEqual(row["market_value"], 31.0)


class BackfillTargetTest(unittest.TestCase):
    def test_existing_current_month_snapshots_are_revisited(self):
        targets = _backfill_targets(
            "2026-01-02",
            "2026-06-03",
            ["2026-06-02", "2026-06-03"],
        )

        self.assertIn("2026-05-31", targets)
        self.assertIn("2026-06-02", targets)
        self.assertIn("2026-06-03", targets)


if __name__ == "__main__":
    unittest.main()
