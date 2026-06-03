"""Broker-specific CSV converters.

Each converter exposes `convert(raw_text: str) -> tuple[str, list[str]]` that turns a
broker-native CSV into our canonical-format CSV plus a list of warnings.
The canonical importer (`app.importer.import_transactions`) then ingests the result.

Adding a new broker = new module under this package + entry in CONVERTERS.
"""
import csv
import io

from . import fidelity, ibkr, robinhood

CONVERTERS: dict[str, dict] = {
    "fidelity": {
        "label": "Fidelity transactions",
        "convert": fidelity.convert,
        "instrument_defaults": {
            # Most Fidelity-imported instruments are 401k funds without public tickers.
            "asset_class": "other",
            "horizon": "long",
            "auto_price": 0,
            "lookup_name": False,
        },
    },
    "ibkr": {
        "label": "Interactive Brokers transactions",
        "convert": ibkr.convert,
        "instrument_defaults": {
            # IBKR symbols are real public tickers.
            "asset_class": "equity",
            "horizon": "long",
            "auto_price": 1,
            "lookup_name": True,
        },
    },
    "robinhood": {
        "label": "Robinhood account history",
        "convert": robinhood.convert,
        "instrument_defaults": {
            # Robinhood symbols are real public tickers.
            "asset_class": "equity",
            "horizon": "long",
            "auto_price": 1,
            "lookup_name": True,
        },
    },
}


def extract_accounts(csv_text: str) -> set[str]:
    reader = _dict_reader(csv_text)
    return {(row.get("account") or "").strip() for row in reader if (row.get("account") or "").strip()}


def extract_symbols(csv_text: str) -> set[str]:
    reader = _dict_reader(csv_text)
    return {(row.get("symbol") or "").strip() for row in reader if (row.get("symbol") or "").strip()}


def apply_account_mapping(csv_text: str, mapping: dict[str, str]) -> str:
    reader = _dict_reader(csv_text)
    fields = reader.fieldnames or []
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    for row in reader:
        src = (row.get("account") or "").strip()
        if src in mapping:
            row["account"] = mapping[src]
        writer.writerow(row)
    return out.getvalue()


def _dict_reader(csv_text: str) -> csv.DictReader:
    try:
        dialect = csv.Sniffer().sniff(csv_text[:4096], delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    return csv.DictReader(io.StringIO(csv_text), dialect=dialect)
