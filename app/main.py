import sqlite3
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import List
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import analytics, converters, importer, prices
from .db import get_conn, init_db

BASE_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Portfolio Tracker", lifespan=lifespan)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
_HORIZONS = ("short", "mid", "long")
_DASHBOARD_WINDOWS = ("3M", "6M", "YTD", "1Y", "2Y", "3Y", "All")
_ASSET_CLASS_OPTIONS = (
    ("equity", "Equity"),
    ("treasury", "Treasury"),
    ("bond", "Bond"),
    ("cash", "Cash"),
    ("crypto", "Crypto"),
    ("real_estate", "Real estate"),
    ("other", "Other"),
)
_ASSET_CLASSES = tuple(v for v, _ in _ASSET_CLASS_OPTIONS)


def _split_adjustment_events(txs) -> list[tuple[str, float]]:
    """Infer zero-cash quantity-only split adjustments from buy/sell rows."""
    events: list[tuple[str, float]] = []
    running_qty = 0.0
    for t in txs:
        qty = t["qty"] or 0.0
        signed_qty = qty if t["type"] == "buy" else -qty
        before = running_qty
        after = running_qty + signed_qty
        is_adjustment = (
            qty > 0
            and abs(t["amount"] or 0.0) < 0.0001
            and (t["price"] or 0.0) <= 0
        )
        if is_adjustment and before > 0.0001 and after > 0.0001:
            ratio = after / before
            if abs(ratio - 1.0) > 0.01:
                events.append((t["date"], ratio))
        running_qty = after
    return events


def _price_correction_for_target(
    base_correction: float, split_events: list[tuple[str, float]], target: str
) -> float:
    """Return the yfinance close multiplier for this transaction quantity scale."""
    correction = base_correction
    if correction < 1.5 and correction > (1 / 1.5):
        return correction
    for event_date, ratio in split_events:
        if event_date <= target and ratio > 0:
            correction /= ratio
    return 1.0 if 0.95 <= correction <= 1.05 else correction


def _write_snapshot_if_changed(
    conn, date_: str, account_id: int, instrument_id: int, quantity: float,
    market_value: float, preserve_existing: bool = False
) -> str:
    """Insert/update a snapshot only when needed; return created/updated/unchanged/preserved."""
    existing = conn.execute(
        """SELECT quantity, market_value FROM snapshots
           WHERE date=? AND account_id=? AND instrument_id=?""",
        (date_, account_id, instrument_id),
    ).fetchone()
    if existing:
        if preserve_existing:
            return "preserved"
        if (
            abs((existing["quantity"] or 0.0) - quantity) < 0.000001
            and abs((existing["market_value"] or 0.0) - market_value) < 0.005
        ):
            return "unchanged"
        conn.execute(
            """UPDATE snapshots
                  SET quantity=?, market_value=?
                WHERE date=? AND account_id=? AND instrument_id=?""",
            (quantity, market_value, date_, account_id, instrument_id),
        )
        return "updated"
    conn.execute(
        """INSERT INTO snapshots
             (date, account_id, instrument_id, quantity, market_value)
           VALUES (?,?,?,?,?)""",
        (date_, account_id, instrument_id, quantity, market_value),
    )
    return "created"


def _backfill_targets(
    start_iso: str, today_iso: str, current_month_snapshot_dates: list[str]
) -> list[str]:
    from calendar import monthrange

    targets: list[str] = []
    y, m = int(start_iso[:4]), int(start_iso[5:7])
    ty, tm = int(today_iso[:4]), int(today_iso[5:7])
    while (y, m) <= (ty, tm):
        last = monthrange(y, m)[1]
        d = f"{y:04d}-{m:02d}-{last:02d}"
        if d > today_iso:
            d = today_iso
        targets.append(d)
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return sorted(set(targets + current_month_snapshot_dates))


def _window_start(today: date, label: str, conn) -> str | None:
    if label == "YTD":
        return date(today.year, 1, 1).isoformat()
    if label == "All":
        row = conn.execute(
            """
            SELECT MIN(d) AS d FROM (
              SELECT MIN(date) AS d FROM snapshots
              UNION ALL
              SELECT MIN(date) AS d FROM transactions
            )
            """
        ).fetchone()
        return row["d"]
    days = {"3M": 90, "6M": 180, "1Y": 365, "2Y": 365 * 2, "3Y": 365 * 3}[label]
    return (today - timedelta(days=days)).isoformat()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    today = date.today()
    today_iso = today.isoformat()
    with get_conn() as conn:
        holdings = analytics.holdings_at(conn, today_iso)
        total = sum(h["market_value"] for h in holdings)
        windows = {}
        for label in _DASHBOARD_WINDOWS:
            start = _window_start(today, label, conn)
            if not start or start >= today_iso:
                continue
            twr = analytics.twr(conn, start, today_iso)
            entry = {"start": start, "twr": twr}
            if label == "All" and twr is not None and twr > -1:
                start_d = date.fromisoformat(start)
                years = (today - start_d).days / 365.25
                if years > 0:
                    entry["twr_ann"] = (1 + twr) ** (1 / years) - 1
            windows[label] = entry
        breakdowns = {
            dim: analytics.allocation(conn, today_iso, dim)
            for dim in ("asset_class", "horizon", "account", "tax_treatment")
        }
        import bisect as _bisect
        cf_rows = conn.execute(
            "SELECT date, type, amount FROM transactions WHERE type IN ('deposit','withdraw') ORDER BY date"
        ).fetchall()
        cf_dates: list[str] = []
        cf_cum: list[float] = []
        running = 0.0
        for cr in cf_rows:
            running += cr["amount"] if cr["type"] == "deposit" else -cr["amount"]
            cf_dates.append(cr["date"])
            cf_cum.append(running)
        value_history: list[dict] = []
        return_history: list[dict] = []
        for r in conn.execute(
            "SELECT DISTINCT date FROM snapshots ORDER BY date"
        ).fetchall():
            d = r["date"]
            v = analytics.portfolio_value(conn, d)
            value_history.append({"date": d, "value": round(v, 2)})
            i = _bisect.bisect_right(cf_dates, d) - 1
            if i >= 0 and cf_cum[i] > 0:
                rate = (v - cf_cum[i]) / cf_cum[i]
                return_history.append({"date": d, "rate": round(rate, 6)})
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "today": today_iso,
            "total": total,
            "holdings": holdings,
            "windows": windows,
            "breakdowns": breakdowns,
            "value_history": value_history,
            "return_history": return_history,
            "dashboard_windows": _DASHBOARD_WINDOWS,
        },
    )


# ---------- accounts ----------
@app.get("/accounts", response_class=HTMLResponse)
def accounts_view(request: Request):
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY sort_order, id").fetchall()
        holding_rows = conn.execute(
            """
            WITH latest AS (
              SELECT account_id, instrument_id, MAX(date) AS d
              FROM snapshots
              GROUP BY account_id, instrument_id
            )
            SELECT s.account_id, s.instrument_id, s.quantity, s.market_value, s.date,
                   i.symbol, i.name AS instrument_name, i.asset_class,
                   COALESCE(aih.horizon, i.horizon) AS horizon
            FROM snapshots s
            JOIN latest l
              ON l.account_id = s.account_id
             AND l.instrument_id = s.instrument_id
             AND l.d = s.date
            JOIN instruments i ON i.id = s.instrument_id
            LEFT JOIN account_instrument_horizons aih
              ON aih.account_id = s.account_id
             AND aih.instrument_id = s.instrument_id
            WHERE s.quantity <> 0 OR s.market_value <> 0
            ORDER BY i.symbol COLLATE NOCASE
            """
        ).fetchall()
    holdings_by_account: dict[int, list] = {a["id"]: [] for a in rows}
    for h in holding_rows:
        holdings_by_account.setdefault(h["account_id"], []).append(h)
    return templates.TemplateResponse(
        request,
        "accounts.html",
        {
            "accounts": rows,
            "holdings_by_account": holdings_by_account,
            "horizons": _HORIZONS,
        },
    )


@app.post("/accounts")
def add_account(
    name: str = Form(...),
    custodian: str = Form(""),
    tax_treatment: str = Form(...),
):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO accounts (name, custodian, tax_treatment) VALUES (?,?,?)",
            (name.strip(), custodian.strip() or None, tax_treatment),
        )
    return RedirectResponse("/accounts", status_code=303)


@app.get("/accounts/{account_id}/edit", response_class=HTMLResponse)
def edit_account_view(request: Request, account_id: int):
    with get_conn() as conn:
        acct = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if not acct:
            return RedirectResponse("/accounts", status_code=303)
    return templates.TemplateResponse(
        request, "account_edit.html", {"acct": acct}
    )


@app.post("/accounts/{account_id}/edit")
def edit_account(
    account_id: int,
    name: str = Form(...),
    custodian: str = Form(""),
    tax_treatment: str = Form(...),
):
    with get_conn() as conn:
        conn.execute(
            """UPDATE accounts SET name=?, custodian=?, tax_treatment=?
               WHERE id=?""",
            (name.strip(), custodian.strip() or None, tax_treatment, account_id),
        )
    return RedirectResponse("/accounts", status_code=303)


@app.post("/accounts/{account_id}/delete")
def delete_account(account_id: int):
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM transactions WHERE account_id = ?) AS tx,
              (SELECT COUNT(*) FROM snapshots    WHERE account_id = ?) AS sn
            """,
            (account_id, account_id),
        ).fetchone()
        if row["tx"] or row["sn"]:
            msg = (f"Cannot delete: {row['tx']} transaction(s) and "
                   f"{row['sn']} snapshot(s) reference this account.")
            return RedirectResponse(f"/accounts?error={quote(msg)}", status_code=303)
        conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    return RedirectResponse("/accounts", status_code=303)


@app.post("/accounts/reorder")
def reorder_accounts(ids: List[int] = Form(default=[])):
    with get_conn() as conn:
        for order, aid in enumerate(ids, start=1):
            conn.execute(
                "UPDATE accounts SET sort_order = ? WHERE id = ?", (order, aid)
            )
    return Response(status_code=204)


_ACCOUNT_SORT_COLUMNS = {
    "name": "name COLLATE NOCASE",
    "tax_treatment": "tax_treatment, name COLLATE NOCASE",
    "custodian": "custodian COLLATE NOCASE, name COLLATE NOCASE",
}


@app.post("/accounts/sort")
def sort_accounts(by: str = Form(...)):
    order_clause = _ACCOUNT_SORT_COLUMNS.get(by)
    if not order_clause:
        return RedirectResponse("/accounts", status_code=303)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id FROM accounts ORDER BY {order_clause}"
        ).fetchall()
        for order, r in enumerate(rows, start=1):
            conn.execute(
                "UPDATE accounts SET sort_order = ? WHERE id = ?", (order, r["id"])
            )
    return RedirectResponse("/accounts", status_code=303)


@app.post("/accounts/{account_id}/instruments/{instrument_id}/horizon")
def update_account_instrument_horizon(
    account_id: int,
    instrument_id: int,
    horizon: str = Form(...),
):
    if horizon not in _HORIZONS:
        return RedirectResponse("/accounts", status_code=303)
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO account_instrument_horizons
              (account_id, instrument_id, horizon)
            VALUES (?,?,?)
            ON CONFLICT(account_id, instrument_id) DO UPDATE SET
              horizon = excluded.horizon
            """,
            (account_id, instrument_id, horizon),
        )
    return RedirectResponse(
        f"/accounts?open={account_id}#acct-{account_id}",
        status_code=303,
    )


# ---------- instruments ----------
@app.get("/instruments", response_class=HTMLResponse)
def instruments_view(request: Request, show_all: bool = False):
    with get_conn() as conn:
        total_count = conn.execute("SELECT COUNT(*) AS c FROM instruments").fetchone()["c"]
        if show_all:
            rows = conn.execute(
                "SELECT * FROM instruments ORDER BY sort_order, id"
            ).fetchall()
        else:
            # "Held" = at least one (account, instrument) whose LATEST snapshot has qty > 0.
            rows = conn.execute(
                """
                WITH latest AS (
                  SELECT account_id, instrument_id, MAX(date) AS d
                  FROM snapshots GROUP BY account_id, instrument_id
                )
                SELECT i.*
                FROM instruments i
                WHERE i.id IN (
                  SELECT DISTINCT s.instrument_id
                  FROM snapshots s
                  JOIN latest l
                    ON l.account_id = s.account_id
                   AND l.instrument_id = s.instrument_id
                   AND l.d = s.date
                  WHERE s.quantity > 0
                )
                ORDER BY i.sort_order, i.id
                """
            ).fetchall()
        compositions = {
            r["instrument_id"]: []
            for r in conn.execute(
                "SELECT DISTINCT instrument_id FROM instrument_composition"
            ).fetchall()
        }
        for r in conn.execute(
            "SELECT instrument_id, asset_class, weight_pct FROM instrument_composition"
        ).fetchall():
            compositions[r["instrument_id"]].append(
                {"asset_class": r["asset_class"], "weight_pct": r["weight_pct"]}
            )
    return templates.TemplateResponse(
        request,
        "instruments.html",
        {
            "instruments": rows,
            "compositions": compositions,
            "asset_class_options": _ASSET_CLASS_OPTIONS,
            "show_all": show_all,
            "shown_count": len(rows),
            "total_count": total_count,
        },
    )


@app.post("/instruments")
def add_instrument(
    symbol: str = Form(...),
    name: str = Form(""),
    asset_class: str = Form(...),
    auto_price: bool = Form(False),
):
    sym = symbol.strip().upper()
    resolved_name = name.strip()
    if not resolved_name and auto_price:
        resolved_name = prices.fetch_name(sym) or ""
    with get_conn() as conn:
        # Append at the end of the current order
        max_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) AS m FROM instruments"
        ).fetchone()["m"]
        try:
            conn.execute(
                """INSERT INTO instruments (symbol, name, asset_class, horizon, auto_price, sort_order)
                   VALUES (?,?,?,?,?,?)""",
                (sym, resolved_name or None, asset_class, "long",
                 1 if auto_price else 0, max_order + 1),
            )
        except sqlite3.IntegrityError:
            msg = f"Cannot add: symbol '{sym}' already exists."
            return RedirectResponse(f"/instruments?error={quote(msg)}", status_code=303)
    return RedirectResponse("/instruments", status_code=303)


@app.get("/instruments/{instrument_id}/edit", response_class=HTMLResponse)
def edit_instrument_view(request: Request, instrument_id: int):
    with get_conn() as conn:
        inst = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (instrument_id,)
        ).fetchone()
        if not inst:
            return RedirectResponse("/instruments", status_code=303)
    return templates.TemplateResponse(
        request,
        "instrument_edit.html",
        {
            "instrument": inst,
            "asset_class_options": _ASSET_CLASS_OPTIONS,
        },
    )


@app.post("/instruments/{instrument_id}/edit")
def edit_instrument(
    instrument_id: int,
    symbol: str = Form(...),
    name: str = Form(""),
    asset_class: str = Form(...),
    auto_price: bool = Form(False),
):
    sym = symbol.strip().upper()
    with get_conn() as conn:
        try:
            conn.execute(
                """
                UPDATE instruments
                   SET symbol=?, name=?, asset_class=?, auto_price=?
                 WHERE id=?
                """,
                (
                    sym,
                    name.strip() or None,
                    asset_class,
                    1 if auto_price else 0,
                    instrument_id,
                ),
            )
        except sqlite3.IntegrityError:
            msg = f"Cannot rename: symbol '{sym}' already exists."
            return RedirectResponse(f"/instruments?error={quote(msg)}", status_code=303)
    return RedirectResponse("/instruments", status_code=303)


@app.post("/instruments/{instrument_id}/asset-class")
def update_asset_class(instrument_id: int, asset_class: str = Form(...)):
    if asset_class not in _ASSET_CLASSES:
        return RedirectResponse("/instruments", status_code=303)
    with get_conn() as conn:
        conn.execute(
            "UPDATE instruments SET asset_class = ? WHERE id = ?",
            (asset_class, instrument_id),
        )
    return RedirectResponse("/instruments", status_code=303)


@app.post("/instruments/{instrument_id}/auto-price/toggle")
def toggle_auto_price(instrument_id: int):
    with get_conn() as conn:
        conn.execute(
            "UPDATE instruments SET auto_price = 1 - auto_price WHERE id = ?",
            (instrument_id,),
        )
    return RedirectResponse("/instruments", status_code=303)


@app.post("/instruments/{instrument_id}/horizon")
def update_horizon(instrument_id: int, horizon: str = Form(...)):
    if horizon not in _HORIZONS:
        return RedirectResponse("/instruments", status_code=303)
    with get_conn() as conn:
        conn.execute(
            "UPDATE instruments SET horizon = ? WHERE id = ?",
            (horizon, instrument_id),
        )
    return RedirectResponse("/instruments", status_code=303)


@app.get("/instruments/{instrument_id}/composition", response_class=HTMLResponse)
def edit_composition_view(request: Request, instrument_id: int):
    with get_conn() as conn:
        inst = conn.execute(
            "SELECT * FROM instruments WHERE id = ?", (instrument_id,)
        ).fetchone()
        if not inst:
            return RedirectResponse("/instruments", status_code=303)
        existing = {
            r["asset_class"]: r["weight_pct"]
            for r in conn.execute(
                "SELECT asset_class, weight_pct FROM instrument_composition WHERE instrument_id = ?",
                (instrument_id,),
            ).fetchall()
        }
    return templates.TemplateResponse(
        request,
        "instrument_composition.html",
        {
            "instrument": inst,
            "asset_classes": _ASSET_CLASSES,
            "existing": existing,
        },
    )


@app.post("/instruments/{instrument_id}/composition")
async def save_composition(request: Request, instrument_id: int):
    form = await request.form()
    weights: list[tuple[str, float]] = []
    for cls in _ASSET_CLASSES:
        raw = (form.get(f"weight_{cls}") or "").strip()
        if not raw:
            continue
        try:
            w = float(raw)
        except ValueError:
            continue
        if w > 0:
            weights.append((cls, w))

    if weights:
        total = sum(w for _, w in weights)
        if abs(total - 100.0) > 0.1:
            msg = f"Weights must sum to 100 (got {total:.2f}). Not saved."
            return RedirectResponse(
                f"/instruments/{instrument_id}/composition?error={quote(msg)}",
                status_code=303,
            )

    with get_conn() as conn:
        conn.execute(
            "DELETE FROM instrument_composition WHERE instrument_id = ?",
            (instrument_id,),
        )
        for cls, w in weights:
            conn.execute(
                "INSERT INTO instrument_composition (instrument_id, asset_class, weight_pct) VALUES (?,?,?)",
                (instrument_id, cls, w),
            )
    return RedirectResponse("/instruments", status_code=303)


@app.post("/instruments/reorder")
def reorder_instruments(ids: List[int] = Form(default=[])):
    with get_conn() as conn:
        for order, iid in enumerate(ids, start=1):
            conn.execute(
                "UPDATE instruments SET sort_order = ? WHERE id = ?", (order, iid)
            )
    return Response(status_code=204)


_INSTRUMENT_SORT_COLUMNS = {
    "symbol": "symbol COLLATE NOCASE",
    "name": "COALESCE(name, symbol) COLLATE NOCASE",
    "asset_class": "asset_class, symbol COLLATE NOCASE",
    "auto_price": "auto_price DESC, symbol COLLATE NOCASE",
}


@app.post("/instruments/sort")
def sort_instruments(by: str = Form(...)):
    order_clause = _INSTRUMENT_SORT_COLUMNS.get(by)
    if not order_clause:
        return RedirectResponse("/instruments", status_code=303)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id FROM instruments ORDER BY {order_clause}"
        ).fetchall()
        for order, r in enumerate(rows, start=1):
            conn.execute(
                "UPDATE instruments SET sort_order = ? WHERE id = ?",
                (order, r["id"]),
            )
    return RedirectResponse("/instruments", status_code=303)


@app.post("/instruments/{instrument_id}/delete")
def delete_instrument(instrument_id: int):
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT
              (SELECT COUNT(*) FROM transactions WHERE instrument_id = ?) AS tx,
              (SELECT COUNT(*) FROM snapshots    WHERE instrument_id = ?) AS sn
            """,
            (instrument_id, instrument_id),
        ).fetchone()
        if row["tx"] or row["sn"]:
            msg = (f"Cannot delete: {row['tx']} transaction(s) and "
                   f"{row['sn']} snapshot(s) reference this instrument.")
            return RedirectResponse(f"/instruments?error={quote(msg)}", status_code=303)
        conn.execute("DELETE FROM instruments WHERE id = ?", (instrument_id,))
    return RedirectResponse("/instruments", status_code=303)


# ---------- transactions ----------
def _maybe_int(s: str | None) -> int | None:
    """Treat '' and whitespace-only as None; otherwise int() or None on failure."""
    if s is None or not s.strip():
        return None
    try:
        return int(s)
    except ValueError:
        return None


@app.get("/transactions", response_class=HTMLResponse)
def transactions_view(
    request: Request,
    account_id: str | None = None,
    instrument_id: str | None = None,
):
    sel_account = _maybe_int(account_id)
    sel_instrument = _maybe_int(instrument_id)

    where: list[str] = []
    params: list = []
    if sel_account is not None:
        where.append("t.account_id = ?")
        params.append(sel_account)
    if sel_instrument is not None:
        where.append("t.instrument_id = ?")
        params.append(sel_instrument)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    with get_conn() as conn:
        total_count = conn.execute("SELECT COUNT(*) AS c FROM transactions").fetchone()["c"]
        txs = conn.execute(
            f"""
            SELECT t.*, a.name AS account_name, i.symbol AS instrument_symbol
            FROM transactions t
            JOIN accounts a ON a.id = t.account_id
            LEFT JOIN instruments i ON i.id = t.instrument_id
            {where_sql}
            ORDER BY t.date DESC, t.id DESC
            """,
            params,
        ).fetchall()
        accounts = conn.execute("SELECT * FROM accounts ORDER BY sort_order, id").fetchall()
        # Symbol filter only offers instruments that actually appear in transactions
        instruments_in_tx = conn.execute(
            """
            SELECT i.* FROM instruments i
            WHERE i.id IN (SELECT DISTINCT instrument_id FROM transactions
                           WHERE instrument_id IS NOT NULL)
            ORDER BY i.symbol COLLATE NOCASE
            """
        ).fetchall()
        # Add forms still need every instrument for the picker
        instruments = conn.execute(
            "SELECT * FROM instruments ORDER BY sort_order, id"
        ).fetchall()
    return templates.TemplateResponse(
        request,
        "transactions.html",
        {
            "transactions": txs,
            "accounts": accounts,
            "instruments": instruments,
            "instruments_in_tx": instruments_in_tx,
            "today": date.today().isoformat(),
            "selected_account_id": sel_account,
            "selected_instrument_id": sel_instrument,
            "shown_count": len(txs),
            "total_count": total_count,
        },
    )


@app.post("/transactions")
def add_transaction(
    date_: str = Form(..., alias="date"),
    account_id: int = Form(...),
    type: str = Form(...),
    amount: float = Form(...),
    instrument_id: str = Form(""),
    quantity: str = Form(""),
    price: str = Form(""),
    note: str = Form(""),
):
    iid = int(instrument_id) if instrument_id else None
    qty = float(quantity) if quantity else None
    prc = float(price) if price else None
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO transactions
              (date, account_id, instrument_id, type, quantity, price, amount, note)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (date_, account_id, iid, type, qty, prc, amount, note.strip() or None),
        )
    return RedirectResponse("/transactions", status_code=303)


@app.get("/transactions/{tx_id}/edit", response_class=HTMLResponse)
def edit_transaction_view(request: Request, tx_id: int):
    with get_conn() as conn:
        tx = conn.execute(
            "SELECT * FROM transactions WHERE id = ?", (tx_id,)
        ).fetchone()
        if not tx:
            return RedirectResponse("/transactions", status_code=303)
        accounts = conn.execute("SELECT * FROM accounts ORDER BY sort_order, id").fetchall()
        instruments = conn.execute("SELECT * FROM instruments ORDER BY sort_order, id").fetchall()
    return templates.TemplateResponse(
        request,
        "transaction_edit.html",
        {"tx": tx, "accounts": accounts, "instruments": instruments},
    )


@app.post("/transactions/{tx_id}/edit")
def edit_transaction(
    tx_id: int,
    date_: str = Form(..., alias="date"),
    account_id: int = Form(...),
    type: str = Form(...),
    amount: float = Form(...),
    instrument_id: str = Form(""),
    quantity: str = Form(""),
    price: str = Form(""),
    note: str = Form(""),
):
    iid = int(instrument_id) if instrument_id else None
    qty = float(quantity) if quantity else None
    prc = float(price) if price else None
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE transactions
               SET date=?, account_id=?, instrument_id=?, type=?,
                   quantity=?, price=?, amount=?, note=?
             WHERE id=?
            """,
            (date_, account_id, iid, type, qty, prc, amount,
             note.strip() or None, tx_id),
        )
    return RedirectResponse("/transactions", status_code=303)


@app.post("/transactions/{tx_id}/delete")
def delete_transaction(tx_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    return RedirectResponse("/transactions", status_code=303)


@app.post("/transactions/deduplicate")
def deduplicate_transactions():
    """Remove exact-duplicate transactions, keeping the lowest id per group.

    Two transactions are duplicates iff they match on:
      (account_id, date, type, amount, instrument_id, quantity, price, note).
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT id, account_id, date, type, amount, instrument_id, quantity, price, note
               FROM transactions ORDER BY id"""
        ).fetchall()
        seen: dict = {}
        to_delete: list[int] = []
        for r in rows:
            key = importer._tx_dedup_key(
                r["account_id"], r["date"], r["type"], r["amount"],
                r["instrument_id"], r["quantity"], r["price"], r["note"],
            )
            if key in seen:
                to_delete.append(r["id"])
            else:
                seen[key] = r["id"]
        if to_delete:
            placeholders = ",".join("?" * len(to_delete))
            conn.execute(
                f"DELETE FROM transactions WHERE id IN ({placeholders})", to_delete
            )
    msg = (f"Removed {len(to_delete)} duplicate transaction(s)."
           if to_delete else "No duplicates found.")
    return RedirectResponse(f"/transactions?msg={quote(msg)}", status_code=303)


@app.post("/transactions/bulk-delete")
def bulk_delete_transactions(ids: List[int] = Form(default=[])):
    if ids:
        placeholders = ",".join("?" * len(ids))
        with get_conn() as conn:
            conn.execute(
                f"DELETE FROM transactions WHERE id IN ({placeholders})", ids
            )
    return RedirectResponse("/transactions", status_code=303)


# ---------- snapshots ----------
@app.get("/snapshots", response_class=HTMLResponse)
def snapshots_view(request: Request, show_zero: bool = False):
    with get_conn() as conn:
        zero_filter = "" if show_zero else "WHERE s.quantity <> 0 OR s.market_value <> 0"
        snaps = conn.execute(
            f"""
            SELECT s.*, a.name AS account_name, i.symbol AS instrument_symbol
            FROM snapshots s
            JOIN accounts a    ON a.id = s.account_id
            JOIN instruments i ON i.id = s.instrument_id
            {zero_filter}
            ORDER BY s.date DESC, a.name, i.symbol
            """
        ).fetchall()
        total_count = conn.execute("SELECT COUNT(*) AS c FROM snapshots").fetchone()["c"]
        accounts = conn.execute("SELECT * FROM accounts ORDER BY sort_order, id").fetchall()
        instruments = conn.execute("SELECT * FROM instruments ORDER BY sort_order, id").fetchall()
    return templates.TemplateResponse(
        request,
        "snapshots.html",
        {
            "snapshots": snaps,
            "accounts": accounts,
            "instruments": instruments,
            "today": date.today().isoformat(),
            "show_zero": show_zero,
            "shown_count": len(snaps),
            "total_count": total_count,
        },
    )


@app.post("/snapshots")
def add_snapshot(
    date_: str = Form(..., alias="date"),
    account_id: int = Form(...),
    instrument_id: int = Form(...),
    quantity: float = Form(...),
    market_value: float = Form(...),
):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO snapshots
              (date, account_id, instrument_id, quantity, market_value)
            VALUES (?,?,?,?,?)
            """,
            (date_, account_id, instrument_id, quantity, market_value),
        )
    return RedirectResponse("/snapshots", status_code=303)


@app.get("/snapshots/{snap_id}/edit", response_class=HTMLResponse)
def edit_snapshot_view(request: Request, snap_id: int):
    with get_conn() as conn:
        snap = conn.execute(
            "SELECT * FROM snapshots WHERE id = ?", (snap_id,)
        ).fetchone()
        if not snap:
            return RedirectResponse("/snapshots", status_code=303)
        accounts = conn.execute("SELECT * FROM accounts ORDER BY sort_order, id").fetchall()
        instruments = conn.execute("SELECT * FROM instruments ORDER BY sort_order, id").fetchall()
    return templates.TemplateResponse(
        request,
        "snapshot_edit.html",
        {"snap": snap, "accounts": accounts, "instruments": instruments},
    )


@app.post("/snapshots/{snap_id}/edit")
def edit_snapshot(
    snap_id: int,
    date_: str = Form(..., alias="date"),
    account_id: int = Form(...),
    instrument_id: int = Form(...),
    quantity: float = Form(...),
    market_value: float = Form(...),
):
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE snapshots
               SET date=?, account_id=?, instrument_id=?,
                   quantity=?, market_value=?
             WHERE id=?
            """,
            (date_, account_id, instrument_id, quantity, market_value, snap_id),
        )
    return RedirectResponse("/snapshots", status_code=303)


@app.post("/snapshots/{snap_id}/delete")
def delete_snapshot(snap_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM snapshots WHERE id = ?", (snap_id,))
    return RedirectResponse("/snapshots", status_code=303)


@app.post("/snapshots/bulk-delete")
def bulk_delete_snapshots(ids: List[int] = Form(default=[])):
    if ids:
        placeholders = ",".join("?" * len(ids))
        with get_conn() as conn:
            conn.execute(
                f"DELETE FROM snapshots WHERE id IN ({placeholders})", ids
            )
    return RedirectResponse("/snapshots", status_code=303)


@app.post("/snapshots/rebuild-from-transactions")
def rebuild_snapshots_from_transactions():
    """Authoritative reconciliation between transactions and today's snapshots.

    Three passes:
      1. For each (account, instrument) with sum(buy.qty) - sum(sell.qty) > 0,
         INSERT OR REPLACE today's snapshot with the rebuilt quantity, priced
         via yfinance (auto_price=1) or the latest transaction price (fallback).
      2. For any account that has ZERO transactions, DELETE all of its snapshots.
         The account row stays so the user can re-import later.
      3. For accounts that still have transactions: any (account, instrument)
         whose latest snapshot has qty > 0 but is not in the current position
         set gets today's snapshot zeroed (closed position; audit trail kept).
    Caveat: passes 2 and 3 are destructive for purely-manual snapshots (cash
    positions hand-entered against instruments that have no buy/sell rows).
    """
    today = date.today().isoformat()
    created = 0
    zeroed = 0
    skipped: list[str] = []
    fetch_errors: list[str] = []
    with get_conn() as conn:
        positions = conn.execute(
            """
            SELECT
              t.account_id, t.instrument_id,
              i.symbol, i.auto_price,
              SUM(CASE WHEN t.type = 'buy'  THEN COALESCE(t.quantity, 0)
                       WHEN t.type = 'sell' THEN -COALESCE(t.quantity, 0)
                       ELSE 0 END) AS net_qty
            FROM transactions t
            JOIN instruments i ON i.id = t.instrument_id
            WHERE t.type IN ('buy','sell')
            GROUP BY t.account_id, t.instrument_id
            HAVING net_qty > 0.0001
            """
        ).fetchall()
        active_pairs = {(p["account_id"], p["instrument_id"]) for p in positions}

        if positions:
            auto_symbols = sorted({p["symbol"] for p in positions if p["auto_price"]})
            price_map: dict[str, float] = {}
            if auto_symbols:
                price_map, fetch_errors = prices.fetch_prices(auto_symbols)

            for p in positions:
                price = price_map.get(p["symbol"]) if p["auto_price"] else None
                if price is None:
                    last = conn.execute(
                        """SELECT price FROM transactions
                           WHERE account_id = ? AND instrument_id = ? AND price > 0
                           ORDER BY date DESC, id DESC LIMIT 1""",
                        (p["account_id"], p["instrument_id"]),
                    ).fetchone()
                    if last:
                        price = last["price"]
                if not price or price <= 0:
                    skipped.append(p["symbol"])
                    continue
                mv = round(p["net_qty"] * price, 2)
                conn.execute(
                    """INSERT OR REPLACE INTO snapshots
                         (date, account_id, instrument_id, quantity, market_value)
                       VALUES (?,?,?,?,?)""",
                    (today, p["account_id"], p["instrument_id"], p["net_qty"], mv),
                )
                created += 1

        # Reconcile snapshots with current transactions:
        #   (a) Accounts with ZERO transactions: delete all their snapshots outright.
        #       The account row stays so the user can re-import into it later.
        #   (b) Accounts that still have transactions but a specific (account,
        #       instrument) pair no longer nets to a position: zero today's
        #       snapshot for that pair (keeps the audit trail for closed positions).
        purged = conn.execute(
            """
            DELETE FROM snapshots
            WHERE account_id IN (
              SELECT a.id FROM accounts a
              LEFT JOIN transactions t ON t.account_id = a.id
              WHERE t.id IS NULL
            )
            """
        ).rowcount or 0

        orphans = conn.execute(
            """
            WITH latest AS (
              SELECT account_id, instrument_id, MAX(date) AS d
              FROM snapshots GROUP BY account_id, instrument_id
            )
            SELECT s.account_id, s.instrument_id
            FROM snapshots s
            JOIN latest l USING (account_id, instrument_id)
            WHERE l.d = s.date AND s.quantity > 0
              AND EXISTS (SELECT 1 FROM transactions t WHERE t.account_id = s.account_id)
            """
        ).fetchall()
        for op in orphans:
            key = (op["account_id"], op["instrument_id"])
            if key in active_pairs:
                continue
            conn.execute(
                """INSERT OR REPLACE INTO snapshots
                     (date, account_id, instrument_id, quantity, market_value)
                   VALUES (?,?,?,0,0)""",
                (today, key[0], key[1]),
            )
            zeroed += 1

    parts: list[str] = []
    if created:
        parts.append(f"Built {created} snapshot(s) for {today} from transactions.")
    if purged:
        parts.append(f"Purged {purged} snapshot(s) from accounts with no transactions.")
    if zeroed:
        parts.append(f"Zeroed {zeroed} closed position(s).")
    if not created and not purged and not zeroed:
        parts.append("No changes.")
    if skipped:
        parts.append(f"No price found for: {', '.join(sorted(set(skipped)))}.")
    if fetch_errors:
        parts.append("yfinance errors: " + "; ".join(fetch_errors[:3]))
    return RedirectResponse(f"/snapshots?msg={quote(' '.join(parts))}", status_code=303)


@app.post("/snapshots/backfill-history")
def backfill_snapshot_history():
    """Synthesize month-end historical snapshots from transactions + yfinance.

    For each (account, instrument) ever traded, walk every month-end between
    the earliest transaction and today. At each target date, compute net
    quantity from transactions on-or-before it; price it using the closest
    yfinance close on-or-before it; fall back to the most recent transaction
    price (LOCF) for symbols yfinance can't find (e.g. private 403(b) CITs).

    Idempotent on the (date, account, instrument) key: unchanged rows are left
    alone, changed historical rows are updated, and existing today-snapshots
    remain authoritative.
    """
    import bisect

    today_iso = date.today().isoformat()
    created = 0
    updated = 0
    unchanged = 0
    preserved = 0
    missing_price: set[str] = set()
    yf_errors: list[str] = []

    with get_conn() as conn:
        rng = conn.execute("SELECT MIN(date) AS lo FROM transactions").fetchone()
        if not rng or not rng["lo"]:
            return RedirectResponse(
                f"/snapshots?msg={quote('No transactions to backfill from.')}",
                status_code=303,
            )
        start_iso = rng["lo"]

        current_month_start = date.today().replace(day=1).isoformat()
        current_month_snapshot_dates = [
            r["date"]
            for r in conn.execute(
                """SELECT DISTINCT date FROM snapshots
                   WHERE date >= ? AND date <= ?
                   ORDER BY date""",
                (current_month_start, today_iso),
            ).fetchall()
        ]
        targets = _backfill_targets(start_iso, today_iso, current_month_snapshot_dates)

        # Fetch yfinance daily series once per auto-priced symbol over the full range.
        auto_syms = [
            r["symbol"]
            for r in conn.execute(
                """SELECT DISTINCT i.symbol
                   FROM transactions t JOIN instruments i ON i.id = t.instrument_id
                   WHERE t.type IN ('buy','sell') AND i.auto_price = 1 AND i.symbol <> ''"""
            ).fetchall()
        ]
        history, yf_errors = prices.fetch_price_history(auto_syms, start_iso, today_iso)

        pairs = conn.execute(
            """SELECT DISTINCT t.account_id, t.instrument_id, i.symbol,
                              (i.asset_class = 'cash') AS is_cash
               FROM transactions t JOIN instruments i ON i.id = t.instrument_id
               WHERE t.type IN ('buy','sell')"""
        ).fetchall()

        for p in pairs:
            acct, inst, sym, is_cash = (
                p["account_id"], p["instrument_id"], p["symbol"], bool(p["is_cash"])
            )
            txs = conn.execute(
                """SELECT date, type, COALESCE(quantity, 0) AS qty,
                          COALESCE(price, 0) AS price, COALESCE(amount, 0) AS amount
                   FROM transactions
                   WHERE account_id=? AND instrument_id=? AND type IN ('buy','sell')
                   ORDER BY date""",
                (acct, inst),
            ).fetchall()
            if not txs:
                continue
            tx_dates = [t["date"] for t in txs]
            tx_prices = [(t["date"], t["price"]) for t in txs if t["price"] > 0]
            tx_p_dates = [tp[0] for tp in tx_prices]

            yf_series = history.get(sym, [])
            yf_dates = [s[0] for s in yf_series]
            # yfinance back-adjusts historical prices for subsequent splits even
            # when auto_adjust=False, so ACB-style reverse splits show 2019
            # closes inflated 100×. Anchor the series to the user's first
            # transaction price (which is the real, un-split-adjusted market
            # price at that date) so historical mv = current cum_qty × scaled
            # price gives the realized value at the time.
            correction = 1.0
            if yf_series and tx_prices:
                first_tx_date, first_tx_price = tx_prices[0]
                i = bisect.bisect_right(yf_dates, first_tx_date) - 1
                if i >= 0 and yf_series[i][1] > 0 and first_tx_price > 0:
                    correction = first_tx_price / yf_series[i][1]
            split_events = _split_adjustment_events(txs)
            had_position = False

            for target in targets:
                k = bisect.bisect_right(tx_dates, target)
                if k == 0:
                    continue
                net_qty = sum(
                    (t["qty"] if t["type"] == "buy" else -t["qty"]) for t in txs[:k]
                )
                # Cash-class instruments may go negative (modeling artifact when
                # pre-window deposits aren't captured). Track them continuously
                # instead of treating "≤0" as a closure event.
                if not is_cash and net_qty <= 0.0001:
                    # Position just closed (or never opened). Write a single
                    # zero-mv marker at the closure month so holdings_at on
                    # later dates correctly excludes this pair.
                    if had_position:
                        result = _write_snapshot_if_changed(
                            conn, target, acct, inst, 0.0, 0.0,
                            preserve_existing=(target == today_iso),
                        )
                        if result == "created":
                            created += 1
                        elif result == "updated":
                            updated += 1
                        elif result == "unchanged":
                            unchanged += 1
                        elif result == "preserved":
                            preserved += 1
                        had_position = False
                    continue
                if is_cash and abs(net_qty) < 0.0001:
                    continue

                price = None
                if yf_series:
                    i = bisect.bisect_right(yf_dates, target) - 1
                    if i >= 0:
                        target_correction = _price_correction_for_target(
                            correction, split_events, target
                        )
                        price = yf_series[i][1] * target_correction
                if not price or price <= 0:
                    i = bisect.bisect_right(tx_p_dates, target) - 1
                    if i >= 0:
                        price = tx_prices[i][1]
                if not price or price <= 0:
                    missing_price.add(sym)
                    continue

                mv = round(net_qty * price, 2)
                result = _write_snapshot_if_changed(
                    conn, target, acct, inst, net_qty, mv,
                    preserve_existing=(target == today_iso),
                )
                if result == "created":
                    created += 1
                elif result == "updated":
                    updated += 1
                elif result == "unchanged":
                    unchanged += 1
                elif result == "preserved":
                    preserved += 1
                had_position = True

    parts = [
        f"Backfill checked {len(targets)} target date(s) "
        f"from {start_iso} to {today_iso}."
    ]
    changes = []
    if created:
        changes.append(f"created {created}")
    if updated:
        changes.append(f"updated {updated}")
    if unchanged:
        changes.append(f"unchanged {unchanged}")
    if preserved:
        changes.append(f"preserved today {preserved}")
    parts.append("; ".join(changes) + "." if changes else "No snapshot rows needed changes.")
    if missing_price:
        parts.append(f"No price found for: {', '.join(sorted(missing_price))}.")
    if yf_errors:
        parts.append(f"yfinance errors: {len(yf_errors)} symbol(s) — {'; '.join(yf_errors[:3])}")
    return RedirectResponse(f"/snapshots?msg={quote(' '.join(parts))}", status_code=303)


@app.post("/snapshots/refresh-prices")
def refresh_prices_route():
    today = date.today().isoformat()
    updated = 0
    skipped_no_price: list[str] = []
    with get_conn() as conn:
        positions = conn.execute(
            """
            SELECT i.id AS instrument_id, i.symbol, latest.account_id, latest.quantity
            FROM instruments i
            JOIN (
                SELECT s.account_id, s.instrument_id, s.quantity
                FROM snapshots s
                JOIN (
                    SELECT account_id, instrument_id, MAX(date) AS max_d
                    FROM snapshots
                    GROUP BY account_id, instrument_id
                ) m
                  ON m.account_id = s.account_id
                 AND m.instrument_id = s.instrument_id
                 AND m.max_d = s.date
                WHERE s.quantity > 0
            ) latest ON latest.instrument_id = i.id
            WHERE i.auto_price = 1
            """
        ).fetchall()

        if not positions:
            msg = "No auto-priced positions to refresh."
            return RedirectResponse(f"/snapshots?msg={quote(msg)}", status_code=303)

        symbols = sorted({p["symbol"] for p in positions})
        price_map, fetch_errors = prices.fetch_prices(symbols)

        for p in positions:
            price = price_map.get(p["symbol"])
            if price is None:
                skipped_no_price.append(p["symbol"])
                continue
            mv = round(p["quantity"] * price, 2)
            conn.execute(
                """INSERT OR REPLACE INTO snapshots
                     (date, account_id, instrument_id, quantity, market_value)
                   VALUES (?,?,?,?,?)""",
                (today, p["account_id"], p["instrument_id"], p["quantity"], mv),
            )
            updated += 1

    parts = [f"Refreshed {updated} snapshot(s) as of {today}."]
    if skipped_no_price:
        parts.append(f"No price for: {', '.join(sorted(set(skipped_no_price)))}.")
    if fetch_errors:
        parts.append("Errors: " + "; ".join(fetch_errors[:3]))
    return RedirectResponse(f"/snapshots?msg={quote(' '.join(parts))}", status_code=303)


# ---------- import ----------
@app.get("/import", response_class=HTMLResponse)
def import_view(request: Request):
    return templates.TemplateResponse(
        request, "import.html", {"result": None}
    )


async def _read_text(file: UploadFile | None, pasted: str) -> str:
    if file and file.filename:
        body = await file.read()
        return body.decode("utf-8", errors="replace")
    return pasted or ""


@app.post("/snapshots/import", response_class=HTMLResponse)
async def import_snapshots_route(
    request: Request,
    paste: str = Form(""),
    file: UploadFile = File(default=None),
):
    text = await _read_text(file, paste)
    with get_conn() as conn:
        imported, errors = importer.import_snapshots(conn, text)
    return templates.TemplateResponse(
        request,
        "import.html",
        {"result": {"kind": "snapshots", "imported": imported, "errors": errors}},
    )


@app.post("/transactions/import", response_class=HTMLResponse)
async def import_transactions_route(
    request: Request,
    paste: str = Form(""),
    file: UploadFile = File(default=None),
):
    text = await _read_text(file, paste)
    with get_conn() as conn:
        imported, errors = importer.import_transactions(conn, text)
    return templates.TemplateResponse(
        request,
        "import.html",
        {"result": {"kind": "transactions", "imported": imported, "errors": errors}},
    )


@app.post("/import/preview", response_class=HTMLResponse)
async def import_preview(
    request: Request,
    source: str = Form(...),
    paste: str = Form(""),
    file: UploadFile = File(default=None),
):
    text = await _read_text(file, paste)
    if not text.strip():
        return templates.TemplateResponse(
            request, "import.html",
            {"result": None, "error": "No CSV content provided."},
        )

    if source == "generic":
        source_label = "Generic transactions"
        canonical_csv = text
        warnings: list[str] = []
    else:
        conv = converters.CONVERTERS.get(source)
        if not conv:
            return templates.TemplateResponse(
                request, "import.html",
                {"result": None, "error": f"Unknown source format: {source}"},
            )
        source_label = conv["label"]
        canonical_csv, warnings = conv["convert"](text)
    row_count = max(0, len(canonical_csv.strip().splitlines()) - 1)
    if row_count == 0:
        return templates.TemplateResponse(
            request, "import.html",
            {"result": {"kind": "transactions", "imported": 0, "errors": warnings}},
        )

    src_accounts = sorted(converters.extract_accounts(canonical_csv))
    src_symbols = sorted(converters.extract_symbols(canonical_csv))
    with get_conn() as conn:
        existing_accounts = [
            dict(r) for r in conn.execute(
                "SELECT id, name FROM accounts ORDER BY sort_order, id"
            ).fetchall()
        ]
        existing_symbols = {
            r["symbol"] for r in conn.execute("SELECT symbol FROM instruments").fetchall()
        }
    missing_symbols = [s for s in src_symbols if s not in existing_symbols]

    # Pre-select an existing account when its name matches the source name
    # (case-insensitive), so re-importing into pre-existing accounts is one-click.
    existing_by_lower = {a["name"].lower(): a["name"] for a in existing_accounts}
    default_targets = {
        src: existing_by_lower.get(src.lower(), "__new__") for src in src_accounts
    }

    return templates.TemplateResponse(
        request,
        "import_preview.html",
        {
            "source": source,
            "source_label": source_label,
            "canonical_csv": canonical_csv,
            "source_accounts": src_accounts,
            "existing_accounts": existing_accounts,
            "default_targets": default_targets,
            "missing_symbols": missing_symbols,
            "warnings": warnings,
            "row_count": row_count,
        },
    )


def _create_instrument_with_defaults(conn, symbol: str, source_key: str) -> None:
    defaults = converters.CONVERTERS.get(source_key, {}).get("instrument_defaults", {})
    name = prices.fetch_name(symbol) if defaults.get("lookup_name") else None
    max_o = conn.execute(
        "SELECT COALESCE(MAX(sort_order), 0) AS m FROM instruments"
    ).fetchone()["m"]
    conn.execute(
        """INSERT INTO instruments
             (symbol, name, asset_class, horizon, auto_price, sort_order)
           VALUES (?,?,?,?,?,?)""",
        (
            symbol,
            name,
            defaults.get("asset_class", "other"),
            defaults.get("horizon", "long"),
            defaults.get("auto_price", 0),
            max_o + 1,
        ),
    )


@app.post("/import/execute", response_class=HTMLResponse)
async def import_execute(request: Request):
    form = await request.form()
    source = (form.get("source") or "").strip()
    canonical_csv = form.get("canonical_csv") or ""
    src_keys = form.getlist("src_keys")
    src_targets = form.getlist("src_targets")
    new_account_names = form.getlist("new_account_names")
    new_account_custodians = form.getlist("new_account_custodians")
    new_account_tax_treatments = form.getlist("new_account_tax_treatments")

    valid_tax_treatments = {"taxable", "tax_deferred", "tax_free"}
    mapping: dict[str, str] = {}
    new_account_details: dict[str, dict[str, str | None]] = {}
    import_errors: list[str] = []

    for idx, (src, target) in enumerate(zip(src_keys, src_targets)):
        target = (target or "").strip()
        if target == "__new__":
            name = (
                new_account_names[idx].strip()
                if idx < len(new_account_names) and new_account_names[idx]
                else src.strip()
            )
            custodian = (
                new_account_custodians[idx].strip()
                if idx < len(new_account_custodians) and new_account_custodians[idx]
                else ""
            )
            tax_treatment = (
                new_account_tax_treatments[idx].strip()
                if idx < len(new_account_tax_treatments) and new_account_tax_treatments[idx]
                else "taxable"
            )
            if not name:
                import_errors.append(f"New account name is required for source account '{src}'.")
                continue
            if tax_treatment not in valid_tax_treatments:
                import_errors.append(
                    f"Invalid tax treatment '{tax_treatment}' for new account '{name}'."
                )
                continue
            mapping[src] = name
            new_account_details[name] = {
                "custodian": custodian or None,
                "tax_treatment": tax_treatment,
            }
        elif target:
            mapping[src] = target

    if import_errors:
        return templates.TemplateResponse(
            request,
            "import.html",
            {
                "result": {
                    "kind": "transactions",
                    "imported": 0,
                    "errors": import_errors,
                },
            },
        )

    mapped_csv = converters.apply_account_mapping(canonical_csv, mapping)

    created_accounts: list[str] = []
    created_instruments: list[str] = []
    with get_conn() as conn:
        existing_accts = {
            r["name"] for r in conn.execute("SELECT name FROM accounts").fetchall()
        }
        account_names_lower = {name.lower() for name in existing_accts}
        duplicate_new_names = [
            name for name in new_account_details
            if name.lower() in account_names_lower
        ]
        if duplicate_new_names:
            return templates.TemplateResponse(
                request,
                "import.html",
                {
                    "result": {
                        "kind": "transactions",
                        "imported": 0,
                        "errors": [
                            f"New account name conflicts with an existing account: {name}"
                            for name in duplicate_new_names
                        ],
                    },
                },
            )
        for target in sorted(set(mapping.values())):
            if target not in existing_accts:
                details = new_account_details.get(
                    target,
                    {"custodian": None, "tax_treatment": "taxable"},
                )
                max_o = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), 0) AS m FROM accounts"
                ).fetchone()["m"]
                conn.execute(
                    """INSERT INTO accounts
                         (name, custodian, tax_treatment, sort_order)
                       VALUES (?,?,?,?)""",
                    (
                        target,
                        details["custodian"],
                        details["tax_treatment"],
                        max_o + 1,
                    ),
                )
                created_accounts.append(target)
                existing_accts.add(target)

        existing_syms = {
            r["symbol"] for r in conn.execute("SELECT symbol FROM instruments").fetchall()
        }
        symbols_in_csv = converters.extract_symbols(mapped_csv)
        for sym in sorted(symbols_in_csv - existing_syms):
            _create_instrument_with_defaults(conn, sym, source)
            created_instruments.append(sym)

        imported, errors = importer.import_transactions(conn, mapped_csv)

    return templates.TemplateResponse(
        request,
        "import.html",
        {
            "result": {
                "kind": "transactions",
                "imported": imported,
                "errors": errors,
                "created_accounts": created_accounts,
                "created_instruments": created_instruments,
            },
        },
    )
