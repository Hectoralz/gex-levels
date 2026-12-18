#!/usr/bin/env python3
"""
GEX levels from CBOE delayed options data -> paste string for the TradingView indicator.

Usage:
  python gex_levels.py --ticker _NDX --futures 21580      (NQ levels)
  python gex_levels.py --ticker _SPX --futures 6120       (ES levels)

--futures = current NQ/ES price. Levels are converted from the index to the future
with the ratio futures / index. Without --futures, index levels are printed.
"""
import argparse
import json
import math
import os
import re
import sys
import urllib.request
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
URL = "https://cdn.cboe.com/api/global/delayed_quotes/options/{}.json"
SYM = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.cboe.com/",
    "Origin": "https://www.cboe.com",
}


def fetch_cboe(ticker):
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(URL.format(ticker), headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)["data"]
        except Exception as e:
            last = e
            import time as _t
            _t.sleep(3 * (attempt + 1))
    raise last


def fetch_yahoo(ticker, max_days=45):
    """Fallback: Yahoo Finance via yfinance, returned in the same shape as CBOE data."""
    import yfinance as yf
    t = yf.Ticker("^" + ticker.lstrip("_"))
    spot = float(t.fast_info["last_price"])
    today = datetime.now(ET).date()
    options = []
    for e in t.options:
        if (datetime.strptime(e, "%Y-%m-%d").date() - today).days > max_days:
            continue
        ch = t.option_chain(e)
        for df in (ch.calls, ch.puts):
            for _, row in df.iterrows():
                oi = row.get("openInterest")
                iv = row.get("impliedVolatility")
                options.append({
                    "option": str(row["contractSymbol"]),
                    "open_interest": 0 if oi != oi or oi is None else float(oi),
                    "iv": 0 if iv != iv or iv is None else float(iv),
                })
    if not options:
        raise RuntimeError("Yahoo returned no options")
    return {"current_price": spot, "options": options}


SOURCE = {}
SPOT = {}


def fetch(ticker):
    try:
        data = fetch_cboe(ticker)
        SOURCE[ticker] = "CBOE"
        return data
    except Exception as e:
        print(f"CBOE failed for {ticker}: {e} -> trying Yahoo", file=sys.stderr)
    data = fetch_yahoo(ticker)
    SOURCE[ticker] = "Yahoo"
    return data


def parse(data, now, max_days, spot, strike_range):
    opts = []
    for o in data.get("options", []):
        m = SYM.match(o.get("option", ""))
        if not m:
            continue
        exp = datetime.strptime(m.group(2), "%y%m%d").date()
        exp_dt = datetime.combine(exp, time(16, 0), tzinfo=ET)
        if exp_dt <= now or (exp - now.date()).days > max_days:
            continue
        k = int(m.group(4)) / 1000.0
        if abs(k / spot - 1) > strike_range:
            continue
        oi = float(o.get("open_interest") or 0)
        iv = float(o.get("iv") or 0)
        if iv > 3:
            iv /= 100.0
        if oi <= 0 or iv <= 0:
            continue
        t = max((exp_dt - now).total_seconds(), 3600) / (365.0 * 86400)
        opts.append((k, m.group(3) == "C", oi, iv, t, exp))
    return opts


def gamma(s, k, iv, t, r):
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * iv * iv) * t) / st
    return math.exp(-0.5 * d1 * d1) / (s * st * math.sqrt(2 * math.pi))


def gex_total(s, opts, r):
    return sum((1 if c else -1) * gamma(s, k, iv, t, r) * oi * 100 * s * s * 0.01
               for k, c, oi, iv, t, _ in opts)


def strike_gex(s, opts, r):
    calls, puts = {}, {}
    for k, c, oi, iv, t, _ in opts:
        g = gamma(s, k, iv, t, r) * oi * 100 * s * s * 0.01
        if c:
            calls[k] = calls.get(k, 0.0) + g
        else:
            puts[k] = puts.get(k, 0.0) - g
    return calls, puts


def gamma_flip(s, opts, r, span=0.06, steps=120):
    grid = [s * (1 - span + 2 * span * i / steps) for i in range(steps + 1)]
    vals = [gex_total(x, opts, r) for x in grid]
    best = None
    for i in range(steps):
        a, b = vals[i], vals[i + 1]
        if a == 0 or a * b < 0:
            x = grid[i] if a == 0 else grid[i] + (grid[i + 1] - grid[i]) * a / (a - b)
            if best is None or abs(x - s) < abs(best - s):
                best = x
    return best


def levels(s, opts, r):
    calls, puts = strike_gex(s, opts, r)
    if not calls or not puts:
        return None
    above = ({k: v for k, v in calls.items() if s <= k <= s * 1.05}
             or {k: v for k, v in calls.items() if k >= s} or calls)
    below = ({k: v for k, v in puts.items() if s * 0.95 <= k <= s}
             or {k: v for k, v in puts.items() if k <= s} or puts)
    cw = max(above, key=above.get)
    pw = min(below, key=below.get)
    net = {k: calls.get(k, 0.0) + puts.get(k, 0.0) for k in set(calls) | set(puts)
           if abs(k / s - 1) <= 0.05}
    ranked = [k for k in sorted(net, key=lambda k: abs(net[k]), reverse=True) if k not in (cw, pw)]
    up = {k: v for k, v in calls.items() if cw < k <= cw * 1.03}
    dn = {k: v for k, v in puts.items() if pw * 0.97 <= k < pw}
    bc = max(up, key=up.get) if up else None
    bp = min(dn, key=dn.get) if dn else None
    return {"GF": gamma_flip(s, opts, r), "CW": cw, "PW": pw, "BC": bc, "BP": bp, "ranked": ranked}


def compute(ticker, futures=None, days=45, rate=0.04, strike_range=0.10):
    data = fetch(ticker)
    spot = float(data.get("current_price") or data.get("close"))
    SPOT[ticker] = spot
    now = datetime.now(ET)
    opts = parse(data, now, days, spot, strike_range)
    if not opts:
        raise RuntimeError(f"No options found for {ticker}")

    ratio = futures / spot if futures else 1.0

    def px(x):
        return round(x * ratio * 4) / 4

    out = []
    main_lv = levels(spot, opts, rate)
    if main_lv:
        if main_lv["GF"] is not None:
            out.append(f"GF={px(main_lv['GF'])}")
        out.append(f"CW={px(main_lv['CW'])}")
        out.append(f"PW={px(main_lv['PW'])}")
        for i, k in enumerate(main_lv["ranked"][:3], 1):
            out.append(f"P{i}={px(k)}")
        for i, k in enumerate(main_lv["ranked"][3:6], 1):
            out.append(f"S{i}={px(k)}")
        if main_lv["BC"] is not None:
            out.append(f"BC={px(main_lv['BC'])}")
        if main_lv["BP"] is not None:
            out.append(f"BP={px(main_lv['BP'])}")

    # Weekly walls: expirations through this Friday (next Friday if this week is done)
    today = now.date()
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    week = [o for o in opts if o[5] <= friday] or [o for o in opts if o[5] <= friday + timedelta(days=7)]
    week_lv = levels(spot, week, rate) if week else None
    if week_lv:
        out.append(f"CWW={px(week_lv['CW'])}")
        out.append(f"PWW={px(week_lv['PW'])}")

    near = min(o[5] for o in opts)
    zero = [o for o in opts if o[5] == near]
    zero_lv = levels(spot, zero, rate)
    if zero_lv:
        if zero_lv["GF"] is not None:
            out.append(f"GF0={px(zero_lv['GF'])}")
        out.append(f"CW0={px(zero_lv['CW'])}")
        out.append(f"PW0={px(zero_lv['PW'])}")

    info = f"{ticker} spot {spot:.2f} | nearest expiry {near} | {len(opts)} options | source {SOURCE.get(ticker, '?')}"
    return ";".join(out), info


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GEX Levels</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--tx:#111;--mu:#666;--ac:#2962FF}
@media (prefers-color-scheme:dark){:root{--bg:#111;--card:#1c1c1e;--tx:#eee;--mu:#999}}
body{margin:0;padding:20px;background:var(--bg);color:var(--tx);font-family:-apple-system,system-ui,sans-serif}
h1{font-size:22px;margin:0 0 4px}.mu{color:var(--mu);font-size:13px}
.card{background:var(--card);border-radius:14px;padding:16px;margin-top:16px}
h2{margin:0 0 8px;font-size:18px}
pre{white-space:pre-wrap;word-break:break-all;font-size:13px;margin:0 0 12px}
button{width:100%;padding:14px;border:0;border-radius:10px;background:var(--ac);color:#fff;font-size:16px;font-weight:600}
</style></head><body>
<h1>GEX Levels</h1><div class="mu">Updated: __TIME__ ET</div>
__CARDS__
<script>
function cp(id,b){navigator.clipboard.writeText(document.getElementById(id).textContent).then(function(){b.textContent="Copied ✓";setTimeout(function(){b.textContent="Copy"},1500)})}
</script></body></html>
"""


def build_page(path):
    cards = []
    for name, ticker, sym in (("NQ", "_NDX", "NASDAQ:NDX"), ("ES", "_SPX", "SP:SPX")):
        try:
            levels_str, info = compute(ticker)
            body = (f'<pre id="{name}">{levels_str}</pre>'
                    f'<button onclick="cp(\'{name}\',this)">Copy</button>'
                    f'<div class="mu" style="margin-top:8px">{info} · Indicator index: {sym}</div>')
        except Exception as e:
            body = f'<div class="mu">Error: {e}</div>'
        cards.append(f'<div class="card"><h2>{name}</h2>{body}</div>')
    html = PAGE.replace("__TIME__", datetime.now(ET).strftime("%Y-%m-%d %H:%M")).replace("__CARDS__", "".join(cards))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Wrote {path}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ticker", default="_NDX", help="_NDX for NQ, _SPX for ES")
    p.add_argument("--futures", type=float, help="futures price; omit to get index levels")
    p.add_argument("--days", type=int, default=45, help="max days to expiration")
    p.add_argument("--rate", type=float, default=0.04)
    p.add_argument("--range", type=float, default=0.10, help="strike range around spot (0.10 = 10%%)")
    p.add_argument("--page", help="write an HTML page with NQ and ES levels to this path")
    a = p.parse_args()

    if a.page:
        build_page(a.page)
        return
    levels_str, info = compute(a.ticker, a.futures, a.days, a.rate, a.range)
    print("# " + info, file=sys.stderr)
    print(levels_str)


if __name__ == "__main__":
    main()
