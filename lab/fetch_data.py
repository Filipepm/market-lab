"""Nightly market data feed for the Research Lab (public data only, no keys).

Writes:
  data/prices/<SYMBOL>.csv          full daily history (Date,Open,High,Low,Close — split/dividend adjusted)
  data/options/<YYYY-MM-DD>/<SYM>.csv   one snapshot of real option quotes (bid/ask/IV/volume/OI),
                                        taken between 3:00 and 4:00 PM New York time on trading days
  data/status.json                  last update time, symbols, any failures

EXTRA_SYMBOLS (foreign markets, currencies, commodities, more bonds, stock styles, crypto) refresh once
per New York day. Unfinished trading days are never saved: a stock/ETF/index row for today is dropped
until 4:30 PM New York, and a crypto row until its UTC day is over.

Run by .github/workflows/data.yml. Safe to re-run: prices are re-downloaded in full, option
snapshots are written once per day.
"""
import datetime as dt
import json
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
PRICES = ROOT / "data" / "prices"
OPTIONS = ROOT / "data" / "options"
NY = ZoneInfo("America/New_York")

SYMBOLS = [
    # US equity indexes
    "SPY", "QQQ", "IWM", "DIA", "MDY", "VTI", "RSP",
    # international
    "EFA", "EEM",
    # bonds, cash-like, credit
    "TLT", "IEF", "SHY", "LQD", "HYG",
    # real assets / currency
    "GLD", "SLV", "USO", "UUP", "VNQ",
    # sectors
    "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "SMH",
    # leveraged (for strategies that hold them)
    "SSO", "UPRO", "QLD", "TQQQ",
    # indexes and rates (long history)
    "^GSPC", "^VIX", "^VIX3M", "^IRX", "^TNX",
]
# All US-listed ETFs: same closing time as SPY, dividends included, tradable. Added 2026-12-16.
EXTRA_SYMBOLS = [
    # single-country and regional stock markets
    "EWJ", "EWG", "EWU", "EWQ", "EWI", "EWP", "EWL", "EWN", "EWD", "EWC", "EWA", "EWH", "EWS",
    "EWW", "EWZ", "EWY", "EWT", "EZA", "FXI", "INDA", "TUR", "EZU", "VGK",
    # currencies against the dollar
    "FXE", "FXY", "FXB", "FXA", "FXC", "FXF",
    # commodities
    "DBC", "DBA", "DBB", "UNG", "PPLT", "PALL", "CPER",
    # more bonds
    "AGG", "TIP", "MBB", "EMB", "BWX", "SHV",
    # US stock styles
    "IWD", "IWF", "MTUM", "USMV", "QUAL",
    # crypto: trades 7 days a week and its day ends at midnight UTC, AFTER the US stock close
    "BTC-USD", "ETH-USD",
]
OPTION_SYMBOLS = ["SPY", "QQQ", "IWM", "AAPL", "NVDA", "TSLA"]
MAX_EXPIRY_DAYS = 60
STRIKE_BAND = 0.20   # keep strikes within ±20% of the stock price


def fname(sym):
    return sym.replace("^", "_")


def drop_unfinished(df, sym, now):
    """Remove the row of a trading day that has not finished yet (it would be a mid-day price)."""
    if sym.endswith("-USD"):
        return df[df.index < pd.Timestamp(now.astimezone(dt.timezone.utc).date())]
    if (now.hour, now.minute) < (16, 30):
        return df[df.index < pd.Timestamp(now.date())]
    return df


def fetch_prices(symbols, status, now):
    PRICES.mkdir(parents=True, exist_ok=True)
    for sym in symbols:
        path = PRICES / f"{fname(sym)}.csv"
        for attempt in range(3):
            try:
                df = yf.download(sym, period="max", auto_adjust=True, progress=False,
                                 threads=False, multi_level_index=False)
                if df is None or df.empty:
                    raise ValueError("empty")
                df = df[["Open", "High", "Low", "Close"]].dropna(how="all")
                df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
                df.index.name = "Date"
                df = drop_unfinished(df, sym, now)
                if df.empty:
                    raise ValueError("empty")
                if path.exists():
                    old = sum(1 for _ in path.open()) - 1
                    if len(df) < 0.95 * old:
                        raise ValueError(f"only {len(df)} rows, had {old}; old file kept")
                df.round(6).to_csv(path)
                status["prices"][sym] = str(df.index[-1].date())
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    status["failures"].append(f"{sym}: {e}")
                time.sleep(3)


def snapshot_options(status, now):
    day_dir = OPTIONS / now.date().isoformat()
    if day_dir.exists():
        status["options"] = "already taken today"
        return
    if now.weekday() >= 5 or not (15 <= now.hour < 16):
        status["options"] = f"skipped (NY time {now:%H:%M}, snapshot window is 15:00-16:00 on weekdays)"
        return
    day_dir.mkdir(parents=True, exist_ok=True)
    taken = []
    for sym in OPTION_SYMBOLS:
        try:
            tk = yf.Ticker(sym)
            spot = float(tk.fast_info["last_price"])
            rows = []
            for exp in tk.options:
                dte = (dt.date.fromisoformat(exp) - now.date()).days
                if dte < 0 or dte > MAX_EXPIRY_DAYS:
                    continue
                ch = tk.option_chain(exp)
                for kind, frame in (("call", ch.calls), ("put", ch.puts)):
                    f = frame[(frame.strike >= spot * (1 - STRIKE_BAND)) & (frame.strike <= spot * (1 + STRIKE_BAND))]
                    f = f.assign(type=kind, expiry=exp, dte=dte, spot=spot)
                    rows.append(f[["type", "expiry", "dte", "strike", "bid", "ask", "lastPrice",
                                   "impliedVolatility", "volume", "openInterest", "spot"]])
            if rows:
                out = pd.concat(rows)
                out.insert(0, "taken_at", now.isoformat(timespec="minutes"))
                out.to_csv(day_dir / f"{sym}.csv", index=False)
                taken.append(sym)
        except Exception as e:  # noqa: BLE001
            status["failures"].append(f"options {sym}: {e}")
    status["options"] = f"snapshot of {', '.join(taken)}" if taken else "snapshot failed"


def main():
    now = dt.datetime.now(NY)
    status = {"updated_at": now.isoformat(timespec="minutes"), "prices": {}, "options": "", "failures": []}
    status_file = ROOT / "data" / "status.json"
    try:
        before = json.loads(status_file.read_text())
    except (OSError, ValueError):
        before = {}
    fetch_prices(SYMBOLS, status, now)
    # options first: the extra symbols take a few minutes and must not push us past the window
    snapshot_options(status, now)
    today = now.date().isoformat()
    status["extras_date"] = before.get("extras_date", "")
    if status["extras_date"] == today:
        done = before.get("prices", {})
        status["prices"].update({s: done[s] for s in EXTRA_SYMBOLS if s in done})
    else:
        fetch_prices(EXTRA_SYMBOLS, status, now)
        if any(s in status["prices"] for s in EXTRA_SYMBOLS):
            status["extras_date"] = today
    (ROOT / "data").mkdir(exist_ok=True)
    status_file.write_text(json.dumps(status, indent=2))
    print(json.dumps(status, indent=2))


if __name__ == "__main__":
    main()
