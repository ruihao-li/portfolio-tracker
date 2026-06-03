"""Convert a Fidelity transaction-history CSV to our canonical format.

Defaults applied (per user-selected import policy):
  - Skip the "Cash Management (Individual - TOD)" account entirely (it's a
    checking-style account; the bulk of its activity is ATM/payroll/debit-card
    noise that doesn't belong in a portfolio tracker).
  - Treat 401k-style "Contributions" as `buy` directly (contributions auto-invest
    into a target-date fund; recording a parallel deposit would double-count).
  - Skip "Change in Account Value" rows (informational, not a transaction).
  - For rows where Symbol is empty but Description names a private fund (e.g.
    a 403(b) collective trust), synthesize a pseudo-symbol from the description
    so the position can still be tracked.

Action-column classification is regex-based (first match wins). Anything not
matching a rule is skipped and reported as a warning.

CLI:  python -m app.converters.fidelity path/to/raw.csv > canonical.csv
"""
import csv
import io
import re
import sys
from datetime import datetime


SKIPPED_ACCOUNTS: set[str] = set()

# Fidelity Cash Management core cash is held as SPAXX. Symbol-less cash rows
# and cash used for ETF trades need SPAXX quantity adjustments so reconstructed
# holdings match the account's actual sweep balance.
CASH_MGMT_ACCOUNT_RE = re.compile(r"Cash Management", re.I)
CASH_MGMT_CORE_SYMBOL = "SPAXX"
CASH_MGMT_CORE_NAME = "FIDELITY GOVERNMENT MONEY MARKET"

# A symbol-less Cash Mgmt row whose action matches this is an INTERNAL event
# (SPAXX paying its monthly dividend, which auto-reinvests into more SPAXX).
# It must not be treated as an external deposit even though the sign is positive.
CASH_MGMT_INTERNAL_RE = re.compile(r"REINVESTMENT", re.I)
CONTRIBUTION_RE = re.compile(r"^Contribution", re.I)

# (regex, mapped_type, needs_symbol). If mapped_type is None, the row is skipped silently.
ACTION_RULES: list[tuple[re.Pattern, str | None, bool]] = [
    (re.compile(r"Change in Account Value",                                re.I), None,        False),
    (re.compile(r"^Contribution",                                          re.I), "buy",       True),
    (re.compile(r"REINVESTMENT",                                           re.I), "buy",       True),
    (re.compile(r"YOU BOUGHT",                                             re.I), "buy",       True),
    (re.compile(r"YOU SOLD",                                               re.I), "sell",      True),
    (re.compile(r"DIVIDEND RECEIVED|^Dividend\b",                          re.I), "dividend",  True),
    (re.compile(r"RECORDKEEPING FEE|ADMINISTRATIVE FEES|^Fee\b|Maintenance Fee",
                                                                            re.I), "fee",       False),
    (re.compile(r"REVENUE CREDIT|INTEREST EARNED",                          re.I), "interest",  False),
    (re.compile(r"DIRECT DEPOSIT|Electronic Funds Transfer Received"
                r"|CHECK RECEIVED|Wire Tfr In|Transfer In",                 re.I), "deposit",   False),
    (re.compile(r"Electronic Funds Transfer Sent|Disbursement"
                r"|Wire Tfr Out|Transfer Out",                              re.I), "withdraw",  False),
]


def _parse_date(s: str) -> str:
    return datetime.strptime(s.strip(), "%m/%d/%Y").date().isoformat()


def _synth_symbol(description: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9]+", "-", (description or "").upper()).strip("-")
    return cleaned[:30] or ""


def _parse_float(s: str) -> float | None:
    s = (s or "").strip().replace(",", "")
    if not s or s == "-":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def convert(raw_text: str) -> tuple[str, list[str]]:
    # Fidelity exports a UTF-8 BOM plus one or two blank leading lines before the header.
    if raw_text.startswith("﻿"):
        raw_text = raw_text[1:]
    raw_text = raw_text.lstrip("\r\n")

    reader = csv.DictReader(io.StringIO(raw_text))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["date", "account", "type", "amount", "symbol", "quantity", "price", "note"])

    warnings: list[str] = []
    if not reader.fieldnames or "Run Date" not in reader.fieldnames:
        return out.getvalue(), [
            "Could not find 'Run Date' header — is this really a Fidelity transaction-history CSV?"
        ]

    for row in reader:
        run_date_raw = (row.get("Run Date") or "").strip()
        if not run_date_raw:
            continue  # footer / blank
        try:
            date_iso = _parse_date(run_date_raw)
        except ValueError:
            continue  # not a data row

        account = (row.get("Account") or "").strip().strip('"')
        if account in SKIPPED_ACCOUNTS:
            continue

        action = (row.get("Action") or "").strip()
        symbol = (row.get("Symbol") or "").strip().strip('"')
        description = (row.get("Description") or "").strip().strip('"')
        amount = _parse_float(row.get("Amount ($)"))
        if amount is None:
            warnings.append(f"{date_iso} {account}: missing/bad amount, skipped")
            continue
        signed_amount = amount
        amount = abs(amount)

        if CASH_MGMT_ACCOUNT_RE.search(account) and not symbol:
            if amount == 0:
                continue
            fmt_amt = f"{amount:.4f}".rstrip("0").rstrip(".") or "0"
            # External cash crossed the portfolio boundary (paycheck, EFT, ATM,
            # debit card, etc.) unless this is an internal SPAXX dividend
            # reinvestment. Emit a deposit/withdraw so TWR/IRR see it.
            if not CASH_MGMT_INTERNAL_RE.search(action):
                flow_type = "deposit" if signed_amount > 0 else "withdraw"
                writer.writerow([date_iso, account, flow_type, fmt_amt, "", "", "", action[:120]])
            # SPAXX sweep row tracking the resulting balance inside the account.
            sweep_type = "buy" if signed_amount > 0 else "sell"
            writer.writerow([
                date_iso, account, sweep_type, fmt_amt,
                CASH_MGMT_CORE_SYMBOL, fmt_amt, "1", action[:120],
            ])
            continue

        tx_type = None
        needs_symbol = False
        skip = False
        for pattern, mapped, ns in ACTION_RULES:
            if pattern.search(action):
                if mapped is None:
                    skip = True
                else:
                    tx_type = mapped
                    needs_symbol = ns
                break
        if skip:
            continue
        if tx_type is None:
            warnings.append(f"{date_iso} {account}: unmapped action '{action[:60]}'")
            continue

        # Column-inversion quirk for Fidelity 401k Contribution rows: the column
        # labelled "Price ($)" is actually the unit count (Fidelity reports plan-
        # specific CIT units that differ in scale between share classes). The
        # real per-share NAV is Amount / Price. We can confirm this because on
        # the same date the same fund shows different "Price" values across
        # share classes but identical Amount/Price ratios. So when Quantity is
        # empty but Price has a value, treat Price AS the quantity.
        price = None
        quantity = None
        price_col = _parse_float(row.get("Price ($)"))
        qty_col = _parse_float(row.get("Quantity"))
        if (
            not CASH_MGMT_ACCOUNT_RE.search(account)
            and price_col is not None
            and price_col != 0
            and tx_type in ("dividend", "fee")
        ):
            quantity = abs(price_col)
            price = amount / quantity if quantity else None
            tx_type = "buy" if tx_type == "dividend" else "sell"

        if tx_type in ("buy", "sell"):
            if qty_col is not None:
                # Normal brokerage row (e.g., REINVESTMENT in Cash Mgmt).
                quantity = abs(qty_col)
                price = abs(price_col) if price_col is not None else None
            elif price_col is not None and price_col != 0:
                # 401k-style row: Price column is actually the unit count.
                quantity = abs(price_col)
                price = amount / quantity if quantity else None

        # Synthesize a symbol from Description for private funds with no ticker.
        if not symbol and description and description != "No Description":
            symbol = _synth_symbol(description)

        if needs_symbol and not symbol:
            warnings.append(f"{date_iso} {account}: {tx_type} without symbol, skipped ({action[:40]})")
            continue

        note = action[:120]
        fmt_amt = f"{amount:.4f}".rstrip("0").rstrip(".") or "0"
        # A 401k Contribution row is an external payroll deduction landing in the
        # account, which immediately auto-buys the target-date fund. Emit a paired
        # deposit so TWR/IRR see the cash inflow; the buy row alone would make the
        # contribution look like magical appreciation.
        if CONTRIBUTION_RE.match(action) and tx_type == "buy":
            writer.writerow([date_iso, account, "deposit", fmt_amt, "", "", "", "Contribution (paired)"])
        writer.writerow([
            date_iso,
            account,
            tx_type,
            fmt_amt,
            symbol,
            "" if quantity is None else f"{quantity:.6f}".rstrip("0").rstrip("."),
            "" if price is None else f"{price:.6f}".rstrip("0").rstrip("."),
            note,
        ])

        if (
            CASH_MGMT_ACCOUNT_RE.search(account)
            and symbol
            and symbol.upper() != CASH_MGMT_CORE_SYMBOL
            and tx_type in ("buy", "sell")
            and signed_amount
        ):
            sweep_type = "buy" if signed_amount > 0 else "sell"
            writer.writerow([
                date_iso,
                account,
                sweep_type,
                f"{amount:.4f}".rstrip("0").rstrip(".") or "0",
                CASH_MGMT_CORE_SYMBOL,
                f"{amount:.4f}".rstrip("0").rstrip(".") or "0",
                "1",
                f"SPAXX sweep offset for {symbol} {tx_type}: {note}"[:120],
            ])

    return out.getvalue(), warnings


if __name__ == "__main__":
    src = sys.stdin.read() if len(sys.argv) < 2 else open(sys.argv[1], encoding="utf-8").read()
    canonical, warns = convert(src)
    sys.stdout.write(canonical)
    for w in warns:
        sys.stderr.write(f"WARN: {w}\n")
