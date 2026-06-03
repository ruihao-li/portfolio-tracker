"""Convert a Robinhood account-history CSV to our canonical format.

Robinhood exports one consolidated CSV (single implicit account) with columns:
  Activity Date, Process Date, Settle Date, Instrument, Description,
  Trans Code, Quantity, Price, Amount

Quirks worth knowing:
  - Description cells contain literal newlines (fund name + a CUSIP line);
    csv.reader handles multi-line quoted fields natively.
  - Amount uses accounting format: "$8,000.00" positive, "($7.16)" negative.
    Sign matters for ACH/RTP (deposit vs withdraw); other codes have implicit direction.
  - Dates are M/D/YYYY without zero-padding.
  - Last line is a marketing-disclaimer footer (single column past column 9).

Trans Code classification (per user-selected default policy):
  Direct mapping:
    Buy/Sell            -> buy/sell
    SCXL                -> buy   (sale cancellation re-acquires the shares)
    CDIV/MDIV/LCAP/CIL  -> dividend
    DCF                 -> deposit (debit-card funding)
    INT/SLIP            -> interest (stock-lending income is interest-like)
    AFEE/DFEE/DTAX/
      GOLD/MINT         -> fee
  Sign-aware:
    ACH, RTP            -> deposit if amount > 0 else withdraw
  Skipped silently:
    BTO/BTC/STO/STC,
      OEXP/OASGN        -> option trades and lifecycle events
    REC                 -> free-stock promotional rewards
  Split/reorg adjustments:
    SPL, SPR            -> zero-dollar buy/sell quantity adjustments. Robinhood
                           marks old shares removed with an "S" suffix in Quantity.

CLI:  python -m app.converters.robinhood path/to/raw.csv > canonical.csv
"""
import csv
import io
import re
import sys
from datetime import datetime


DIRECT_TYPE_MAP: dict[str, str] = {
    "Buy":   "buy",
    "Sell":  "sell",
    "SCXL":  "buy",
    "CDIV":  "dividend",
    "MDIV":  "dividend",
    "LCAP":  "dividend",
    "CIL":   "dividend",
    "DCF":   "deposit",
    "INT":   "interest",
    "SLIP":  "interest",
    "AFEE":  "fee",
    "DFEE":  "fee",
    "DTAX":  "fee",
    "GOLD":  "fee",
    "MINT":  "fee",
}

SIGN_AWARE_TYPE_MAP: dict[str, tuple[str, str]] = {
    "ACH": ("deposit", "withdraw"),
    "RTP": ("deposit", "withdraw"),
}

SPLIT_CODES = {"SPL", "SPR"}

SKIP_CODES = {"BTO", "BTC", "STO", "STC", "OEXP", "OASGN", "REC"}

DEFAULT_ACCOUNT = "Robinhood"

# Synthetic instrument representing the brokerage cash sweep balance. Every
# event that moves money into or out of cash emits a paired row against this
# symbol — without it, TWR mis-attributes deposits-then-invest patterns as
# magical appreciation when the deposit and the purchase fall in different
# snapshot intervals.
CASH_SYMBOL = "ROBINHOOD-CASH"
CASH_IN_TYPES = {"deposit", "sell", "dividend", "interest"}
CASH_OUT_TYPES = {"withdraw", "buy", "fee"}


def _parse_date(s: str) -> str:
    return datetime.strptime(s.strip(), "%m/%d/%Y").date().isoformat()


def _parse_money(s: str) -> float | None:
    """Accounting format: '$1,234.56' -> 1234.56, '($7.16)' -> -7.16, '' -> None."""
    s = (s or "").strip()
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").lstrip("$").replace(",", "").replace(" ", "")
    if not s:
        return None
    try:
        v = float(s)
        return -v if neg else v
    except ValueError:
        return None


def _parse_qty(s: str) -> float | None:
    s = (s or "").strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_split_qty(s: str) -> tuple[str, float] | None:
    """Return (tx_type, quantity) for Robinhood split/reorg quantity cells.

    Robinhood uses a trailing "S" to denote old shares surrendered/removed.
    Plain numeric quantities are shares received.
    """
    raw = (s or "").strip().replace(",", "")
    if not raw:
        return None
    surrendered = raw.upper().endswith("S")
    if surrendered:
        raw = raw[:-1]
    try:
        qty = abs(float(raw))
    except ValueError:
        return None
    if qty == 0:
        return None
    return ("sell" if surrendered else "buy", qty)


def _clean_desc(s: str) -> str:
    line = (s or "").split("\n")[0].strip()
    line = re.sub(r"\s+CUSIP:.*$", "", line, flags=re.I)
    return line[:120]


def convert(raw_text: str) -> tuple[str, list[str]]:
    if raw_text.startswith("﻿"):
        raw_text = raw_text[1:]
    reader = csv.DictReader(io.StringIO(raw_text))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["date", "account", "type", "amount", "symbol", "quantity", "price", "note"])

    if not reader.fieldnames or "Activity Date" not in reader.fieldnames:
        return out.getvalue(), [
            "Could not find 'Activity Date' header — is this really a Robinhood export?"
        ]

    warnings: list[str] = []

    for row in reader:
        act_date = (row.get("Activity Date") or "").strip()
        if not act_date:
            continue  # blank row or trailing disclaimer
        try:
            date_iso = _parse_date(act_date)
        except ValueError:
            continue

        code = (row.get("Trans Code") or "").strip()
        if not code or code in SKIP_CODES:
            continue

        amount = _parse_money(row.get("Amount"))
        symbol = (row.get("Instrument") or "").strip().upper()
        note = _clean_desc(row.get("Description") or "")

        split_adjustment = None
        if code in SPLIT_CODES:
            split_adjustment = _parse_split_qty(row.get("Quantity"))
            if not split_adjustment:
                warnings.append(f"{date_iso}: {code} with invalid quantity, skipped")
                continue
            tx_type = split_adjustment[0]
            amount = 0.0
        elif code in DIRECT_TYPE_MAP:
            tx_type = DIRECT_TYPE_MAP[code]
        elif code in SIGN_AWARE_TYPE_MAP:
            if amount is None:
                warnings.append(f"{date_iso}: {code} with missing amount, skipped")
                continue
            tx_type = SIGN_AWARE_TYPE_MAP[code][0 if amount > 0 else 1]
        else:
            warnings.append(
                f"{date_iso}: unmapped Trans Code '{code}', skipped ({note!r})"
            )
            continue

        if tx_type in ("buy", "sell", "dividend") and not symbol:
            warnings.append(
                f"{date_iso}: {code} -> {tx_type} without symbol, skipped"
            )
            continue
        if amount is None and tx_type not in ("buy", "sell"):
            warnings.append(
                f"{date_iso}: {code} -> {tx_type} with missing amount, skipped"
            )
            continue

        qty = price = None
        if split_adjustment:
            qty = split_adjustment[1]
        elif tx_type in ("buy", "sell"):
            q = _parse_qty(row.get("Quantity"))
            if q is not None:
                qty = abs(q)
            p = _parse_money(row.get("Price"))
            if p is not None:
                price = abs(p)

        out_amount = abs(amount) if amount is not None else 0.0
        writer.writerow([
            date_iso,
            DEFAULT_ACCOUNT,
            tx_type,
            f"{out_amount:.4f}".rstrip("0").rstrip(".") or "0",
            symbol,
            "" if qty is None else f"{qty:.6f}".rstrip("0").rstrip("."),
            "" if price is None else f"{price:.6f}".rstrip("0").rstrip("."),
            note,
        ])

        if out_amount > 0 and not split_adjustment:
            if tx_type in CASH_IN_TYPES:
                cash_side = "buy"
            elif tx_type in CASH_OUT_TYPES:
                cash_side = "sell"
            else:
                cash_side = None
            if cash_side:
                fmt = f"{out_amount:.4f}".rstrip("0").rstrip(".") or "0"
                writer.writerow([
                    date_iso, DEFAULT_ACCOUNT, cash_side, fmt,
                    CASH_SYMBOL, fmt, "1",
                    f"Cash {cash_side} for {tx_type}: {note}"[:120],
                ])

    return out.getvalue(), warnings


if __name__ == "__main__":
    src = sys.stdin.read() if len(sys.argv) < 2 else open(sys.argv[1], encoding="utf-8").read()
    canonical, warns = convert(src)
    sys.stdout.write(canonical)
    for w in warns:
        sys.stderr.write(f"WARN: {w}\n")
