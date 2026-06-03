"""Convert an Interactive Brokers Activity Statement CSV to our canonical format.

IBKR exports a hierarchical CSV where each row's first column is a section
("Statement", "Summary", "Transaction History", ...) and the second column is
either "Header" or "Data". We walk the file, capture the Transaction History
header row, and then process each subsequent Data row in that section.

Defaults applied (per user-selected import policy):
  - Skip options trades — symbol like "SPY   210219P00340000" doesn't fit the
    asset class taxonomy of this tracker.
  - Skip "Commission Adjustment" rows tied to options (they share the option
    symbol, so the options filter catches them).
  - Map "Debit Interest" -> fee.

CLI:  python -m app.converters.ibkr path/to/raw.csv > canonical.csv
"""
import csv
import io
import re
import sys


OPTION_SYMBOL_RE = re.compile(r"^\w+\s+\d{6}[CP]\d{8}$")

# Synthetic cash-sweep symbol (see notes in app/converters/robinhood.py).
CASH_SYMBOL = "IBKR-CASH"
CASH_IN_TYPES = {"deposit", "sell", "dividend", "interest"}
CASH_OUT_TYPES = {"withdraw", "buy", "fee"}

TYPE_MAP: dict[str, str] = {
    "Buy":                   "buy",
    "Sell":                  "sell",
    "Dividend":              "dividend",
    "Payment in Lieu":       "dividend",   # cash-in-lieu when shares were loaned out on ex-div date
    "Deposit":               "deposit",
    "Withdrawal":            "withdraw",
    "Debit Interest":        "fee",
    "Other Fee":             "fee",
    "Credit Interest":       "interest",
    "Commission Adjustment": "fee",
}


def _f(s: str) -> float | None:
    s = (s or "").strip().replace(",", "")
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def convert(raw_text: str) -> tuple[str, list[str]]:
    reader = csv.reader(io.StringIO(raw_text))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["date", "account", "type", "amount", "symbol", "quantity", "price", "note"])

    warnings: list[str] = []
    tx_header: list[str] | None = None
    found_section = False

    for row in reader:
        if len(row) < 2:
            continue
        section, kind, *rest = row
        if section == "Transaction History":
            found_section = True
            if kind == "Header":
                tx_header = rest
                continue
            if kind != "Data" or tx_header is None:
                continue
            # Map row to header-keyed dict (allow ragged rows)
            data = dict(zip(tx_header, rest))

            symbol = (data.get("Symbol") or "").strip()
            if OPTION_SYMBOL_RE.match(symbol):
                continue  # silently drop options per default

            tx_type_raw = (data.get("Transaction Type") or "").strip()
            mapped_type = TYPE_MAP.get(tx_type_raw)
            if not mapped_type:
                warnings.append(
                    f"{data.get('Date','?')}: unmapped transaction type '{tx_type_raw}'"
                )
                continue

            net = _f(data.get("Net Amount"))
            if net is None:
                warnings.append(f"{data.get('Date','?')}: missing Net Amount, skipped")
                continue
            amount = abs(net)

            qty = price = None
            if mapped_type in ("buy", "sell"):
                qty_v = _f(data.get("Quantity"))
                if qty_v is not None:
                    qty = abs(qty_v)
                price = _f(data.get("Price"))

            if mapped_type in ("buy", "sell", "dividend") and not symbol or symbol == "-":
                if mapped_type == "dividend" and not symbol:
                    warnings.append(f"{data.get('Date','?')}: dividend without symbol, skipped")
                    continue
                if mapped_type in ("buy", "sell") and (not symbol or symbol == "-"):
                    warnings.append(f"{data.get('Date','?')}: {mapped_type} without symbol, skipped")
                    continue

            note = (data.get("Description") or "")[:120]

            date_iso = (data.get("Date") or "").strip()
            account_str = (data.get("Account") or "").strip()
            writer.writerow([
                date_iso,
                account_str,
                mapped_type,
                f"{amount:.4f}".rstrip("0").rstrip(".") or "0",
                "" if symbol == "-" else symbol,
                "" if qty is None else f"{qty:.6f}".rstrip("0").rstrip("."),
                "" if price is None else f"{price:.6f}".rstrip("0").rstrip("."),
                note,
            ])

            if amount > 0:
                if mapped_type in CASH_IN_TYPES:
                    cash_side = "buy"
                elif mapped_type in CASH_OUT_TYPES:
                    cash_side = "sell"
                else:
                    cash_side = None
                if cash_side:
                    fmt = f"{amount:.4f}".rstrip("0").rstrip(".") or "0"
                    writer.writerow([
                        date_iso, account_str, cash_side, fmt,
                        CASH_SYMBOL, fmt, "1",
                        f"Cash {cash_side} for {mapped_type}: {note}"[:120],
                    ])

    if not found_section:
        warnings.insert(0, "No 'Transaction History' section found — is this an IBKR Activity Statement?")
    return out.getvalue(), warnings


if __name__ == "__main__":
    src = sys.stdin.read() if len(sys.argv) < 2 else open(sys.argv[1], encoding="utf-8").read()
    canonical, warns = convert(src)
    sys.stdout.write(canonical)
    for w in warns:
        sys.stderr.write(f"WARN: {w}\n")
