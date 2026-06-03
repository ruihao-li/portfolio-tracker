"""Fetch latest close prices and names from yfinance.

Network-bound; called only when the user clicks Refresh or adds an instrument
with a blank name. We deliberately avoid bulk yf.download because it returns
a multi-indexed DataFrame that is fiddlier to handle than per-ticker history(),
and we typically have <20 symbols.
"""
import yfinance as yf


def fetch_prices(symbols: list[str]) -> tuple[dict[str, float], list[str]]:
    """Returns (prices_by_symbol, errors). Symbols with no data are listed in errors."""
    prices: dict[str, float] = {}
    errors: list[str] = []
    for sym in symbols:
        try:
            hist = yf.Ticker(sym).history(period="5d", auto_adjust=False)
            if hist.empty:
                errors.append(f"{sym}: no data returned")
                continue
            prices[sym] = float(hist["Close"].iloc[-1])
        except Exception as e:
            errors.append(f"{sym}: {e}")
    return prices, errors


def fetch_price_history(
    symbols: list[str], start: str, end: str
) -> tuple[dict[str, list[tuple[str, float]]], list[str]]:
    """Fetch daily close series for each symbol over [start, end].

    Returns (history, errors) where history[symbol] is a list of
    (date_iso, close_price) sorted ascending — caller does bisect lookups
    to find the most-recent close on-or-before any target date.
    """
    out: dict[str, list[tuple[str, float]]] = {}
    errors: list[str] = []
    for sym in symbols:
        try:
            hist = yf.Ticker(sym).history(start=start, end=end, auto_adjust=False)
            if hist.empty:
                errors.append(f"{sym}: no data")
                continue
            out[sym] = [
                (idx.date().isoformat(), float(row["Close"]))
                for idx, row in hist.iterrows()
            ]
        except Exception as e:
            errors.append(f"{sym}: {e}")
    return out, errors


def fetch_name(symbol: str) -> str | None:
    """Best-effort name lookup. Returns None on any failure or missing data."""
    try:
        info = yf.Ticker(symbol).info or {}
        return info.get("longName") or info.get("shortName") or None
    except Exception:
        return None
