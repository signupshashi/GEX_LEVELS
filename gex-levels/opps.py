"""Opportunity scanner: scans the watchlist and turns setups into option trades.

Pipeline (each step is a pure function here; server.py supplies the data):
  1. Watchlist: your thinkorswim export (a .csv in this folder).
  2. Liquidity: price >= $10 and enough dollar volume, from daily bars.
  3. Market: SPY trend (calls get priority in an uptrend, puts in a downtrend).
  4. Swing setups on the last completed daily bar: pullback, breakout, oversold / overbought, Bollinger
     reversal, squeeze. Each is backtested on that stock's own ~5 years of daily bars with the same entry,
     stop, target and holding period, so the win rate shown is measured, not guessed.
  5. Day-trade setups come from the dashboard's GEX setups (server.py), with the Edge tracker's record.
  6. Contract: delta ~0.65 (swing, 21-45 days) or ~0.55 (day trade, 0-2 days), liquid only; premium entry
     at the mid; stop and targets re-priced with Black-Scholes at the underlying stop/targets, including decay.
  7. Win probability = the LOWER of (a) the backtest win rate and (b) the market-implied chance (option IV)
     that the stock reaches the target before the stop. A "win" = exit at +0.3R or better (small time-exit
     gains don't count, since the option loses value to time decay).
  8. Rank by expected profit per $1 risked on the option, scaled by how much history backs the number.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402
import evidence as ev  # noqa: E402

import csv
import io
import re
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

WIN_R = 0.3                 # exit at +0.3R or better counts as a win
MIN_PRICE = 10.0
MIN_DOLLAR_VOL = 40e6       # 20-day average dollar volume
YEARS = 5


# ============================================================ watchlist
def parse_watchlist(text: str) -> list[str]:
    """thinkorswim export: a 'Symbol' column (possibly with a title line above it), or one ticker per line."""
    rows = list(csv.reader(io.StringIO(text)))
    col, start = None, 0
    for i, r in enumerate(rows[:10]):
        cells = [c.strip().lower() for c in r]
        if "symbol" in cells:
            col, start = cells.index("symbol"), i + 1
            break
    if col is None:                 # no 'Symbol' header: a plain list (lines, commas, spaces or tabs)
        return parse_symbols(text)
    out, seen = [], set()
    for r in rows[start:]:
        if len(r) <= col:
            continue
        s = r[col].strip().upper().replace(" ", "")
        if not s or s.startswith("/") or not s[0].isalnum() or len(s) > 10:
            continue
        if not all(ch.isalnum() or ch in ".-/" for ch in s):
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


_HEADER_WORDS = {"SYMBOL", "SYMBOLS", "TICKER", "TICKERS", "NAME", "STOCK", "STOCKS", "WATCHLIST"}


def parse_symbols(text: str) -> list[str]:
    """Symbols from anything typed or pasted: commas, spaces, tabs, new lines or semicolons (e.g. a column
    copied from Excel), or a CSV export with a 'Symbol' column."""
    if "\n" in text and "," in text and "symbol" in text.lower():
        rows = parse_watchlist(text)          # a CSV with a header row
        if rows:
            return rows
    out, seen = [], set()
    for tok in re.split(r"[\s,;|]+", text):
        s_ = tok.strip().strip('"').strip("'").upper().lstrip("$")
        if not s_ or s_ in _HEADER_WORDS or s_.startswith("/") or not s_[0].isalnum() or len(s_) > 10:
            continue
        if not all(ch.isalnum() or ch in ".-/" for ch in s_):
            continue
        if s_ not in seen:
            seen.add(s_)
            out.append(s_)
    return out


def symbols_from_file(name: str, data: bytes) -> list[str]:
    """.xlsx (first sheet: the 'Symbol'/'Ticker' column, else the first column with tickers), .csv or .txt."""
    low = (name or "").lower()
    if low.endswith(".xls"):
        raise ValueError("Old .xls files can't be read: in Excel use File > Save As > .xlsx (or .csv) and load that.")
    if low.endswith((".xlsx", ".xlsm")):
        try:
            from openpyxl import load_workbook
        except ImportError as e:
            raise ValueError("Excel support isn't installed yet: close the window and run start.bat once.") from e
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        sheets = [wb.active] + [w for w in wb.worksheets if w is not wb.active]
        try:
            for ws in sheets:                        # the open sheet first, then the others
                syms = _sheet_symbols([[("" if c is None else str(c)).strip() for c in r]
                                       for r in ws.iter_rows(max_row=5000, values_only=True)])
                if syms:
                    return syms
        finally:
            wb.close()
        return []
    text = data.decode("utf-8-sig", errors="replace")
    return parse_symbols(text)


def _sheet_symbols(rows: list[list[str]]) -> list[str]:
    """Tickers from one sheet: the column under a 'Symbol'/'Ticker' header, else the column that looks most
    like tickers (upper-case short words, not names or prices)."""
    col = None
    for i, r in enumerate(rows[:10]):            # a header cell names the column; read below it only
        for j, c in enumerate(r):
            if re.fullmatch(r"(STOCK |TICKER )?(SYMBOL|TICKER)S?", str(c).upper()):
                col = j
                break
        if col is not None:
            rows = rows[i + 1:]
            break
    if col is None:
        width = max((len(r) for r in rows), default=0)
        best = 0
        for pat, flags in ((r"\$?[A-Z][A-Z0-9.\-/]{0,9}", 0), (r"\$?[A-Za-z][A-Za-z0-9.\-/]{0,9}", 0)):
            for j in range(width):
                n = sum(1 for r in rows if j < len(r) and re.fullmatch(pat, str(r[j] or ""), flags))
                if n > best:
                    best, col = n, j
            if best:
                break
        if col is None:
            return []
    return parse_symbols("\n".join(r[col] for r in rows if col < len(r)))


def find_watchlist(folder: Path, configured: str | None = None):
    """(path, symbols): config 'watchlist_file', else the newest *.csv here with 'watch' in its name,
    else watchlist.csv. None if there is none."""
    cands = []
    if configured:
        p = Path(configured)
        if not p.is_absolute():
            p = folder / p
        cands = [p]
    else:
        cands = sorted([p for p in folder.glob("*.csv") if "watch" in p.name.lower()],
                       key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        try:
            syms = parse_watchlist(p.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            continue
        if syms:
            return p, syms
    return None, []


# ============================================================ indicators (numpy, oldest first)
def sma(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) >= n:
        c = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (c[n:] - c[:-n]) / n
    return out


def ema(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    a = 2.0 / (n + 1)
    out[n - 1] = x[:n].mean()            # seeded with the SMA, like thinkorswim
    for i in range(n, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def wilder(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    out[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def rsi(close, n):
    c = np.asarray(close, float)
    d = np.diff(c, prepend=np.nan)
    up, dn = np.where(d > 0, d, 0.0), np.where(d < 0, -d, 0.0)
    up[0] = dn[0] = 0.0
    au, ad = wilder(up[1:], n), wilder(dn[1:], n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = au / ad
        r = 100 - 100 / (1 + rs)
    r = np.where(ad == 0, np.where(au > 0, 100.0, 50.0), r)
    return np.concatenate([[np.nan], r])


def atr(high, low, close, n=14):
    h, lo, c = (np.asarray(v, float) for v in (high, low, close))
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum.reduce([h - lo, np.abs(h - pc), np.abs(lo - pc)])
    return wilder(tr, n)


def rolling_std(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = x[i - n + 1:i + 1].std()          # population std, like thinkorswim's Bollinger
    return out


def rolling_max(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = x[i - n + 1:i + 1].max()
    return out


def rolling_min(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        out[i] = x[i - n + 1:i + 1].min()
    return out


@dataclass
class Ind:
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    sma20: np.ndarray
    sma50: np.ndarray
    sma200: np.ndarray
    ema20: np.ndarray
    ema50: np.ndarray
    rsi14: np.ndarray
    rsi2: np.ndarray
    atr14: np.ndarray
    bbu: np.ndarray
    bbl: np.ndarray
    kcu: np.ndarray
    kcl: np.ndarray
    hh20: np.ndarray       # highest high of the 20 bars BEFORE this one
    ll20: np.ndarray
    vavg20: np.ndarray     # average volume of the 20 bars before this one


def indicators(bars: list[dict]) -> Ind:
    o = np.array([b["open"] for b in bars], float)
    h = np.array([b["high"] for b in bars], float)
    lo = np.array([b["low"] for b in bars], float)
    c = np.array([b["close"] for b in bars], float)
    v = np.array([b.get("volume") or 0 for b in bars], float)
    s20 = sma(c, 20)
    sd = rolling_std(c, 20)
    a = atr(h, lo, c, 14)
    e20 = ema(c, 20)
    a20 = atr(h, lo, c, 20)
    prev = lambda arr: np.concatenate([[np.nan], arr[:-1]])
    return Ind(o, h, lo, c, v, s20, sma(c, 50), sma(c, 200), e20, ema(c, 50), rsi(c, 14), rsi(c, 2), a,
               s20 + 2 * sd, s20 - 2 * sd, e20 + 1.5 * a20, e20 - 1.5 * a20,
               prev(rolling_max(h, 20)), prev(rolling_min(lo, 20)), prev(sma(v, 20)))


# ============================================================ swing setups
# name: (stop in ATRs, target in ATRs, max holding days)
SETUPS = {
    "Pullback": (1.5, 2.5, 10),
    "Breakout": (1.5, 3.0, 10),
    "Mean reversion": (2.0, 1.5, 5),
    "Bollinger reversal": (1.5, 1.5, 7),
    "Squeeze": (1.5, 2.5, 10),
}
SETUP_WHY = {
    ("Pullback", "long"): "Uptrend (above the 200-day, 20-day EMA over the 50-day); pulled back to the 20-day EMA and closed back above it",
    ("Pullback", "short"): "Downtrend (below the 200-day, 20-day EMA under the 50-day); bounced into the 20-day EMA and closed back below it",
    ("Breakout", "long"): "Closed above its 20-day high on 1.5x+ normal volume, above the 50-day, near the day's high",
    ("Breakout", "short"): "Closed below its 20-day low on 1.5x+ normal volume, below the 50-day, near the day's low",
    ("Mean reversion", "long"): "Short-term oversold (2-day RSI under 10) while still above the 200-day average",
    ("Mean reversion", "short"): "Short-term overbought (2-day RSI over 90) while below the 200-day average",
    ("Bollinger reversal", "long"): "Closed back inside the lower Bollinger Band after closing below it, with a green day",
    ("Bollinger reversal", "short"): "Closed back inside the upper Bollinger Band after closing above it, with a red day",
    ("Squeeze", "long"): "Volatility squeeze (Bollinger inside Keltner) just released, with upward momentum",
    ("Squeeze", "short"): "Volatility squeeze (Bollinger inside Keltner) just released, with downward momentum",
}


def _ok(*vals):
    return all(v == v for v in vals)      # no NaN


def signals_at(I: Ind, i: int) -> list[tuple[str, str]]:
    """Setups that fire on the close of bar i: [(name, 'long'|'short')]."""
    if i < 200 or i >= len(I.c):
        return []
    c, o, h, lo = I.c[i], I.o[i], I.h[i], I.l[i]
    a = I.atr14[i]
    if not _ok(a, I.sma200[i], I.ema20[i], I.ema50[i]) or a <= 0:
        return []
    out = []
    rng = h - lo
    # 1. Pullback to the 20-day EMA in a trend
    if c > I.sma200[i] and I.ema20[i] > I.ema50[i] and lo <= I.ema20[i] + 0.25 * a and c > I.ema20[i] and c > o \
            and 40 <= I.rsi14[i] <= 65:
        out.append(("Pullback", "long"))
    if c < I.sma200[i] and I.ema20[i] < I.ema50[i] and h >= I.ema20[i] - 0.25 * a and c < I.ema20[i] and c < o \
            and 35 <= I.rsi14[i] <= 60:
        out.append(("Pullback", "short"))
    # 2. Breakout / breakdown of the 20-day range on volume
    if _ok(I.hh20[i], I.vavg20[i], I.sma50[i]) and I.vavg20[i] > 0 and rng > 0:
        if c > I.hh20[i] and I.v[i] >= 1.5 * I.vavg20[i] and c > I.sma50[i] and (c - lo) / rng >= 0.75:
            out.append(("Breakout", "long"))
        if c < I.ll20[i] and I.v[i] >= 1.5 * I.vavg20[i] and c < I.sma50[i] and (h - c) / rng >= 0.75:
            out.append(("Breakout", "short"))
    # 3. Short-term mean reversion with the long-term trend
    if _ok(I.rsi2[i]):
        if c > I.sma200[i] and I.rsi2[i] < 10:
            out.append(("Mean reversion", "long"))
        if c < I.sma200[i] and I.rsi2[i] > 90:
            out.append(("Mean reversion", "short"))
    # 4. Bollinger band re-entry
    if _ok(I.bbl[i - 1], I.bbu[i - 1], I.bbl[i], I.bbu[i]):
        if I.c[i - 1] < I.bbl[i - 1] and c > I.bbl[i] and c > o:
            out.append(("Bollinger reversal", "long"))
        if I.c[i - 1] > I.bbu[i - 1] and c < I.bbu[i] and c < o:
            out.append(("Bollinger reversal", "short"))
    # 5. Squeeze release
    sq = [(I.bbu[j] < I.kcu[j] and I.bbl[j] > I.kcl[j]) if _ok(I.bbu[j], I.kcu[j], I.bbl[j], I.kcl[j]) else False
          for j in range(i - 6, i + 1)]
    if not sq[-1] and sum(sq[:-1]) >= 5 and _ok(I.sma20[i], I.sma20[i - 1]):
        mom, pmom = c - I.sma20[i], I.c[i - 1] - I.sma20[i - 1]
        if mom > 0 and mom > pmom:
            out.append(("Squeeze", "long"))
        elif mom < 0 and mom < pmom:
            out.append(("Squeeze", "short"))
    return out


def simulate(I: Ind, i: int, side: str, setup: str):
    """Trade a signal on bar i: enter at the next bar's open; stop/target in ATRs of bar i; stop checked first
    inside a bar (conservative); a gap through the stop fills at the open; time exit at the close of the last
    holding day. Returns (R, exit index, how) or None if there's no next bar."""
    sm, tm, hold = SETUPS[setup]
    if i + 1 >= len(I.c):
        return None
    e = I.o[i + 1]
    risk = sm * I.atr14[i]
    if risk <= 0 or e <= 0:
        return None
    long_ = side == "long"
    stop = e - risk if long_ else e + risk
    tgt = e + tm * I.atr14[i] if long_ else e - tm * I.atr14[i]
    last = min(i + hold, len(I.c) - 1)
    for j in range(i + 1, last + 1):
        o_, h_, l_ = I.o[j], I.h[j], I.l[j]
        if j > i + 1:   # gaps (the entry bar opens at the entry price)
            if (long_ and o_ <= stop) or (not long_ and o_ >= stop):
                return ((o_ - e) if long_ else (e - o_)) / risk, j, "stop"
            if (long_ and o_ >= tgt) or (not long_ and o_ <= tgt):
                return ((o_ - e) if long_ else (e - o_)) / risk, j, "target"
        if (long_ and l_ <= stop) or (not long_ and h_ >= stop):
            return -1.0, j, "stop"
        if (long_ and h_ >= tgt) or (not long_ and l_ <= tgt):
            return tm / sm, j, "target"
    if last < i + hold:          # not enough bars yet: trade still open
        return None
    cx = I.c[last]
    return ((cx - e) if long_ else (e - cx)) / risk, last, "time"


def backtest(bars: list[dict], years: int = YEARS) -> dict:
    """{(setup, side): stats} on the stock's own daily history (non-overlapping trades per setup/side)."""
    I = indicators(bars)
    n = len(I.c)
    start = max(200, n - years * 252)
    trades = {}
    busy = {}
    for i in range(start, n - 1):
        for setup, side in signals_at(I, i):
            k = (setup, side)
            if busy.get(k, -1) >= i:
                continue
            res = simulate(I, i, side, setup)
            if res is None:
                continue
            R, j, how = res
            busy[k] = j
            trades.setdefault(k, []).append((float(R), how, i, j - i))
    out = {}
    for k, ts in trades.items():
        out[k] = stats([t[0] for t in ts])
        out[k]["recent"] = stats([t[0] for t in ts if t[2] >= n - 252])["n"]
        out[k]["outcomes"] = [(round(t[0], 4), int(t[3])) for t in ts]     # (R, trading days held) for the option EV
    return out


def stats(Rs: list[float]) -> dict:
    n = len(Rs)
    if not n:
        return {"n": 0, "win": None, "exp": None, "avgWin": None, "avgLoss": None, "pf": None, "wilson": None}
    wins = [r for r in Rs if r >= WIN_R]
    pos = [r for r in Rs if r > 0]
    neg = [r for r in Rs if r <= 0]
    p = len(wins) / n
    z = 1.2816   # 80% two-sided -> 90% one-sided lower bound
    wil = (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)
    sm = ev.summarize(Rs)
    return {"n": n, "win": round(p, 4), "exp": round(sum(Rs) / n, 3), "se": sm.get("se"), "t": round(sm["t"], 2) if sm.get("t") is not None and math.isfinite(sm["t"]) else None,
            "avgWin": round(sum(pos) / len(pos), 3) if pos else None,
            "avgLoss": round(sum(neg) / len(neg), 3) if neg else None,
            "pf": round(sum(pos) / -sum(neg), 2) if neg and sum(neg) < 0 else None,
            "wilson": round(wil, 4)}


def completed_bars(bars: list[dict], today: date, session_over: bool) -> list[dict]:
    """Drop today's still-forming daily bar."""
    if not bars:
        return bars
    last = datetime.fromtimestamp(bars[-1]["time"], timezone.utc).date() if "time" in bars[-1] else None
    if last is not None and last >= today and not session_over:
        return bars[:-1]
    return bars


def liquid(bars: list[dict]) -> tuple[bool, str]:
    if len(bars) < 260:
        return False, "less than a year of price history"
    c = bars[-1]["close"]
    if c < MIN_PRICE:
        return False, f"price under ${MIN_PRICE:.0f}"
    dv = np.mean([b["close"] * (b.get("volume") or 0) for b in bars[-20:]])
    if dv < MIN_DOLLAR_VOL:
        return False, f"low trading volume (${dv / 1e6:.0f}M/day)"
    return True, ""


def market_trend(bars: list[dict]) -> dict:
    """SPY trend: 'up' above the 50 and 200-day averages, 'down' below both, else 'mixed'."""
    if len(bars) < 200:
        return {"trend": "unknown"}
    I = indicators(bars)
    c, s50, s200 = I.c[-1], I.sma50[-1], I.sma200[-1]
    t = "up" if c > s50 and c > s200 else "down" if c < s50 and c < s200 else "mixed"
    return {"trend": t, "close": round(float(c), 2), "sma50": round(float(s50), 2), "sma200": round(float(s200), 2)}


# ============================================================ option pricing
def ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(s, k, t, iv, call, r=RISK_FREE_RATE):
    if t <= 0 or iv <= 0:
        return max(0.0, s - k) if call else max(0.0, k - s)
    st = iv * math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * iv * iv) * t) / st
    d2 = d1 - st
    if call:
        return s * ncdf(d1) - k * math.exp(-r * t) * ncdf(d2)
    return k * math.exp(-r * t) * ncdf(-d2) - s * ncdf(-d1)


def bs_delta(s, k, t, iv, call, r=RISK_FREE_RATE):
    if t <= 0 or iv <= 0:
        return (1.0 if s > k else 0.0) if call else (-1.0 if s < k else 0.0)
    d1 = (math.log(s / k) + (r + 0.5 * iv * iv) * t) / (iv * math.sqrt(t))
    return ncdf(d1) if call else ncdf(d1) - 1


def tick(p, sym=""):
    """Round a premium to a valid tick: $0.05 at $3+ (pennies for SPY/QQQ/IWM), else $0.01."""
    if p is None:
        return None
    if p >= 3 and sym not in ("SPY", "QQQ", "IWM"):
        return round(round(p / 0.05) * 0.05, 2)
    return round(p, 2)


def market_odds(s, tgt, stop, iv, days, seed=7, paths=4000, steps_per_day=13, detail=False):
    """Chance the price reaches the target before the stop within `days` trading days (or ends at +0.3R or
    better), for a driftless random walk with the option's implied volatility (30-minute steps).
    detail=True: {"p": that chance, "pTarget": target first, "pStop": stop first, "pNeither", "endNeither": [end prices]}."""
    if iv <= 0 or days <= 0:
        return None
    long_ = tgt > s
    risk = abs(s - stop)
    rng = np.random.default_rng(seed)
    n = max(1, int(round(days * steps_per_day)))
    dt = 1.0 / (252 * steps_per_day)
    z = rng.standard_normal((paths, n))
    lp = np.log(s) + np.cumsum(-0.5 * iv * iv * dt + iv * math.sqrt(dt) * z, axis=1)
    p = np.exp(lp)
    if long_:
        hit_t, hit_s = p >= tgt, p <= stop
    else:
        hit_t, hit_s = p <= tgt, p >= stop
    big = n + 1
    ft = np.where(hit_t.any(axis=1), hit_t.argmax(axis=1), big)
    fs = np.where(hit_s.any(axis=1), hit_s.argmax(axis=1), big)
    win = ft < fs
    neither = (ft == big) & (fs == big)
    endR = ((p[:, -1] - s) if long_ else (s - p[:, -1])) / risk
    p_t, p_s = float((ft < fs).mean()), float((fs < ft).mean())
    win = win | (neither & (endR >= WIN_R))
    if detail:
        return {"p": round(float(win.mean()), 4), "pTarget": round(p_t, 4), "pStop": round(p_s, 4),
                "pNeither": round(float(neither.mean()), 4), "endNeither": p[neither, -1]}
    return round(float(win.mean()), 4)


# ============================================================ contracts
def chain_rows(chain: dict, now: datetime | None = None) -> list[dict]:
    """Flatten a Schwab chain into contract rows with the fields the picker needs."""
    now = now or datetime.now(timezone.utc)
    out = []
    for side, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for ek, strikes in (chain.get(key) or {}).items():
            exp = ek.split(":")[0]
            for sk, cs in strikes.items():
                for c in cs:
                    if c.get("nonStandard"):
                        continue
                    try:
                        bid, ask = float(c.get("bid") or 0), float(c.get("ask") or 0)
                        iv = float(c.get("volatility") or 0) / 100
                    except (TypeError, ValueError):
                        continue
                    ed = c.get("expirationDate")
                    try:
                        edt = datetime.fromisoformat(str(ed).replace("Z", "+00:00")) if ed else None
                    except ValueError:
                        edt = None
                    t = max(((edt - now).total_seconds() if edt else float(c.get("daysToExpiration") or 0) * 86400)
                            / (365 * 86400), 1e-6)
                    out.append({"sym": c.get("symbol"), "side": side, "exp": exp, "strike": float(c.get("strikePrice", sk)),
                                "bid": bid, "ask": ask, "mid": (bid + ask) / 2 if bid > 0 and ask > 0 else None,
                                "iv": iv, "t": t, "dte": int(c.get("daysToExpiration") or 0),
                                "oi": int(c.get("openInterest") or 0), "vol": int(c.get("totalVolume") or 0),
                                "delta": c.get("delta"), "mult": float(c.get("multiplier") or 100),
                                "qt": c.get("quoteTimeInLong")})
    return out


def pick_contract(rows, spot, call, dte_lo, dte_hi, dte_pref, delta_target, min_oi=100):
    """The liquid contract closest to the target delta, in the expiration closest to dte_pref."""
    side = "C" if call else "P"
    exps = sorted({r["exp"]: r["dte"] for r in rows if r["side"] == side and dte_lo <= r["dte"] <= dte_hi}.items(),
                  key=lambda kv: (abs(kv[1] - dte_pref), kv[1]))
    reasons = []
    for exp, _ in exps:
        best = None
        for r in rows:
            if r["exp"] != exp or r["side"] != side or r["mid"] is None:
                continue
            iv = r["iv"] if 0.03 < r["iv"] < 4 else None
            if iv is None:
                continue
            d = bs_delta(spot, r["strike"], r["t"], iv, call)
            dd = abs(abs(d) - delta_target)
            if dd > 0.15:
                continue
            spread = r["ask"] - r["bid"]
            if r["mid"] < 0.30:
                reasons.append("premium under $0.30")
                continue
            if spread > max(0.05, 0.08 * r["mid"]):
                reasons.append("bid-ask spread too wide")
                continue
            if r["oi"] < min_oi and (r.get("vol") or 0) < min_oi:   # new short-dated contracts: today's volume counts
                reasons.append(f"open interest and today's volume under {min_oi}")
                continue
            if best is None or dd < best[0]:
                best = (dd, {**r, "iv": iv, "bsDelta": round(d, 3)})
        if best:
            return best[1], None
    if not exps:
        return None, f"no expiration {dte_lo}-{dte_hi} days out"
    return None, ("no liquid contract near the target delta (" + ", ".join(sorted(set(reasons))[:2]) + ")") if reasons \
        else "no contract near the target delta"


def option_plan(c, spot, call, stop_u, t1_u, t2_u, years_stop, years_t1, years_t2, sym=""):
    """Entry at the mid; stop / targets = the option re-priced at the underlying stop / targets after the time it
    would typically take to get there (time decay included), shifted by today's model-vs-market difference."""
    k, t, iv = c["strike"], c["t"], c["iv"]
    model_now = bs_price(spot, k, t, iv, call)
    adj = c["mid"] - model_now                 # keep the market's price level (skew, rates, dividends)

    def at(u, dt):
        return max(0.01, bs_price(u, k, max(t - dt, 1e-6), iv, call) + adj * max(t - dt, 0) / t)

    entry = tick(c["mid"], sym)
    stop, t1, t2 = tick(at(stop_u, years_stop), sym), tick(at(t1_u, years_t1), sym), tick(at(t2_u, years_t2), sym)
    if not (t2 > entry > stop) or t1 <= entry:
        return None
    return {"entry": entry, "stop": stop, "t1": t1, "t2": t2}


OPT_COMMISSION = 0.65      # $ per contract per side (Schwab's standard options commission)


def _exit_bid(value, entry_mid, entry_half):
    """Selling price at exit: the model value minus a half-spread the same share of the price as at entry."""
    half = max(0.005, entry_half * (value / entry_mid)) if entry_mid > 0 else entry_half
    return max(0.0, value - half)


def option_ev(c, spot, call, risk_u, outcomes=None, model=None, days_hold=None):
    """Expected P/L of BUYING this option (at the ask) and selling it (at the bid), commissions both ways,
    in $ per contract and per $1 risked. This is the check that an underlying edge survives the option's
    spread, time decay and costs.
      outcomes: [(R, trading days held)] from the stock's own backtest -> each past trade is replayed on this
                contract (underlying exit = entry +/- R x risk, after that many days of decay).
      model:    market_odds(detail=True) -> target-first / stop-first / neither paths of the IV random walk.
    Returns {"ev$", "evPerRisk", "n", "basis"} or None."""
    k, t, iv, mult = c["strike"], c["t"], c["iv"], c.get("mult") or 100.0
    bid, ask = c["bid"], c["ask"]
    mid = c["mid"]
    if not (mid and ask > 0 and iv > 0):
        return None
    half = max(0.0, (ask - bid) / 2)
    adj = mid - bs_price(spot, k, t, iv, call)
    cost_in = ask + OPT_COMMISSION / mult
    sign = 1 if call else -1

    def value(u, dt_years):
        tl = max(t - dt_years, 1e-6)
        return max(0.0, bs_price(u, k, tl, iv, call) + adj * tl / t)

    pnls = []
    basis = None
    if outcomes:
        basis = "your backtest trades replayed on this option"
        for R, d in outcomes:
            u = spot + sign * R * risk_u
            pnls.append(_exit_bid(value(u, years(d)), mid, half) - OPT_COMMISSION / mult - cost_in)
    elif model and days_hold:
        basis = "market model (no history): driftless random walk at the option's IV"
        n = 4000
        tgt_px = _exit_bid(value(spot + sign * 2.0 * risk_u, years(days_hold) / 2), mid, half)
        stp_px = _exit_bid(value(spot - sign * risk_u, years(days_hold) / 2), mid, half)
        pt, ps = model["pTarget"], model["pStop"]
        ends = model.get("endNeither")
        e_neither = (float(np.mean([_exit_bid(value(float(u), years(days_hold)), mid, half) for u in ends[:400]]))
                     if ends is not None and len(ends) else mid)
        pnl = pt * tgt_px + ps * stp_px + (1 - pt - ps) * e_neither - OPT_COMMISSION / mult - cost_in
        pnls = [pnl] * n
    if not pnls:
        return None
    stop_val = _exit_bid(value(spot - sign * risk_u, 0.0), mid, half) - OPT_COMMISSION / mult
    risk_opt = max(cost_in - stop_val, 0.01)
    ev = float(np.mean(pnls))
    return {"ev$": round(ev * mult, 2), "evPerRisk": round(ev / risk_opt, 3), "n": len(outcomes or []),
            "basis": basis, "entryAsk": round(ask, 2), "commission": OPT_COMMISSION}


def flow_read(rows, call):
    """Today's option volume: calls vs puts, and contracts trading above their open interest."""
    cv = sum(r["vol"] for r in rows if r["side"] == "C")
    pv = sum(r["vol"] for r in rows if r["side"] == "P")
    unusual = [r for r in rows if r["vol"] >= 500 and r["vol"] > r["oi"]]
    uc = sum(1 for r in unusual if r["side"] == "C")
    up = len(unusual) - uc
    ratio = cv / pv if pv else None
    agree = None
    if ratio is not None and (cv + pv) >= 2000:
        agree = ratio >= 1.3 if call else ratio <= 0.77
    return {"callVol": cv, "putVol": pv, "ratio": round(ratio, 2) if ratio else None, "unusualCalls": uc,
            "unusualPuts": up, "agrees": agree}


def score(p, plan, n, exp_r, aligned, flow_agree, rel_vol, confluence, ev_override=None):
    """Expected profit per $1 risked on the option, scaled by how much history backs it, plus small bonuses for
    agreeing signals. ev_override: the option EV from option_ev() (bought at the ask, sold at the bid,
    commissions, decay). Without it the old shortcut is used (p x Target-2 gain - (1-p) x stop loss), which
    overstates the value whenever p counts wins smaller than Target 2."""
    gain, loss = plan["t2"] - plan["entry"], plan["entry"] - plan["stop"]
    if loss <= 0:
        return None, None
    ev = ev_override if ev_override is not None else (p * gain - (1 - p) * loss) / loss
    conf = min(1.0, n / 50.0) if n else 0.3
    bonus = (0.05 if aligned else -0.05 if aligned is False else 0) + (0.05 if flow_agree else 0) \
        + (0.03 if rel_vol and rel_vol >= 1.5 else 0) + 0.05 * max(0, confluence - 1) + (0.03 if (exp_r or 0) > 0.2 else 0)
    return round(ev, 3), round(ev * conf + bonus, 3)


def years(trading_days):
    return trading_days * 7 / 5 / 365.0
