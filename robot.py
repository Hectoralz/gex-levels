#!/usr/bin/env python3
"""
GEX robot: computes today's levels, saves them to history, downloads 5-minute index
bars and measures how price reacted at each level (vs random control levels).

Writes:
  data/history.json   every snapshot ever computed
  data/bars_NQ.json   5m RTH bars of NDX (cached, grows over time)
  data/bars_ES.json   5m RTH bars of SPX
  site/index.html     the page
"""
import json
import math
import os
import sys
from datetime import datetime, timedelta, time
from html import escape

import gex_levels as g

ET = g.ET
DATA = "data"
SITE = "site"

# name, CBOE ticker, TradingView index, Yahoo symbol
TICKERS = [
    ("NQ", "_NDX", "NASDAQ:NDX", "^NDX"),
    ("ES", "_SPX", "SP:SPX", "^GSPC"),
]

KEYS = ["GF", "CW", "PW", "P1", "P2", "P3", "S1", "S2", "S3", "BC", "BP", "CWW", "PWW", "GF0", "CW0", "PW0"]
GROUPS = [
    ("Gamma Flip", ["GF"]),
    ("Call Wall", ["CW"]),
    ("Put Wall", ["PW"]),
    ("Primarios Γ", ["P1", "P2", "P3"]),
    ("Secundarios λ", ["S1", "S2", "S3"]),
    ("0DTE", ["GF0", "CW0", "PW0"]),
    ("Semanales", ["CWW", "PWW"]),
    ("Backstops", ["BC", "BP"]),
]

TOUCH = 0.0005    # price within 0.05% of the level = touch
HOLD = 0.0015     # moved 0.15% away from the level (approach side) = held / bounced
BREAK = 0.0010    # 5m close 0.10% beyond the level = broken
WINDOW = 12       # bars after the touch to measure (12 x 5m = 60 min)
CONTROL = 0.003   # control levels = real level +/- 0.30%


# ── storage ─────────────────────────────────────────────
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))


def parse_levels(s):
    out = {}
    for part in s.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


# ── step 1: snapshot ────────────────────────────────────
def snapshot(hist, now):
    cards = {}
    for name, tk, _, _ in TICKERS:
        try:
            s, info = g.compute(tk)
            hist.append({
                "ts": now.strftime("%Y-%m-%dT%H:%M"),
                "sym": name,
                "spot": round(g.SPOT.get(tk, 0.0), 2),
                "src": g.SOURCE.get(tk, "?"),
                "levels": parse_levels(s),
            })
            cards[name] = (s, info, None)
        except Exception as e:
            print(f"{name}: {e}", file=sys.stderr)
            cards[name] = (None, None, str(e))
    return cards


# ── step 2: bars ────────────────────────────────────────
def update_bars(name, ysym):
    path = os.path.join(DATA, f"bars_{name}.json")
    bars = load(path, {})
    err = None
    try:
        import yfinance as yf
        df = yf.Ticker(ysym).history(period="60d", interval="5m")
        added = 0
        for ts, row in df.iterrows():
            t = ts.tz_convert(ET) if ts.tzinfo else ts.tz_localize("UTC").tz_convert(ET)
            if not (time(9, 30) <= t.time() < time(16, 0)):
                continue
            o, h, l, c = (float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"]))
            if any(math.isnan(x) for x in (o, h, l, c)):
                continue
            bars.setdefault(t.strftime("%Y-%m-%d"), {})[t.strftime("%H%M")] = [
                round(o, 2), round(h, 2), round(l, 2), round(c, 2)]
            added += 1
        if added == 0:
            err = "Yahoo no devolvió barras"
    except Exception as e:
        err = str(e)
        print(f"bars {name}: {e}", file=sys.stderr)
    save(path, bars)
    return bars, err


def day_bars(bars, d):
    day = bars.get(d, {})
    return [day[k] for k in sorted(day)]


# ── step 3: stats ───────────────────────────────────────
def snapshot_for_day(hist, sym, d):
    """Latest snapshot taken before 9:30 ET on day d (and at most 4 days old)."""
    open_ts = f"{d}T09:30"
    oldest = (datetime.strptime(d, "%Y-%m-%d") - timedelta(days=4)).strftime("%Y-%m-%dT00:00")
    best = None
    for h in hist:
        if h["sym"] == sym and oldest <= h["ts"] < open_ts:
            if best is None or h["ts"] > best["ts"]:
                best = h
    return best


def test_level(bs, L):
    """Returns (touched, held, bounce_pct, broke)."""
    tol = L * TOUCH
    for i, (o, h, l, c) in enumerate(bs):
        if l <= L + tol and h >= L - tol:
            ref = bs[i - 1][3] if i > 0 else o
            side = 1 if ref >= L else -1          # 1 = came from above (support test)
            broke = (c < L * (1 - BREAK)) if side == 1 else (c > L * (1 + BREAK))
            best = 0.0
            if not broke:
                for o2, h2, l2, c2 in bs[i + 1:i + 1 + WINDOW]:
                    best = max(best, (h2 - L) if side == 1 else (L - l2))
                    if (side == 1 and c2 < L * (1 - BREAK)) or (side == -1 and c2 > L * (1 + BREAK)):
                        broke = True
                        break
            pct = best / L * 100
            return True, pct >= HOLD * 100, pct, broke
    return False, False, 0.0, False


def new_acc():
    return {"n": 0, "touch": 0, "held": 0, "broke": 0, "bounce": 0.0, "pts": 0.0}


def add(acc, L, res):
    touched, held, pct, broke = res
    acc["n"] += 1
    if touched:
        acc["touch"] += 1
        acc["held"] += int(held)
        acc["broke"] += int(broke)
        acc["bounce"] += pct
        acc["pts"] += pct / 100 * L


def compute_stats(hist, bars, sym, today, now):
    days = sorted(d for d in bars if d < today or (d == today and now.time() >= time(16, 5)))
    rows = {gname: new_acc() for gname, _ in GROUPS}
    allg, ctrl = new_acc(), new_acc()
    used = []
    for d in days:
        bs = day_bars(bars, d)
        if len(bs) < 30:
            continue
        snap = snapshot_for_day(hist, sym, d)
        if not snap:
            continue
        used.append((d, snap))
        lv = snap["levels"]
        real = [v for k, v in lv.items() if k in KEYS]
        for gname, keys in GROUPS:
            for k in keys:
                if k in lv:
                    res = test_level(bs, lv[k])
                    add(rows[gname], lv[k], res)
                    add(allg, lv[k], res)
        for v in set(real):
            for c in (v * (1 + CONTROL), v * (1 - CONTROL)):
                if all(abs(c / r - 1) > 0.001 for r in real):
                    add(ctrl, c, test_level(bs, c))
    return rows, allg, ctrl, used


# ── step 4: page ────────────────────────────────────────
CSS = """
:root{--bg:#f4f5f7;--card:#fff;--tx:#111;--mu:#666;--ln:#e3e5e8;--ac:#2962FF;--up:#0a8f5a;--dn:#c62828}
@media (prefers-color-scheme:dark){:root{--bg:#111;--card:#1c1c1e;--tx:#eee;--mu:#9a9a9f;--ln:#2c2c2e;--up:#3ecf8e;--dn:#ff6b6b}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--tx);font-family:-apple-system,system-ui,sans-serif;max-width:900px;margin:auto}
h1{font-size:22px;margin:4px 0}h2{margin:0 0 8px;font-size:18px}h3{margin:14px 0 6px;font-size:15px}
.mu{color:var(--mu);font-size:13px}.card{background:var(--card);border-radius:14px;padding:16px;margin-top:14px}
pre{white-space:pre-wrap;word-break:break-all;font-size:13px;margin:0 0 12px}
button{width:100%;padding:14px;border:0;border-radius:10px;background:var(--ac);color:#fff;font-size:16px;font-weight:600}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}
th,td{padding:7px 6px;border-bottom:1px solid var(--ln);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--mu);font-weight:600}
.hl td{font-weight:700}.up{color:var(--up)}.dn{color:var(--dn)}
.big{font-size:15px;margin:6px 0 2px}
"""


def pct(a, b):
    return f"{a / b * 100:.0f}%" if b else "–"


def stats_table(rows, allg, ctrl):
    def tr(name, a, cls=""):
        t = a["touch"]
        return (f'<tr class="{cls}"><td>{escape(name)}</td><td>{a["n"]}</td><td>{pct(t, a["n"])}</td>'
                f'<td>{pct(a["held"], t)}</td><td>{pct(a["broke"], t)}</td>'
                f'<td>{(a["bounce"] / t if t else 0):.2f}%</td><td>{(a["pts"] / t if t else 0):.1f}</td></tr>')
    body = "".join(tr(n, rows[n]) for n, _ in GROUPS)
    body += tr("Todos los niveles GEX", allg, "hl") + tr("Control (niveles al azar)", ctrl, "hl")
    return ('<div class="tw"><table><thead><tr><th>Nivel</th><th>Días</th><th>Tocado</th><th>Rebotó</th>'
            '<th>Rompió</th><th>Rebote prom.</th><th>Pts prom.</th></tr></thead><tbody>'
            + body + "</tbody></table></div>")


def verdict(allg, ctrl, ndays):
    if ndays < 10:
        return f'<p class="big">Juntando datos: {ndays} de 10 días mínimos. Todavía no saques conclusiones.</p>'
    if allg["touch"] < 20 or ctrl["touch"] < 20:
        return '<p class="big">Todavía hay pocos toques para comparar.</p>'
    a = allg["held"] / allg["touch"] * 100
    c = ctrl["held"] / ctrl["touch"] * 100
    diff = a - c
    if diff >= 8:
        return f'<p class="big up">Los niveles GEX rebotan {diff:.0f} puntos % más que niveles al azar ({a:.0f}% vs {c:.0f}%).</p>'
    if diff <= -8:
        return f'<p class="big dn">Los niveles GEX rebotan menos que niveles al azar ({a:.0f}% vs {c:.0f}%).</p>'
    return f'<p class="big">Sin diferencia clara contra niveles al azar ({a:.0f}% vs {c:.0f}%).</p>'


def history_table(used):
    cols = ["GF", "CW", "PW", "GF0", "CW0", "PW0"]
    rows = []
    for d, snap in sorted(used, reverse=True)[:14]:
        lv = snap["levels"]
        cells = "".join(f"<td>{lv[c]:,.2f}</td>" if c in lv else "<td>–</td>" for c in cols)
        rows.append(f"<tr><td>{d}</td>{cells}</tr>")
    if not rows:
        return '<p class="mu">Aún no hay días completos con niveles guardados.</p>'
    head = "".join(f"<th>{c}</th>" for c in ["Fecha", "Gamma Flip", "Call Wall", "Put Wall", "GF 0DTE", "CW 0DTE", "PW 0DTE"])
    return f'<div class="tw"><table><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def build_page(cards, sections, now, nsnap):
    parts = [f"<h1>GEX Levels</h1><div class='mu'>Actualizado: {now:%Y-%m-%d %H:%M} ET · {nsnap} registros guardados</div>"]
    for name, _, ind, _ in TICKERS:
        s, info, err = cards.get(name, (None, None, "sin datos"))
        if s:
            body = (f'<pre id="{name}">{escape(s)}</pre><button onclick="cp(\'{name}\',this)">Copiar</button>'
                    f'<div class="mu" style="margin-top:8px">{escape(info)} · Índice en el indicador: {ind}</div>')
        else:
            body = f'<div class="mu">Error: {escape(err or "")}</div>'
        parts.append(f'<div class="card"><h2>{name}</h2>{body}</div>')
    for name, (rows, allg, ctrl, used, berr) in sections.items():
        note = f'<p class="mu">Precios: {escape(berr)}</p>' if berr else ""
        parts.append(
            f'<div class="card"><h2>Estadísticas {name}</h2>{verdict(allg, ctrl, len(used))}{note}'
            f'{stats_table(rows, allg, ctrl)}<h3>Últimos 14 días (precios del índice)</h3>{history_table(used)}</div>')
    parts.append(
        '<div class="card mu"><b>Cómo se mide.</b> Cada día se usan los niveles calculados antes de la apertura. '
        'Tocado: el precio llegó a menos de 0.05% del nivel (sesión 9:30–16:00 ET). '
        'Rebotó: después del primer toque se alejó al menos 0.15% del nivel hacia el lado de donde venía, en los siguientes 60 min. '
        'Rompió: una vela de 5 min cerró 0.10% del otro lado. '
        'Control: los mismos niveles movidos ±0.30%, para comparar contra niveles al azar. '
        'Si los niveles GEX no rebotan más que el control, no te están dando ventaja.</div>')
    html = ("<!doctype html><html lang='es'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'><title>GEX Levels</title>"
            f"<style>{CSS}</style></head><body>{''.join(parts)}"
            "<script>function cp(id,b){navigator.clipboard.writeText(document.getElementById(id).textContent)"
            ".then(function(){b.textContent='Copiado ✓';setTimeout(function(){b.textContent='Copiar'},1500)})}</script>"
            "</body></html>")
    os.makedirs(SITE, exist_ok=True)
    with open(os.path.join(SITE, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


def main():
    now = datetime.now(ET)
    today = now.strftime("%Y-%m-%d")
    hpath = os.path.join(DATA, "history.json")
    hist = load(hpath, [])
    cards = snapshot(hist, now)
    save(hpath, hist)

    sections = {}
    for name, _, _, ysym in TICKERS:
        bars, berr = update_bars(name, ysym)
        rows, allg, ctrl, used = compute_stats(hist, bars, name, today, now)
        sections[name] = (rows, allg, ctrl, used, berr)

    build_page(cards, sections, now, len(hist))
    print(f"OK: {len(hist)} snapshots", file=sys.stderr)


if __name__ == "__main__":
    main()
