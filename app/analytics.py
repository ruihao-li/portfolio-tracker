"""Portfolio analytics: holdings, allocations, time-weighted return, XIRR.

Conventions
-----------
* Snapshots define the value of each (account, instrument) on a given date.
* External cash flows = transactions of type 'deposit' or 'withdraw'.
  - deposit: amount is positive money INTO the portfolio
  - withdraw: amount is positive money OUT of the portfolio
* TWR chains sub-period returns between consecutive snapshot dates,
  treating cash flows in (s_prev, s_curr] as occurring at the end of the sub-period.
  This is a standard simplification; full Modified Dietz weights CFs by sub-period fraction.
* XIRR signs (investor's perspective):
  - initial value at start: outflow (negative)
  - deposit during window: outflow (negative)
  - withdraw during window: inflow (positive)
  - final value at end: inflow (positive)
"""
from collections import defaultdict
from datetime import date, datetime, timedelta


def _as_date(d):
    if isinstance(d, date):
        return d
    return datetime.strptime(d, "%Y-%m-%d").date()


def _as_iso(d):
    return _as_date(d).isoformat()


def holdings_at(conn, on_date):
    """Latest snapshot per (account, instrument) on or before on_date, with non-zero value."""
    rows = conn.execute(
        """
        SELECT s.account_id, s.instrument_id, s.quantity, s.market_value, s.date,
               i.symbol, i.asset_class,
               COALESCE(aih.horizon, i.horizon) AS horizon,
               a.name AS account_name, a.tax_treatment
        FROM snapshots s
        JOIN (
            SELECT account_id, instrument_id, MAX(date) AS max_date
            FROM snapshots
            WHERE date <= ?
            GROUP BY account_id, instrument_id
        ) latest
          ON latest.account_id = s.account_id
         AND latest.instrument_id = s.instrument_id
         AND latest.max_date = s.date
        JOIN instruments i ON i.id = s.instrument_id
        JOIN accounts    a ON a.id = s.account_id
        LEFT JOIN account_instrument_horizons aih
          ON aih.account_id = s.account_id
         AND aih.instrument_id = s.instrument_id
        WHERE s.market_value <> 0
        ORDER BY s.market_value DESC
        """,
        (_as_iso(on_date),),
    ).fetchall()
    return [dict(r) for r in rows]


def portfolio_value(conn, on_date) -> float:
    return sum(h["market_value"] for h in holdings_at(conn, on_date))


def external_cashflows(conn, after_date, through_date):
    """Cash flows in (after_date, through_date], signed: deposit positive, withdraw negative."""
    rows = conn.execute(
        """
        SELECT date, type, amount FROM transactions
        WHERE type IN ('deposit','withdraw')
          AND date >  ?
          AND date <= ?
        ORDER BY date
        """,
        (_as_iso(after_date), _as_iso(through_date)),
    ).fetchall()
    out = []
    for r in rows:
        signed = r["amount"] if r["type"] == "deposit" else -r["amount"]
        out.append((_as_date(r["date"]), signed))
    return out


def _snapshot_dates(conn, start_date, end_date):
    rows = conn.execute(
        "SELECT DISTINCT date FROM snapshots WHERE date >= ? AND date <= ? ORDER BY date",
        (_as_iso(start_date), _as_iso(end_date)),
    ).fetchall()
    return [_as_date(r["date"]) for r in rows]


def twr(conn, start_date, end_date):
    """Time-weighted return over [start_date, end_date], as a decimal (0.05 = 5%).
    Returns None if there are no snapshot dates after the window start.
    """
    start = _as_date(start_date)
    dates = [start]
    dates.extend(d for d in _snapshot_dates(conn, start_date, end_date) if d > start)
    if len(dates) < 2:
        return None
    cum = 1.0
    for i in range(1, len(dates)):
        v_prev = portfolio_value(conn, dates[i - 1])
        v_curr = portfolio_value(conn, dates[i])
        if v_prev <= 0:
            continue
        net_cf = sum(amt for _, amt in external_cashflows(conn, dates[i - 1], dates[i]))
        r = (v_curr - net_cf) / v_prev - 1.0
        cum *= 1.0 + r
    return cum - 1.0


def xirr(cashflows, guess=0.1, max_iter=100, tol=1e-9):
    """Newton-Raphson XIRR. cashflows = list of (date, amount). Returns annualized rate or None."""
    if not cashflows:
        return None
    cashflows = sorted(cashflows, key=lambda x: x[0])
    d0 = cashflows[0][0]
    years = [(d - d0).days / 365.0 for d, _ in cashflows]
    amounts = [a for _, a in cashflows]
    if not (any(a > 0 for a in amounts) and any(a < 0 for a in amounts)):
        return None
    rate = guess
    for _ in range(max_iter):
        f = sum(a / (1 + rate) ** y for a, y in zip(amounts, years))
        df = sum(-y * a / (1 + rate) ** (y + 1) for a, y in zip(amounts, years))
        if abs(df) < 1e-12:
            return None
        new_rate = rate - f / df
        if new_rate <= -1:
            new_rate = -0.999999
        if abs(new_rate - rate) < tol:
            return new_rate
        rate = new_rate
    return None


def money_weighted_return(conn, start_date, end_date):
    """XIRR over [start_date, end_date]. Returns annualized rate or None.

    Two valid regimes:
      1. v_start > 0  — the standard case: anchor with -v_start at start.
      2. v_start == 0 AND no deposits/withdraws exist before start_date — the
         "all-time" case: start was truly pre-portfolio, so cash flows alone
         (every in-window deposit + final v_end) determine the IRR. This lets
         us show an All-window IRR purely from transactions, even with no
         historical snapshots.
    Otherwise (v_start == 0 but prior cash flows existed) we can't anchor and
    return None — backfilled snapshots are required.
    """
    v_start = portfolio_value(conn, start_date)
    v_end = portfolio_value(conn, end_date)
    flows: list[tuple[date, float]] = []
    cf_start = start_date
    if v_start > 0:
        flows.append((_as_date(start_date), -v_start))
    else:
        prior = conn.execute(
            "SELECT 1 FROM transactions WHERE type IN ('deposit','withdraw') AND date < ? LIMIT 1",
            (_as_iso(start_date),),
        ).fetchone()
        if prior:
            return None
        # No anchor needed: shift cf window back 1 day so flows ON start_date count.
        cf_start = (_as_date(start_date) - timedelta(days=1)).isoformat()
    for d, signed in external_cashflows(conn, cf_start, end_date):
        flows.append((d, -signed))  # deposit (+ in our convention) -> investor outflow (-)
    flows.append((_as_date(end_date), v_end))
    return xirr(flows)


def allocation(conn, on_date, group_by):
    """group_by: one of 'asset_class','horizon','account','tax_treatment'.

    Allocation charts use positive asset holdings only. Negative cash or margin
    balances are liabilities, not assets, and would otherwise understate the
    corresponding asset bucket in a doughnut chart.

    For 'asset_class', if an instrument has rows in `instrument_composition`,
    its market_value is split across those weighted classes; otherwise the
    instrument's single `asset_class` field carries the full value.
    """
    field_map = {
        "asset_class": "asset_class",
        "horizon": "horizon",
        "account": "account_name",
        "tax_treatment": "tax_treatment",
    }
    if group_by not in field_map:
        raise ValueError(f"group_by must be one of {list(field_map)}")
    field = field_map[group_by]

    composition: dict[int, list[tuple[str, float]]] = {}
    if group_by == "asset_class":
        for r in conn.execute(
            "SELECT instrument_id, asset_class, weight_pct FROM instrument_composition"
        ).fetchall():
            composition.setdefault(r["instrument_id"], []).append(
                (r["asset_class"], r["weight_pct"])
            )

    totals = defaultdict(float)
    for h in holdings_at(conn, on_date):
        if h["market_value"] <= 0:
            continue
        if group_by == "asset_class" and h["instrument_id"] in composition:
            for cls, weight in composition[h["instrument_id"]]:
                totals[cls] += h["market_value"] * weight / 100.0
        else:
            totals[h[field]] += h["market_value"]
    total = sum(totals.values())
    return [
        {"label": k, "value": v, "pct": (v / total * 100.0) if total else 0.0}
        for k, v in sorted(totals.items(), key=lambda kv: -kv[1])
    ]
