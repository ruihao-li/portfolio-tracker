"""CSV/TSV importers for snapshots and transactions.

Accepts pasted text or uploaded file bodies. Auto-detects delimiter.
Column names are case-insensitive; whitespace tolerant; currency symbols
and thousands separators in numeric cells are stripped.

Each importer returns (imported_count, errors[]); errors are per-row strings
so the user can see exactly which rows failed.
"""
import csv
import io
import re
from datetime import datetime

VALID_TX_TYPES = {"buy", "sell", "deposit", "withdraw", "dividend", "interest", "fee"}

SNAPSHOT_COLS = ("date", "account", "symbol", "quantity", "market_value")
TRANSACTION_COLS = ("date", "account", "type", "amount")  # symbol/quantity/price/note optional


def _strip_money(s: str) -> str:
    return re.sub(r"[\$,\s]", "", s or "")


def _parse_csv(text: str) -> list[dict]:
    text = (text or "").strip()
    if not text:
        return []
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    rows = []
    for row in reader:
        if not row:
            continue
        clean = {
            (k.strip().lower() if k else ""): (v.strip() if isinstance(v, str) else v)
            for k, v in row.items()
            if k is not None
        }
        if any(v for v in clean.values()):  # skip fully-blank rows
            rows.append(clean)
    return rows


def _validate_columns(rows: list[dict], required: tuple[str, ...]) -> str | None:
    if not rows:
        return "No data rows found."
    headers = set(rows[0].keys())
    missing = [c for c in required if c not in headers]
    if missing:
        return f"Missing required column(s): {', '.join(missing)}"
    return None


def import_snapshots(conn, text: str) -> tuple[int, list[str]]:
    rows = _parse_csv(text)
    err = _validate_columns(rows, SNAPSHOT_COLS)
    if err:
        return 0, [err]

    accounts = {a["name"].lower(): a["id"] for a in conn.execute("SELECT * FROM accounts").fetchall()}
    instruments = {i["symbol"].upper(): i["id"] for i in conn.execute("SELECT * FROM instruments").fetchall()}

    imported, errors = 0, []
    for idx, row in enumerate(rows, start=2):  # row 1 = header
        try:
            date_ = row["date"]
            datetime.strptime(date_, "%Y-%m-%d")
            acct_name = row["account"]
            acct_id = accounts.get(acct_name.lower())
            if not acct_id:
                raise ValueError(f"account '{acct_name}' not found (add it on the Accounts page first)")
            symbol = (row["symbol"] or "").upper()
            inst_id = instruments.get(symbol)
            if not inst_id:
                raise ValueError(f"symbol '{symbol}' not found (add it on the Instruments page first)")
            qty = float(_strip_money(row["quantity"]))
            mv = float(_strip_money(row["market_value"]))
            conn.execute(
                """INSERT OR REPLACE INTO snapshots
                   (date, account_id, instrument_id, quantity, market_value)
                   VALUES (?,?,?,?,?)""",
                (date_, acct_id, inst_id, qty, mv),
            )
            imported += 1
        except (KeyError, ValueError) as e:
            errors.append(f"Row {idx}: {e}")
    return imported, errors


def _tx_dedup_key(account_id, date_, type_, amount, instrument_id, quantity, price, note):
    """Stable key for detecting exact-duplicate transactions across imports."""
    return (
        account_id,
        date_,
        type_,
        round(float(amount), 4),
        instrument_id,
        round(float(quantity), 6) if quantity is not None else None,
        round(float(price), 6) if price is not None else None,
        (note or "").strip(),
    )


def import_transactions(conn, text: str) -> tuple[int, list[str]]:
    rows = _parse_csv(text)
    err = _validate_columns(rows, TRANSACTION_COLS)
    if err:
        return 0, [err]

    accounts = {a["name"].lower(): a["id"] for a in conn.execute("SELECT * FROM accounts").fetchall()}
    instruments = {i["symbol"].upper(): i["id"] for i in conn.execute("SELECT * FROM instruments").fetchall()}

    # Snapshot existing transactions so we can skip rows that already exist.
    # We dedup only against the pre-import state — identical rows WITHIN the
    # current import batch still all get inserted (preserves legitimate same-day
    # same-amount duplicates that were intentionally entered).
    existing_keys: set = set()
    for r in conn.execute(
        "SELECT account_id, date, type, amount, instrument_id, quantity, price, note FROM transactions"
    ).fetchall():
        existing_keys.add(_tx_dedup_key(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7]))

    imported, skipped_dup, errors = 0, 0, []
    for idx, row in enumerate(rows, start=2):
        try:
            date_ = row["date"]
            datetime.strptime(date_, "%Y-%m-%d")
            acct_name = row["account"]
            acct_id = accounts.get(acct_name.lower())
            if not acct_id:
                raise ValueError(f"account '{acct_name}' not found")
            type_ = (row["type"] or "").lower()
            if type_ not in VALID_TX_TYPES:
                raise ValueError(f"type '{type_}' not in {sorted(VALID_TX_TYPES)}")
            amount = float(_strip_money(row["amount"]))

            symbol = (row.get("symbol") or "").upper()
            inst_id = None
            if symbol:
                inst_id = instruments.get(symbol)
                if not inst_id:
                    raise ValueError(f"symbol '{symbol}' not found")

            qty_s = _strip_money(row.get("quantity", ""))
            prc_s = _strip_money(row.get("price", ""))
            quantity = float(qty_s) if qty_s else None
            price = float(prc_s) if prc_s else None
            note = (row.get("note") or "").strip() or None

            key = _tx_dedup_key(acct_id, date_, type_, amount, inst_id, quantity, price, note)
            if key in existing_keys:
                skipped_dup += 1
                continue

            conn.execute(
                """INSERT INTO transactions
                     (date, account_id, instrument_id, type, quantity, price, amount, note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (date_, acct_id, inst_id, type_, quantity, price, amount, note),
            )
            imported += 1
        except (KeyError, ValueError) as e:
            errors.append(f"Row {idx}: {e}")

    if skipped_dup:
        errors.insert(0, f"Skipped {skipped_dup} row(s) already present in the database (exact duplicates of existing transactions).")
    return imported, errors
