"""Candle history for every timeframe the dashboard offers.

Schwab gives 1/5/15/30-minute, daily and weekly bars directly. 1-hour and
4-hour bars are built from 30-minute bars aligned to the 9:30 ET session open
(like thinkorswim), and monthly bars from daily bars.
"""
from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # Windows without the tzdata package
    ET = None

# timeframe -> (source, days of history, aggregate-to seconds or None)
TIMEFRAMES = {
    "1m":  ("1m", 5, None),
    "5m":  ("5m", 10, None),
    "15m": ("15m", 30, None),
    "30m": ("30m", 60, None),
    "1h":  ("30m", 90, 3600),
    "4h":  ("30m", 180, 4 * 3600),
    "D":   ("D", 3 * 365, None),
    "W":   ("D", 10 * 365, "W"),
    "M":   ("D", 20 * 365, "M"),
}
INTRADAY = {"1m", "5m", "15m", "30m", "1h", "4h"}


def _et(ms):
    t = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    return t.astimezone(ET) if ET else t.astimezone()  # fallback: PC local time


REG_OPEN, REG_CLOSE = 9 * 60 + 30, 16 * 60   # minutes after midnight ET
if ET is None:   # PC-local fallback assumes Central time: 8:30-15:00
    REG_OPEN, REG_CLOSE = 8 * 60 + 30, 15 * 60


def early_closes(start, end):
    """NYSE/Nasdaq 1:00 pm ET early closes between two dates (rule-based):
    the day after Thanksgiving, Christmas Eve (Mon-Thu) and July 3 (Mon-Thu).
    Today's actual hours from Schwab are merged on top of this by the server."""
    out, y = {}, start.year
    while y <= end.year:
        nov1 = date(y, 11, 1)
        thanksgiving = nov1 + timedelta(days=(3 - nov1.weekday()) % 7 + 21)
        for d in (thanksgiving + timedelta(days=1), date(y, 12, 24), date(y, 7, 3)):
            if d.weekday() < 4 or d == thanksgiving + timedelta(days=1):
                if start <= d <= end:
                    out[d] = 13 * 60
        y += 1
    return out


def _session(lt, closes=None):
    """'pre', 'reg' or 'post' for a bar starting at local (ET) time lt.
    closes: {date: close minute} for half days (e.g. 13:00 ET the day after Thanksgiving)."""
    m = lt.hour * 60 + lt.minute
    close = (closes or {}).get(lt.date(), REG_CLOSE)
    if m < REG_OPEN:
        return "pre"
    return "reg" if m < close else "post"


def is_ext(epoch_s, closes=None):
    """True if the bar starts outside the regular session (9:30-16:00 ET, or the half-day close)."""
    return _session(_et(epoch_s * 1000), closes) != "reg"


def clean_candles(raw):
    """Drop bad prints before anything is computed from them: non-numeric or non-positive prices, a high/low
    that doesn't contain the open/close, an impossible range (a low under 10% / high over 10x the close, e.g. a 0.01 print), and duplicate
    timestamps (the last copy wins). Returns the candles sorted by time."""
    out = {}
    for c in raw or []:
        try:
            t = int(c["datetime"])
            o, h, lo, cl = (float(c[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, lo, cl)):
            continue
        if h < max(o, cl) * (1 - 1e-9) or lo > min(o, cl) * (1 + 1e-9):
            continue
        if lo < 0.1 * cl or h > 10.0 * cl:       # e.g. a 0.01 print on a $400 stock (real crash days stay)
            continue
        out[t] = c
    return [out[t] for t in sorted(out)]


def _bar(c):
    return {"time": int(c["datetime"] // 1000), "open": c["open"], "high": c["high"],
            "low": c["low"], "close": c["close"], "volume": c.get("volume", 0)}


def _merge(group, t):
    return {"time": t, "open": group[0]["open"], "close": group[-1]["close"],
            "high": max(g["high"] for g in group), "low": min(g["low"] for g in group),
            "volume": sum(g.get("volume", 0) for g in group)}


def aggregate_intraday(raw, seconds, closes=None):
    """Session-aligned buckets that never mix sessions:
    regular hours from the 9:30 ET open (1h = 9:30, 10:30 ... 15:30-16:00; 4h = 9:30-13:30, 13:30-16:00),
    pre-market counted back from 9:30, after-hours counted forward from the close."""
    buckets, order = {}, []
    for c in raw:
        lt = _et(c["datetime"])
        sess = _session(lt, closes)
        if sess == "post":
            cm = (closes or {}).get(lt.date(), REG_CLOSE)
            anchor = lt.replace(hour=cm // 60, minute=cm % 60, second=0, microsecond=0)
        else:
            anchor = lt.replace(hour=REG_OPEN // 60, minute=REG_OPEN % 60, second=0, microsecond=0)
        idx = int((lt - anchor).total_seconds() // seconds)   # negative = pre-market
        key = (lt.date(), sess, idx)
        if key not in buckets:
            buckets[key] = []
            order.append((key, int((anchor + timedelta(seconds=idx * seconds)).timestamp())))
        buckets[key].append(_bar(c))
    # a partial first bucket (e.g. pre-market starting 4:00) is labelled with its first bar's time
    out = []
    for k, t in order:
        b = _merge(buckets[k], max(t, buckets[k][0]["time"]))
        b["_sess"] = k[1]
        out.append(b)
    return out


def aggregate_calendar(raw, unit):
    """Weekly (Monday) or monthly bars from daily bars, keyed by date strings."""
    buckets, order = {}, []
    for c in raw:
        d = _et(c["datetime"]).date() if ET else datetime.fromtimestamp(c["datetime"] / 1000, tz=timezone.utc).date()
        start = d - timedelta(days=d.weekday()) if unit == "W" else d.replace(day=1)
        if start not in buckets:
            buckets[start] = []
            order.append(start)
        buckets[start].append(_bar(c))
    return [{**_merge(buckets[s], 0), "time": s.isoformat()} for s in order]


def daily_bars(raw):
    out = []
    for c in raw:
        d = _et(c["datetime"]).date() if ET else datetime.fromtimestamp(c["datetime"] / 1000, tz=timezone.utc).date()
        out.append({**_bar(c), "time": d.isoformat()})
    return out


def patch_today(bars, tf, quote, today):
    """Make sure the D/W/M chart has today's bar, built from the live quote (Schwab's daily
    history may not include the session in progress). quote: chain["underlying"]. Returns a new list."""
    q = quote or {}
    o, h, l, last = q.get("openPrice"), q.get("highPrice"), q.get("lowPrice"), q.get("last")
    if not (o and h and l and last) or min(o, h, l, last) <= 0:
        return bars
    t_ms = q.get("tradeTime") or q.get("quoteTime")
    if t_ms and _et(t_ms).date() != today:   # quote is from an earlier session (pre-market / holiday)
        return bars
    vol = int(q.get("totalVolume") or 0)
    bars = [dict(b) for b in bars]
    if tf == "D":
        key = today.isoformat()
    elif tf == "W":
        key = (today - timedelta(days=today.weekday())).isoformat()
    else:
        key = today.replace(day=1).isoformat()
    if bars and bars[-1]["time"] == key:
        b = bars[-1]
        b.update(high=max(b["high"], h), low=min(b["low"], l), close=last)
        if tf == "D":
            b["volume"] = max(b.get("volume") or 0, vol)
    elif not bars or bars[-1]["time"] < key:
        bars.append({"time": key, "open": o, "high": max(h, o, last), "low": min(l, o, last), "close": last, "volume": vol})
    return bars


def fetch(client, sym, tf, ext=False, closes=None):
    """Returns (bars, is_daily). Intraday bars use epoch seconds, D/W/M use 'YYYY-MM-DD'.
    ext=True adds pre-market and after-hours bars (marked "ext": true).
    closes: {date: close minute ET} for half days."""
    src, days, agg = TIMEFRAMES[tf]
    now = datetime.now()
    call = getattr(client, {
        "1m": "get_price_history_every_minute",
        "5m": "get_price_history_every_five_minutes",
        "15m": "get_price_history_every_fifteen_minutes",
        "30m": "get_price_history_every_thirty_minutes",
        "D": "get_price_history_every_day",
    }[src])
    # Schwab limits how far back intraday bars go; if a long request is refused or
    # comes back empty, retry with less history instead of failing the chart.
    raw, last_err = [], None
    d = days
    while True:
        kwargs = {"start_datetime": now - timedelta(days=d), "end_datetime": now}
        if src != "D":
            kwargs["need_extended_hours_data"] = bool(ext)
        try:
            r = call(sym, **kwargs)
            r.raise_for_status()
            raw = clean_candles(r.json().get("candles", []) or [])
        except Exception as e:  # noqa: BLE001 - keep trying shorter windows
            last_err, raw = e, []
        if raw or d <= 5:
            break
        d = max(5, d // 2)
    if not raw and last_err:
        raise last_err

    if tf == "1m" and raw:  # last session only (with extended hours: the last two dates)
        dates = sorted({_et(c["datetime"]).date() for c in raw})
        keep = set(dates[-2:]) if ext else {dates[-1]}
        raw = [c for c in raw if _et(c["datetime"]).date() in keep]
    if src == "D":
        if agg in ("W", "M"):
            return aggregate_calendar(raw, agg), True
        return daily_bars(raw), True
    if agg:
        bars = aggregate_intraday(raw, agg, closes)
    else:
        bars = [_bar(c) for c in raw]
        for b in bars:
            b["_sess"] = _session(_et(b["time"] * 1000), closes)
    for b in bars:
        sess = b.pop("_sess")
        if ext:
            b["ext"] = sess != "reg"
    if not ext:   # Schwab can still send a stray bar outside regular hours
        bars = [b for b in bars if not is_ext(b["time"], closes)]
    return bars, False


def prev_day(client, sym):
    """High/low of the last completed session before today."""
    now = datetime.now()
    r = client.get_price_history_every_day(sym, start_datetime=now - timedelta(days=10))
    r.raise_for_status()
    today = (datetime.now(ET) if ET else datetime.now()).date()
    days = [c for c in clean_candles(r.json().get("candles", [])) if _et(c["datetime"]).date() < today]
    return {"pdh": days[-1]["high"], "pdl": days[-1]["low"]} if days else {}


# ---------------------------------------------------------------- demo data
def demo(tf, spot, ext=False):
    """Synthetic bars ending at `spot` for --demo mode."""
    bars, daily = _demo(tf, spot)
    if not ext or daily or tf not in ("1m", "5m", "15m", "30m"):
        return bars, daily
    step = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800}[tf]
    rnd = random.Random(5)
    by_day = {}
    for b in bars:
        by_day.setdefault(_et(b["time"] * 1000).date(), []).append(b)
    out = []
    for day in sorted(by_day):
        reg = by_day[day]
        o0, c1 = reg[0]["open"], reg[-1]["close"]
        pre = []
        p = o0
        for i in range(int(5.5 * 3600 / step), 0, -1):          # 4:00 -> 9:30 ET
            t = reg[0]["time"] - i * step
            q = p + rnd.gauss(0, 0.06 * math.sqrt(step / 60))
            pre.append({"time": t, "open": round(p, 2), "close": round(q, 2), "high": round(max(p, q) + 0.03, 2),
                        "low": round(min(p, q) - 0.03, 2), "volume": int(abs(rnd.gauss(2e4, 8e3)) * step / 60), "ext": True})
            p = q
        if pre:   # make the pre-market end where the session opens
            shift = o0 - pre[-1]["close"]
            for b in pre:
                for k in ("open", "close", "high", "low"):
                    b[k] = round(b[k] + shift, 2)
        post, p = [], c1
        for i in range(int(4 * 3600 / step)):                     # 16:00 -> 20:00 ET
            t = reg[-1]["time"] + (i + 1) * step
            q = p + rnd.gauss(0, 0.05 * math.sqrt(step / 60))
            post.append({"time": t, "open": round(p, 2), "close": round(q, 2), "high": round(max(p, q) + 0.03, 2),
                         "low": round(min(p, q) - 0.03, 2), "volume": int(abs(rnd.gauss(1.5e4, 6e3)) * step / 60), "ext": True})
            p = q
        out += pre + [{**b, "ext": False} for b in reg] + post
    return out, False


def _demo(tf, spot):
    rnd = random.Random(hash(tf) & 0xFFFF)
    if tf in INTRADAY:
        step = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400}[tf]
        per_day = max(1, 23400 // step) + (1 if 23400 % step else 0)
        days = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 120}[tf]
        n = per_day * days
        vol = 0.35 * math.sqrt(step / 60)
        prices = [spot]
        for _ in range(n - 1):
            prices.append(prices[-1] - rnd.gauss(0.002 * step / 60 * 0.1, vol))
        prices.reverse()
        sessions, d = [], datetime(2026, 11, 25, 14, 30, tzinfo=timezone.utc)
        while len(sessions) < days:          # last `days` weekdays ending 11/25
            if d.weekday() < 5:
                sessions.append(d)
            d -= timedelta(days=1)
        sessions.reverse()
        out, i = [], 0
        for d in sessions:
            for k in range(per_day):
                o = prices[i - 1] if i else prices[0]
                c = prices[i]
                out.append({"time": int((d + timedelta(seconds=k * step)).timestamp()),
                            "open": round(o, 2), "close": round(c, 2),
                            "high": round(max(o, c) + abs(rnd.gauss(0, vol / 3)), 2),
                            "low": round(min(o, c) - abs(rnd.gauss(0, vol / 3)), 2),
                            "volume": int(abs(rnd.gauss(4e5, 1.5e5)) * step / 60)})
                i += 1
        out[-1]["close"] = spot
        return out, False
    n = {"D": 500, "W": 400, "M": 240}[tf]
    unit = {"D": 1, "W": 7, "M": 30}[tf]
    vol = 0.012 * math.sqrt(unit)
    prices = [spot]
    for _ in range(n - 1):
        prices.append(prices[-1] / math.exp(rnd.gauss(0.0004 * unit, vol)))
    prices.reverse()
    out, d = [], datetime(2026, 11, 25)
    dates = []
    while len(dates) < n:
        if tf != "D" or d.weekday() < 5:
            dates.append(d.date())
        d -= timedelta(days=unit if tf != "D" else 1)
    dates.reverse()
    if tf == "W":
        dates = [x - timedelta(days=x.weekday()) for x in dates]
    if tf == "M":
        dates = [x.replace(day=1) for x in dates]
    seen = set()
    for i, (dt, c) in enumerate(zip(dates, prices)):
        if dt in seen:
            continue
        seen.add(dt)
        o = prices[i - 1] if i else c
        out.append({"time": dt.isoformat(), "open": round(o, 2), "close": round(c, 2),
                    "high": round(max(o, c) * (1 + abs(rnd.gauss(0, vol / 3))), 2),
                    "low": round(min(o, c) * (1 - abs(rnd.gauss(0, vol / 3))), 2),
                    "volume": int(abs(rnd.gauss(5e7, 1.5e7)) * unit)})
    out[-1]["close"] = spot
    return out, True
