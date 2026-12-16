"""Research Lab - day-trading tests on 1-minute bars (Alpaca free historical data, 2016 to now).

Backtest only: it reads price history and never places, changes or cancels an order, real or paper.
Keys come from the GitHub secrets ALPACA_KEY_ID and ALPACA_SECRET_KEY and are never printed.
Minute prices are NOT saved to the repo (it is public); only each strategy's daily results are.

Writes data/intraday/results.json and data/intraday/daily.csv

Rules, fixed before the first run (all positions closed by the end of the day):
  noise   Zarattini, Aziz & Barbon (2024), Beat the Market. Every half hour from 10:00: long above / short below a
          band = max/min(today's open, yesterday's close) x (1 +/- the average move from the open at that time of
          day over 14 days). Exit a long below max(band, VWAP), mirror for shorts. Size = min(4x, 2% / 14-day vol).
  orb     Zarattini & Aziz (2023). Direction of the first 5-minute candle, enter 9:35 open, stop at the candle's
          other end, target 10x the risk, risk 1% of the account, max 4x.
  lasthr  Gao, Han, Li & Zhou (2018). Sign of the return from yesterday's close to 10:00, held for the last half hour, 1x.
Decisions use finished minutes only and fill at the next minute's open.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent.parent / "data" / "intraday"
NY = ZoneInfo("America/New_York")
SYMBOLS = ["SPY", "QQQ"]
START = "2016-01-01"
PUBLISHED = {"noise": "2024-06-01", "orb": "2023-05-01", "lasthr": "2018-09-01"}
COSTS_BPS = [0.2, 1.0, 2.0]      # per side, as a share of the dollars traded; verdicts use 1.0


# ------------------------------------------------------------------ data
def get(url, params):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={
        "APCA-API-KEY-ID": os.environ.get("ALPACA_KEY_ID", "").strip(),
        "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", "").strip()})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                sys.exit(f"Alpaca refused the keys (error {e.code}). Check that the two GitHub secrets are named "
                         "ALPACA_KEY_ID and ALPACA_SECRET_KEY and hold the Key and the Secret from the PAPER account.")
            if attempt == 5:
                raise
            time.sleep(20 if e.code == 429 else 5)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 5:
                raise
            time.sleep(5)


def sessions(end):
    """{date: (open minute, close minute)} in New York minutes since midnight; knows half days."""
    mins = lambda s: int(s[:2]) * 60 + int(s[3:5])
    return {d["date"]: (mins(d["open"]), mins(d["close"]))
            for d in get("https://paper-api.alpaca.markets/v2/calendar", {"start": START, "end": end})}


def bars(sym, end):
    rows, y0 = [], int(START[:4])
    for y in range(y0, int(end[:4]) + 1):
        p = dict(timeframe="1Min", start=f"{y}-01-01T00:00:00Z", end=min(f"{y + 1}-01-01T00:00:00Z", end + "T00:00:00Z"),
                 feed="sip", adjustment="all", limit=10000)
        if p["start"] >= p["end"]:
            continue
        while True:
            j = get(f"https://data.alpaca.markets/v2/stocks/{sym}/bars", p)
            rows += [(b["t"], b["o"], b["h"], b["l"], b["c"], b["v"]) for b in j.get("bars") or []]
            if not j.get("next_page_token"):
                break
            p["page_token"] = j["next_page_token"]
            time.sleep(0.32)                      # free plan: 200 calls a minute
        print(sym, y, len(rows), "minutes so far", flush=True)
    df = pd.DataFrame(rows, columns=["t", "o", "h", "l", "c", "v"]).drop_duplicates("t", keep="last")
    t = pd.to_datetime(df.pop("t"), utc=True).dt.tz_convert(NY)
    df["date"], df["m"] = t.dt.strftime("%Y-%m-%d"), t.dt.hour * 60 + t.dt.minute
    return df


def to_days(df, cal):
    """One record per session with complete minute arrays (missing minutes = last price, zero volume)."""
    out = []
    for date, g in df.groupby("date", sort=True):
        if date not in cal:
            continue
        a, b = cal[date]
        g = g[(g.m >= a) & (g.m < b)].set_index("m")
        n = b - a
        if len(g) < 0.8 * n or a not in g.index:
            continue
        g = g.reindex(range(a, b))
        real = int(g.c.notna().sum())
        g["c"] = g.c.ffill()
        for k in "ohl":
            g[k] = g[k].fillna(g.c)
        g["v"] = g.v.fillna(0)
        out.append(dict(date=date, n=n, real=real, **{k: g[k].to_numpy(float) for k in "ohlcv"}))
    return out


# ------------------------------------------------------------------ strategies: return (gross return, dollars traded)
def path_pnl(fills, close):
    """fills = [(price, new position as a multiple of the account)], closed at `close`. Share count is fixed at entry."""
    pnl = traded = 0.0
    pos = shares = 0.0
    for price, new in fills + [(close, 0.0)]:
        pnl += shares * price
        if new == pos:
            pnl -= shares * price
            continue
        traded += abs(shares) * price
        shares_new = new / price
        traded += abs(shares_new) * price
        pnl -= shares_new * price
        shares, pos = shares_new, new
    return pnl, traded


def noise(days, i):
    if i < 15:
        return None
    d, prev = days[i], days[i - 1]
    closes = np.array([days[j]["c"][-1] for j in range(i - 15, i)])
    vol = np.std(closes[1:] / closes[:-1] - 1, ddof=1)
    size = min(4.0, 0.02 / vol)
    hi, lo = max(d["o"][0], prev["c"][-1]), min(d["o"][0], prev["c"][-1])
    tp = (d["h"] + d["l"] + d["c"]) / 3
    vwap = np.cumsum(tp * d["v"]) / np.maximum(np.cumsum(d["v"]), 1)
    pos, fills = 0.0, []
    for k in range(30, d["n"], 30):                       # 10:00, 10:30, ... ; minute k-1 is the last finished one
        past = [abs(x["c"][k - 1] / x["o"][0] - 1) for x in days[i - 14:i] if x["n"] >= k]
        if len(past) < 10:
            continue
        s = float(np.mean(past))
        up, dn, p = hi * (1 + s), lo * (1 - s), d["c"][k - 1]
        new = pos
        if pos > 0 and p < max(up, vwap[k - 1]):
            new = 0.0
        elif pos < 0 and p > min(dn, vwap[k - 1]):
            new = 0.0
        if new == 0:
            new = size if p > up and p >= vwap[k - 1] else -size if p < dn and p <= vwap[k - 1] else 0.0
        if new != pos:
            fills.append((d["o"][k], new))
            pos = new
    return path_pnl(fills, d["c"][-1])


def orb(days, i):
    d = days[i]
    o, c = d["o"][0], d["c"][4]
    if c == o:
        return 0.0, 0.0
    side = 1 if c > o else -1
    entry = d["o"][5]
    stop = d["l"][:5].min() if side > 0 else d["h"][:5].max()
    risk = (entry - stop) * side
    if risk <= 0:
        return 0.0, 0.0
    size = min(4.0, 0.01 * entry / risk)
    target, out = entry + side * 10 * risk, d["c"][-1]
    for k in range(5, d["n"]):
        adverse, good = (d["l"][k], d["h"][k]) if side > 0 else (d["h"][k], d["l"][k])
        if (adverse - stop) * side <= 0:                  # stop first if both were touched in one minute
            out = min(stop, d["o"][k]) if side > 0 else max(stop, d["o"][k])
            break
        if (good - target) * side >= 0:
            out = target
            break
    return path_pnl([(entry, side * size)], out)


def lasthr(days, i):
    if i < 1:
        return None
    d = days[i]
    r = d["c"][29] / days[i - 1]["c"][-1] - 1
    return path_pnl([(d["o"][d["n"] - 30], float(np.sign(r)))], d["c"][-1]) if r else (0.0, 0.0)


RULES = {"noise": noise, "orb": orb, "lasthr": lasthr}


# ------------------------------------------------------------------ results
def stats(r):
    r = r.dropna()
    if len(r) < 20:
        return {}
    e = (1 + r).cumprod()
    e0 = np.concatenate([[1.0], e.to_numpy()])
    return dict(days=int(len(r)), cagr=round(float(e.iloc[-1] ** (252 / len(r)) - 1), 4) if e.iloc[-1] > 0 else -1.0,
                sharpe=round(float(r.mean() / r.std() * 252 ** 0.5), 3) if r.std() > 0 else 0.0,
                max_dd=round(float((e0 / np.maximum.accumulate(e0) - 1).min()), 4))


def boot_p(r, n=5000, block=20, seed=7):
    """Chance of an average daily return this high if the true average were zero (block bootstrap)."""
    x, rng = r.dropna().to_numpy(), np.random.default_rng(seed)
    c, hit = x - x.mean(), 0
    for _ in range(n):
        idx = (rng.integers(0, len(c), len(c) // block + 1)[:, None] + np.arange(block)).ravel()[:len(c)] % len(c)
        hit += c[idx].mean() >= x.mean()
    return round((hit + 1) / (n + 1), 5)


def run(all_days):
    daily, res = {}, {}
    for sym, days in all_days.items():
        idx = pd.DatetimeIndex([d["date"] for d in days])
        close = pd.Series([d["c"][-1] for d in days], index=idx)
        hold = close.pct_change()
        daily[f"{sym}_hold"] = hold
        for name, fn in RULES.items():
            out = [fn(days, i) or (np.nan, np.nan) for i in range(len(days))]
            g, t = pd.Series([x[0] for x in out], index=idx), pd.Series([x[1] for x in out], index=idx)
            daily[f"{sym}_{name}_gross"], daily[f"{sym}_{name}_traded"] = g, t
            h = hold.where(g.notna())
            cut = PUBLISHED[name]
            e = {"traded_per_day": round(float(t.mean()), 3), "days_traded": round(float((t > 0).sum() / t.notna().sum()), 3)}
            for bps in COSTS_BPS:
                r = g - t * bps / 1e4
                e[f"cost_{bps}bps"] = dict(full=stats(r), from_2019=stats(r["2019":]), after_publication=stats(r[cut:]),
                                           by_year={str(y): round(float((1 + x.dropna()).prod() - 1), 4) for y, x in r.groupby(r.index.year)})
            r = g - t / 1e4
            e["p_value_1bps"] = boot_p(r)
            e["corr_with_hold"] = round(float(r.corr(h)), 3)
            e["buy_and_hold"] = dict(full=stats(h), from_2019=stats(h["2019":]), after_publication=stats(h[cut:]))
            res[f"{sym}_{name}"] = e
    return pd.DataFrame(daily), res


def main():
    end = dt.datetime.now(NY).date().isoformat()          # up to yesterday's session
    if not os.environ.get("ALPACA_KEY_ID") or not os.environ.get("ALPACA_SECRET_KEY"):
        sys.exit("The GitHub secrets ALPACA_KEY_ID and ALPACA_SECRET_KEY are missing or empty.")
    cal = sessions(end)
    all_days, quality = {}, {}
    for s in SYMBOLS:
        days = to_days(bars(s, end), cal)
        if len(days) < 250:
            sys.exit(f"Only {len(days)} usable days for {s}; nothing saved.")
        all_days[s] = days
        expected = [d for d in cal if d < end]
        quality[s] = dict(days=len(days), expected_days=len(expected), first=days[0]["date"], last=days[-1]["date"],
                          missing_minutes=round(1 - sum(d["real"] for d in days) / sum(d["n"] for d in days), 5))
    daily, res = run(all_days)
    OUT.mkdir(parents=True, exist_ok=True)
    daily.round(8).to_csv(OUT / "daily.csv", index_label="Date")
    (OUT / "results.json").write_text(json.dumps(dict(
        made_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), quality=quality, results=res), indent=1))
    print(json.dumps(quality, indent=1))
    for k, e in res.items():
        print(k, "after 1 bp costs:", e["cost_1.0bps"]["full"], "p", e["p_value_1bps"])


if __name__ == "__main__":
    main()
