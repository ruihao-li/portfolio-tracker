"""Seed the database with example data so the dashboard isn't empty.

Run once after install:  python seed.py
Reseeding wipes existing accounts/instruments/transactions/snapshots.
"""
from datetime import date, timedelta

from app.db import get_conn, init_db


def seed():
    init_db()
    with get_conn() as conn:
        for t in ("snapshots", "transactions", "account_instrument_horizons", "instruments", "accounts"):
            conn.execute(f"DELETE FROM {t}")

        accounts = [
            ("Fidelity Brokerage", "Fidelity", "taxable"),
            ("Vanguard Roth IRA", "Vanguard", "tax_free"),
            ("401k", "Empower", "tax_deferred"),
            ("HYSA", "Marcus", "taxable"),
        ]
        acct_ids = {}
        for order, (name, custodian, tax) in enumerate(accounts, start=1):
            cur = conn.execute(
                "INSERT INTO accounts (name, custodian, tax_treatment, sort_order) VALUES (?,?,?,?)",
                (name, custodian, tax, order),
            )
            acct_ids[name] = cur.lastrowid

        instruments = [
            # (symbol, name, asset_class, legacy_default_horizon, auto_price)
            ("VTI",      "Vanguard Total Stock Market",         "equity",   "long",  1),
            ("VXUS",     "Vanguard Total International Stock",  "equity",   "long",  1),
            ("BND",      "Vanguard Total Bond Market",          "bond",     "mid",   1),
            ("TLT",      "iShares 20+ Year Treasury",           "treasury", "long",  1),
            ("SHV",      "iShares Short Treasury",              "treasury", "short", 1),
            ("VMFXX",    "Vanguard Federal Money Market",       "cash",     "short", 0),
            ("HYSA-USD", "High-Yield Savings cash",             "cash",     "short", 0),
        ]
        inst_ids = {}
        inst_horizons = {}
        for order, (sym, nm, ac, hz, ap) in enumerate(instruments, start=1):
            cur = conn.execute(
                "INSERT INTO instruments (symbol, name, asset_class, horizon, auto_price, sort_order) VALUES (?,?,?,?,?,?)",
                (sym, nm, ac, hz, ap, order),
            )
            inst_ids[sym] = cur.lastrowid
            inst_horizons[sym] = hz

        # Seven monthly snapshots (oldest first), with simple per-instrument growth.
        positions = {
            # (account, symbol): (quantity, starting_value, monthly_growth)
            ("Fidelity Brokerage", "VTI"):      (100, 24000.0,  0.012),
            ("Fidelity Brokerage", "VXUS"):     (50,   3000.0,  0.006),
            ("Fidelity Brokerage", "VMFXX"):    (5000, 5000.0,  0.004),
            ("Vanguard Roth IRA",  "VTI"):      (60,  14400.0,  0.012),
            ("Vanguard Roth IRA",  "BND"):      (120,  9000.0,  0.002),
            ("401k",               "VTI"):      (200, 48000.0,  0.012),
            ("401k",               "BND"):      (300, 22500.0,  0.002),
            ("401k",               "TLT"):      (80,   7200.0, -0.003),
            ("HYSA",               "HYSA-USD"): (30000,30000.0, 0.004),
        }

        today = date.today()
        # snapshot dates: 6 months ago up to today (~30-day spacing)
        dates = [(today - timedelta(days=30 * i)).isoformat() for i in range(6, -1, -1)]

        for idx, d in enumerate(dates):
            for (acct, sym), (qty, base_val, growth) in positions.items():
                value = round(base_val * ((1 + growth) ** idx), 2)
                conn.execute(
                    """INSERT OR REPLACE INTO snapshots
                       (date, account_id, instrument_id, quantity, market_value)
                       VALUES (?,?,?,?,?)""",
                    (d, acct_ids[acct], inst_ids[sym], qty, value),
                )

        for acct, sym in positions:
            conn.execute(
                """INSERT INTO account_instrument_horizons
                     (account_id, instrument_id, horizon)
                   VALUES (?,?,?)""",
                (acct_ids[acct], inst_ids[sym], inst_horizons[sym]),
            )

        deposits = [
            (90, "Fidelity Brokerage", 2000, "Monthly contribution"),
            (60, "Vanguard Roth IRA",  500,  "Roth contribution"),
            (60, "Fidelity Brokerage", 2000, "Monthly contribution"),
            (30, "Vanguard Roth IRA",  500,  "Roth contribution"),
            (30, "Fidelity Brokerage", 2000, "Monthly contribution"),
        ]
        for days_ago, acct, amount, note in deposits:
            conn.execute(
                """INSERT INTO transactions
                   (date, account_id, type, amount, note)
                   VALUES (?,?,?,?,?)""",
                ((today - timedelta(days=days_ago)).isoformat(),
                 acct_ids[acct], "deposit", amount, note),
            )

    print(f"Seeded: {len(accounts)} accounts, {len(instruments)} instruments, "
          f"{len(positions) * len(dates)} snapshots, {len(deposits)} deposits.")


if __name__ == "__main__":
    seed()
