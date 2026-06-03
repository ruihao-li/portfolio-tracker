# Portfolio

A local, single-user web app for tracking USD-denominated investments across
multiple brokerages (taxable, IRA, 401(k), HYSA, etc.). Runs entirely on your
own machine; no data leaves the box except outbound calls to Yahoo Finance for
price lookups.

You import broker CSVs (Fidelity, Robinhood, Interactive Brokers) or enter
transactions manually; it computes per-account holdings, time-weighted return,
allocation breakdowns, and a value-over-time chart from the transaction history.

## Features

**Data entry**
- Multi-broker CSV import with column-mapping preview
  - Fidelity (transaction history, including 401(k) Contribution rows)
  - Robinhood (account history)
  - Interactive Brokers (Activity Statement)
- Manual transaction entry for HYSA, manual buys, fees, etc.
- Idempotent re-import: dedup on `(account, date, type, amount, instrument, quantity, note)`
- Bulk-delete / bulk-edit for accounts, instruments, transactions, snapshots

**Modeling**
- Cash sweep balances tracked as synthetic instruments (`SPAXX`, `ROBINHOOD-CASH`,
  `IBKR-CASH`) so deposits don't disappear between hitting the account and being
  invested
- 401(k) contributions automatically paired with deposit rows so TWR doesn't
  treat payroll inflows as price appreciation
- Multi-asset composition: an instrument can carry weights across asset classes
  (e.g., a target-date fund split 96% equity / 4% bond)
- Per-account horizon override (short/mid/long) per instrument

**Analytics**
- **Time-weighted return** for 3M / 6M / YTD / 1Y / 2Y / 3Y / All windows
  (annualized return shown for the All window)
- **Value over time** line chart
- **Net return rate** chart: `(value − cumulative principal) / principal`
- Time-range dropdown (3M, 6M, YTD, 1Y, 2Y, 3Y, All) re-zooms both charts
- Allocation pies by asset class, account, horizon sleeve, tax treatment

**Snapshot management**
- Live price refresh via yfinance (updates today's snapshot)
- Month-end snapshot backfill from full transaction history, with a per-symbol
  correction factor that compensates for yfinance returning split-adjusted
  historical prices

## Setup

Requires Python 3.10+.

```bash
git clone <your-fork-url> portfolio
cd portfolio
python3 -m venv .venv
source .venv/bin/activate          # or .venv/bin/activate.fish on fish
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/>.

The SQLite database lives at `portfolio.db` in the project root and is created
on first run. **Back this file up** — it holds all your data and is gitignored.

Optional sample data: `python seed.py` (wipes the existing DB first).

## Quick start workflow

1. **Accounts** (`/accounts`) — add each brokerage / IRA / 401(k) / cash account
   you want to track. Pick a tax treatment (`taxable`, `tax_deferred`,
   `tax_free`).
2. **Transactions** (`/transactions`) — either click "Import CSV" to bulk-import
   from a broker export, or add rows manually.
3. **Snapshots** (`/snapshots`) — click **⏪ Backfill history** to synthesize
   month-end snapshots from the full transaction history, then **↻ Refresh
   prices** any time to update today's value from yfinance.
4. **Dashboard** (`/`) — interactive value-over-time and net-return charts plus
   per-window TWR.

## CSV imports

`/import` accepts the raw broker export and shows a mapping preview where you
assign each broker-side account name to one of your tracked accounts. Defaults
to matching by name. After import you can re-run the same CSV safely — the
dedup key catches exact-duplicate rows.

| Broker | File expected | Notes |
|---|---|---|
| Fidelity | Transaction history CSV | Handles 401(k) Contribution column inversion and the Cash Management (TOD) symbol-less sweep rows |
| Robinhood | Account activity CSV | 27 Trans Codes mapped (Buy, Sell, ACH/RTP, CDIV, etc.); ACH CANCEL paired with redeposit; options skipped |
| Interactive Brokers | Activity Statement CSV | Hierarchical statement format; options skipped |

## How returns are computed

**Time-weighted return (TWR)** chains sub-period returns between consecutive
snapshot dates, netting out external deposits/withdrawals in each sub-period.
Insensitive to your contribution timing. This is the only return metric on the
dashboard — money-weighted (XIRR) measures are still in `app/analytics.py` if
you want to call them programmatically, but they spike on short windows with
large mid-period deposits and were intentionally removed from the UI.

**Net return rate** at each snapshot date d:
`(portfolio_value(d) − cumulative_principal(d)) / cumulative_principal(d)`
where `cumulative_principal` = running sum of deposits − withdrawals. This is
the metric brokerages typically show as "total return".

## Known limitations

- **yfinance and stock splits.** yfinance returns split-adjusted historical
  prices even with `auto_adjust=False`. The snapshot backfill compensates by
  anchoring each instrument's series to the user's first transaction price
  (correction factor). Works correctly for positions that didn't trade through
  a split; mixed pre/post-split transactions on the same instrument are not
  fully reconciled.
- **Private funds without yfinance coverage** (e.g., 403(b) collective trust
  units): the backfill falls back to LOCF from transaction prices. Mid-month
  NAV moves between contributions are not captured.
- **Pre-import cash.** If a brokerage account had cash before the earliest CSV
  row, that opening balance is missing from the model. The cash sweep
  instrument may show a slightly negative balance as a result.
- **Single user, single currency.** USD only. No multi-user auth.

## Project layout

```
portfolio/
├── app/
│   ├── main.py                 # FastAPI routes
│   ├── db.py                   # SQLite connection + idempotent migrations
│   ├── analytics.py            # holdings, TWR, XIRR, allocations
│   ├── importer.py             # canonical-CSV → DB with dedup
│   ├── prices.py               # yfinance wrapper (current + history)
│   ├── converters/
│   │   ├── fidelity.py
│   │   ├── robinhood.py
│   │   └── ibkr.py
│   └── templates/              # Jinja2 templates
├── tests/
│   └── test_analytics.py
├── schema.sql                  # SQLite schema
├── seed.py                     # optional sample data
├── requirements.txt
└── portfolio.db                # gitignored — your real data
```

## Tests

```bash
python -m unittest discover tests
```

## License

Apache 2.0. See [LICENSE](LICENSE.txt).

## Possible next steps

- Per-holding cost basis & unrealized gain column
- Rebalancing target weights with drift indicator
- Daily (not month-end) snapshot resolution for finer-grained charts
