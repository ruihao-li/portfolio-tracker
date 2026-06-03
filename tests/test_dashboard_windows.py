import sqlite3
import unittest
from datetime import date

from app.main import _DASHBOARD_WINDOWS, _window_start


class DashboardWindowTest(unittest.TestCase):
    def test_dashboard_windows_exclude_1m_and_include_longer_ranges(self):
        self.assertEqual(
            _DASHBOARD_WINDOWS,
            ("3M", "6M", "YTD", "1Y", "2Y", "3Y", "All"),
        )

    def test_window_start_supports_two_and_three_year_ranges(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE snapshots (date TEXT);
            CREATE TABLE transactions (date TEXT);
            INSERT INTO transactions (date) VALUES ('2021-01-01');
            """
        )
        today = date(2026, 6, 3)

        self.assertEqual(_window_start(today, "2Y", conn), "2024-06-03")
        self.assertEqual(_window_start(today, "3Y", conn), "2023-06-04")
        self.assertEqual(_window_start(today, "All", conn), "2021-01-01")


if __name__ == "__main__":
    unittest.main()
