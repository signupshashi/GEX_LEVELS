"""Trade management and the desk's professional extras, as plain functions (the server wires them up):

  trade_state     where an open desk trade stands now: stop / targets hit, days left, what to do next
  match_real      your real Schwab option positions matched to the desk trades they came from
  stock_plan      the same trade in shares: size, risk, reward to risk (to compare with the option)
  order_text      the thinkorswim order, written out field by field, plus the bracket to attach
  iv_rank         where today's at-the-money IV sits in this stock's own saved history
  AlertBook       de-duplicated alerts (new trade, entry zone, stop, targets, time stop, data check)
  analytics       paper record: equity curve, drawdown, option vs stock, by setup, slippage from real fills
  eod_report      the end-of-day report (HTML), saved each evening

All prices follow the ticket's rules: stop and targets are on the STOCK price and act as soon as it trades
there (the backtest uses the same intraday touch), a third at T1 with the stop moved to break-even, a third
at T2, the rest at T3 or the time stop.
"""
from __future__ import annotations

import html
import json
import math
import threading
import time
from datetime import date, datetime
from pathlib import Path

import numpy as np

import opps

OPT_COMM = 0.65


# ----------------------------------------------------------------------------- 1. open-trade state
def _walk(row, bars_after):
    """Replay completed bars after the entry day: (hit1, hit2, done_how or None, stop now)."""
    u = row["under"]
    sgn = 1 if row["side"] == "long" else -1
    stop, hit1, hit2 = u["stop"], False, False
    for b in bars_after:
        o, h, lo = b["open"], b["high"], b["low"]
        adverse, fav = (lo, h) if sgn > 0 else (h, lo)
        if (o - stop) * sgn <= 0 or (adverse - stop) * sgn <= 0:
            return hit1, hit2, ("break-even stop" if hit1 else "stop"), stop
        if not hit1 and (fav - u["t1"]) * sgn >= 0:
            hit1, stop = True, u["price"]
        if hit1 and not hit2 and (fav - u["t2"]) * sgn >= 0:
            hit2 = True
        if hit2 and (fav - u["t3"]) * sgn >= 0:
            return hit1, hit2, "target 3", stop
    return hit1, hit2, None, stop


def option_value(row, spot, days_held):
    """Model value of the ticket's option at `spot` after `days_held` trading days (entry IV, the entry's
    model-vs-market gap decaying with time), and the P/L per contract if sold at the bid now."""
    k, iv, call = row["strike"], (row.get("greeks") or {}).get("iv") or 0.3, row["dir"] == "CALL"
    t0 = max(row["dte"], 1) / 365
    t = max(t0 - opps.years(days_held), 1e-6)
    mid0 = row["mid"]
    adj = mid0 - opps.bs_price(row["under"]["price"], k, t0, iv, call)
    v = max(0.0, opps.bs_price(spot, k, t, iv, call) + adj * t / t0)
    half = (row["ask"] - row["bid"]) / 2 / mid0 if mid0 else 0
    return v, (v * (1 - half) - row["ask"]) * 100 - 2 * OPT_COMM


def trade_state(row: dict, bars_after: list[dict], live: float | None, real: dict | None = None) -> dict:
    """One open desk trade now. bars_after = completed daily bars after the entry day (not today)."""
    u, sgn = row["under"], (1 if row["side"] == "long" else -1)
    hit1, hit2, done, stop = _walk(row, bars_after)
    held = len(bars_after)
    left = row["holdDays"] - held
    risk_u = abs(u["price"] - u["stop"]) or 1e-9
    out = {"id": row["id"], "symbol": row["symbol"], "dir": row["dir"], "side": row["side"], "setup": row["setup"],
           "strike": row["strike"], "exp": row["exp"], "day": row["day"], "kind": row.get("kind", "pick"),
           "entry": u["price"], "stopNow": round(stop, 2), "t1": u["t1"], "t2": u["t2"], "t3": u["t3"],
           "hit1": hit1, "hit2": hit2, "daysHeld": held, "daysLeft": left, "live": live, "real": real,
           "optionAsk": row["ask"]}
    if done:
        out.update({"status": "closed", "action": f"Closed by the plan: {done}. Scored in the paper record after the close.",
                    "level": "info"})
        return out
    if live is None:
        out.update({"status": "no quote", "action": "No live quote: check the price in thinkorswim.", "level": "warn"})
        return out
    r_now = (live - u["price"]) * sgn / risk_u
    val, pnl = option_value(row, live, held)
    out.update({"rNow": round(r_now, 2), "optionNow": round(val, 2), "optionPnl": round(pnl, 2)})
    if (live - stop) * sgn <= 0:
        status, action, level = "stop", (f"EXIT: {row['symbol']} at {live:.2f} is through the "
                                          f"{'break-even ' if hit1 else ''}stop {stop:.2f}. Close the whole position."), "bad"
    elif hit2 and (live - u["t3"]) * sgn >= 0:
        status, action, level = "t3", f"Target 3 {u['t3']:.2f} reached: sell the rest.", "good"
    elif hit1 and not hit2 and (live - u["t2"]) * sgn >= 0:
        status, action, level = "t2", f"Target 2 {u['t2']:.2f} reached: sell another third.", "good"
    elif not hit1 and (live - u["t1"]) * sgn >= 0:
        status, action, level = "t1", f"Target 1 {u['t1']:.2f} reached: sell a third and move the stop to break-even ({u['price']:.2f}).", "good"
    elif left <= 0:
        status, action, level = "time", f"Time stop: the {row['holdDays']}-day hold is over. Exit at today's close.", "warn"
    elif (live - stop) * sgn <= 0.25 * risk_u:
        status, action, level = "near stop", f"Near the stop ({stop:.2f}). Keep the stop; don't widen it.", "warn"
    else:
        nxt = u["t1"] if not hit1 else u["t2"] if not hit2 else u["t3"]
        status, action, level = "holding", (f"Holding. Stop {stop:.2f}, next target {nxt:.2f}, "
                                            f"{left} trading day{'s' if left != 1 else ''} left."), "ok"
    if left == 1 and status == "holding":
        action += " Time stop tomorrow."
    out.update({"status": status, "action": action, "level": level})
    return out


def match_real(rows: list[dict], positions: list[dict]) -> dict:
    """Desk trade id -> your real Schwab option position on the same contract (same underlying, call/put,
    strike and expiration). Each position is matched once, to the newest trade."""
    out, used = {}, set()
    for r in sorted(rows, key=lambda x: x["day"], reverse=True):
        for i, p in enumerate(positions or []):
            if i in used or p.get("type") != "OPTION":
                continue
            if p.get("underlying") == r["symbol"] and (p.get("cp") or "")[:1] == r["dir"][0] \
                    and abs(float(p.get("strike") or 0) - float(r["strike"])) < 1e-6 and p.get("exp") == r["exp"]:
                out[r["id"]] = {"qty": p.get("qty"), "avg": p.get("avg"), "mark": p.get("mark"), "openPL": p.get("openPL"),
                                "account": p.get("account")}
                used.add(i)
                break
    return out


def unmatched_positions(positions: list[dict], matched_ids: dict, rows: list[dict]) -> list[dict]:
    """Option positions that don't come from a desk trade (shown so nothing open is hidden)."""
    keys = {(r["symbol"], r["dir"][0], float(r["strike"]), r["exp"]) for r in rows if r["id"] in matched_ids}
    out = []
    for p in positions or []:
        if p.get("type") != "OPTION":
            continue
        k = (p.get("underlying"), (p.get("cp") or "?")[:1], float(p.get("strike") or 0), p.get("exp"))
        if k not in keys:
            out.append({"symbol": p.get("underlying"), "contract": p.get("tos") or p.get("symbol"), "qty": p.get("qty"),
                        "openPL": p.get("openPL"), "dte": p.get("dte")})
    return out


# ----------------------------------------------------------------------------- 2. the stock version
def stock_plan(price, stop, t1, t2, t3, side, budget=None, slip_bps=5.0) -> dict:
    """The ticket as a share trade: same entry, stop and targets; shares sized to the per-trade budget;
    reward to risk after slippage on both sides (Schwab charges no stock commission)."""
    sgn = 1 if side == "long" else -1
    risk_ps = abs(price - stop) + 2 * price * slip_bps / 1e4
    shares = int(budget // risk_ps) if budget and risk_ps > 0 else None
    rr = {k: round(((tv - price) * sgn - 2 * price * slip_bps / 1e4) / risk_ps, 2) for k, tv in (("t1", t1), ("t2", t2), ("t3", t3))}
    return {"action": "BUY" if sgn > 0 else "SELL SHORT", "entry": round(price, 2), "stop": round(stop, 2),
            "riskPerShare": round(risk_ps, 2), "shares": shares,
            "riskDollars": round(shares * risk_ps, 2) if shares else None,
            "cost": round(shares * price, 2) if shares else None, "rr": rr,
            "note": ("Short selling needs a margin account and shares to borrow." if sgn < 0 else None)}


# ----------------------------------------------------------------------------- 4. thinkorswim order
def order_text(t: dict, contracts: int | None) -> dict:
    """The order for thinkorswim, field by field, plus the bracket to attach ('1st trgs OCO')."""
    q = max(1, int(contracts or 1))
    third = max(1, round(q / 3))
    exp = datetime.fromisoformat(t["exp"]).strftime("%d %b %y").upper()
    k = f"{float(t['strike']):g}"
    side = "CALL" if t["dir"] == "CALL" else "PUT"
    contract = f"{t['symbol']} 100 {exp} {k} {side}"
    entry = f"BUY +{q} {contract} @{t['entry']['limit']:.2f} LMT"
    o, u = t["option"], t["under"]
    steps = [f"Symbol {t.get('tos') or contract}: Buy {q} at a {t['entry']['limit']:.2f} limit (don't pay over {t['entry']['max']:.2f}), DAY.",
             f"Advanced order: 1st trgs OCO. Target: Sell {third} at {o['t1']:.2f} limit, GTC (stock target 1 {u['t1']:.2f}).",
             f"Stop: Sell {q} STOP when the option trades at {o['stop']:.2f}, GTC. The plan's real stop is the stock at "
             f"{u['stop']:.2f}; for that, use a conditional stop on {t['symbol']} instead.",
             "After target 1 fills: move the stop to break-even and set the next third at target 2 "
             f"({o['t2']:.2f}, stock {u['t2']:.2f})."]
    return {"contract": contract, "entry": entry, "steps": steps, "quantity": q, "first": third,
            "text": entry + "\n" + "\n".join(steps)}


# ----------------------------------------------------------------------------- 7. IV rank
def atm_iv(rec: dict, min_dte=20, max_dte=60) -> float | None:
    """ATM implied vol of a saved snapshot (compact record), from the expiration nearest 30 days in [min,max]."""
    ix = {c: i for i, c in enumerate(rec.get("cols") or [])}
    spot = rec.get("spot")
    if not spot or not ix:
        return None
    best = {}
    for r in rec["rows"]:
        dte, iv = r[ix["dte"]], r[ix["iv"]]
        if dte is None or not (min_dte <= dte <= max_dte) or iv is None or iv <= 0 or iv > 400:
            continue
        d = abs(r[ix["strike"]] - spot)
        key = r[ix["exp"]]
        cur = best.get(key)
        if cur is None or d < cur[0] - 1e-9:
            best[key] = (d, dte, [iv])
        elif abs(d - cur[0]) < 1e-9:
            cur[2].append(iv)
    if not best:
        return None
    exp = min(best, key=lambda e: abs(best[e][1] - 30))
    v = float(np.mean(best[exp][2]))
    return v / 100 if v > 3 else v                 # Schwab gives IV in percent


def iv_rank(history: list[tuple[str, float]], current: float | None, min_days=30) -> dict:
    """IV rank (where today sits between the year's low and high) and percentile, from saved snapshots."""
    vals = [v for _, v in history[-252:] if v]
    if current is None or len(vals) < min_days:
        return {"status": "building", "days": len(vals), "need": min_days}
    lo, hi = min(vals), max(vals)
    rank = 100 * (current - lo) / (hi - lo) if hi > lo else 50.0
    pct = 100 * sum(1 for v in vals if v < current) / len(vals)
    return {"status": "ok", "days": len(vals), "rank": round(max(0.0, min(100.0, rank))), "pct": round(pct),
            "low": round(lo, 4), "high": round(hi, 4), "current": round(current, 4),
            "label": "expensive" if rank >= 80 else "cheap" if rank <= 20 else "normal"}


# ----------------------------------------------------------------------------- 5. alerts
class AlertBook:
    """Alerts, each raised once (by key), kept for the day in a small JSON file."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self):
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def raise_(self, day: str, key: str, title: str, text: str, level="info", ts=None) -> bool:
        with self.lock:
            d = self._read()
            if d.get("day") != day:
                d = {"day": day, "items": []}
            if any(a["key"] == key for a in d["items"]):
                return False
            d["items"].append({"key": key, "title": title, "text": text, "level": level, "ts": ts or time.time()})
            d["items"] = d["items"][-300:]
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(d))
            tmp.replace(self.path)
            return True

    def since(self, ts: float) -> list[dict]:
        return [a for a in self._read().get("items", []) if a["ts"] > ts]

    def today(self) -> list[dict]:
        return list(self._read().get("items", []))


def desk_alerts(book: AlertBook, day: str, picks: list[dict], states: list[dict], live: dict, ts=None) -> int:
    """New desk trades, price entering a trade's entry zone, and every management action, once each."""
    n = 0
    for p in picks or []:
        pid = f"{p['symbol']}|{p['setup']}|{p['side']}"
        n += book.raise_(day, "new|" + pid, f"New desk trade: {p['symbol']} {p['dir']} {float(p['strike']):g}",
                         f"{p['setup']} {p['side']}, limit {p['entry']['limit']:.2f}, confidence {p['confidence']}.", "good", ts)
        px = live.get(p["symbol"])
        z = p["under"]["entryZone"]
        if px and z[0] <= px <= z[1]:
            n += book.raise_(day, "zone|" + pid, f"{p['symbol']} is in the entry zone",
                             f"{px:.2f} is inside {z[0]:.2f}-{z[1]:.2f}. Option limit {p['entry']['limit']:.2f}.", "info", ts)
    for s in states or []:
        if s["status"] in ("stop", "t1", "t2", "t3", "time", "near stop"):
            lvl = {"stop": "bad", "near stop": "warn", "time": "warn"}.get(s["status"], "good")
            n += book.raise_(day, f"{s['status']}|{s['id']}", f"{s['symbol']} {s['dir']} {float(s['strike']):g}: {s['status']}",
                             s["action"], lvl, ts)
    return n


# ----------------------------------------------------------------------------- 6. analytics
def analytics(rows: list[dict], fills: list[dict] | None = None) -> dict:
    """Paper record in depth: equity curve (by exit day), drawdown, option vs the same trades in shares,
    results by setup and by market verdict, and slippage of your real fills against the ask the desk assumed."""
    done = sorted([r for r in rows if r.get("result")], key=lambda r: (r["result"].get("exitDay") or r["day"], r["day"]))
    picks = [r for r in done if r.get("kind", "pick") == "pick"]
    out = {"closed": len(done), "closedPicks": len(picks)}
    if picks:
        opt = np.array([r["result"]["optionPnl"] for r in picks], float)
        stk = np.array([r["result"]["stockR"] for r in picks], float)
        optr = np.array([r["result"].get("optionR") if r["result"].get("optionR") is not None else np.nan for r in picks], float)
        eq = np.cumsum(opt)
        peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))
        dd = peak - np.concatenate([[0.0], eq])
        out.update({
            "equity": [{"day": r["result"].get("exitDay") or r["day"], "pnl": round(float(x), 2)} for r, x in zip(picks, eq)],
            "maxDrawdown": round(float(dd.max()), 2), "totalPnl": round(float(eq[-1]), 2),
            "option": {"avgPnl": round(float(opt.mean()), 2), "win": round(float((opt > 0).mean()), 3),
                       "avgR": round(float(np.nanmean(optr)), 3) if np.isfinite(optr).any() else None},
            "stock": {"avgR": round(float(stk.mean()), 3), "win": round(float((stk > 0).mean()), 3)},
            "bySetup": _group(picks, lambda r: f"{r['setup']} {r['side']}"),
            "byBias": _group(picks, lambda r: r.get("bias") or "unknown"),
        })
        out["better"] = ("shares" if out["stock"]["avgR"] > (out["option"]["avgR"] or -9) else "options") if out["option"]["avgR"] is not None else None
    out["slippage"] = slippage(rows, fills or [])
    return out


def _group(rows, keyf):
    g = {}
    for r in rows:
        g.setdefault(keyf(r), []).append(r["result"])
    return {k: {"n": len(v), "avgPnl": round(float(np.mean([x["optionPnl"] for x in v])), 2),
                "avgStockR": round(float(np.mean([x["stockR"] for x in v])), 3)} for k, v in sorted(g.items())}


def slippage(rows: list[dict], fills: list[dict]) -> dict:
    """Your real opening fills on desk contracts vs the ask the desk logged that day (per contract, $).
    Positive = you paid more than the ask the desk assumed."""
    by = {}
    for f in fills:
        if f.get("type", "OPTION") != "OPTION" or (f.get("qty") or 0) <= 0:
            continue
        by.setdefault((f.get("underlying"), (f.get("cp") or "")[:1], float(f.get("strike") or 0), f.get("exp"), f.get("date")), []).append(f)
    diffs = []
    for r in rows:
        k = (r["symbol"], r["dir"][0], float(r["strike"]), r["exp"], r["day"])
        for f in by.get(k, []):
            diffs.append({"symbol": r["symbol"], "day": r["day"], "fill": f["price"], "ask": r["ask"],
                          "perContract": round((f["price"] - r["ask"]) * 100, 2)})
    if not diffs:
        return {"n": 0, "note": "No real fills on desk contracts yet (fills come from your Schwab trade history)."}
    v = [d["perContract"] for d in diffs]
    return {"n": len(diffs), "avgPerContract": round(float(np.mean(v)), 2), "worst": max(v), "rows": diffs[-20:]}


# ----------------------------------------------------------------------------- 8. end-of-day report
def eod_report(day: str, desk: dict, states: list[dict], paper_summary: dict, alerts: list[dict], ana: dict) -> str:
    """One self-contained HTML page: verdict, trades, rejections by stage, open trades and actions, the
    paper record and today's alerts."""
    e = html.escape
    res = (desk or {}).get("result") or {}
    m = res.get("market") or {}
    tr = m.get("trends") or {}
    spy = tr.get("SPY") or {}
    stages = {}
    for r in res.get("rejected") or []:
        stages[r["stage"]] = stages.get(r["stage"], 0) + 1

    def row(*cells):
        return "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
    picks = res.get("picks") or []
    body = [f"<h1>Trade Desk report, {e(day)}</h1>",
            f"<p><b>Market verdict: {e(str(m.get('bias', '–')))}</b> (score {m.get('score', '–')}). {e(str(m.get('why', '')))}</p>",
            f"<p>SPY last close {spy.get('close', '–')}" + (f", live {spy['live']} ({spy['chgLive']:+.2%})" if spy.get("live") else "") + ".</p>",
            f"<p>Data: {e(str((res.get('dataStatus') or {}).get('state', 'unknown')))}"
            + (f". Morning data check: {e(res['dataCheck']['summary'])}" if res.get("dataCheck") else "") + ".</p>",
            "<h2>Trades</h2>"]
    if picks:
        body.append("<table><tr><th>#</th><th>Trade</th><th>Setup</th><th>Limit</th><th>Stop (stock)</th><th>Targets (stock)</th><th>Size</th><th>Confidence</th></tr>")
        for p in picks:
            body.append(row(p.get("rank"), e(f"{p['symbol']} {p['dir']} {float(p['strike']):g} {p['exp']}"), e(f"{p['setup']} {p['side']}"),
                            f"{p['entry']['limit']:.2f}", p["under"]["stop"], f"{p['under']['t1']} / {p['under']['t2']} / {p['under']['t3']}",
                            (p.get("size") or {}).get("contracts", 0), p["confidence"]))
        body.append("</table>")
    else:
        body.append(f"<p>No trade. {e(str(res.get('noTrade') or ''))}</p>")
    if stages:
        body.append("<p>Signals stopped at: " + ", ".join(f"{e(k)} {v}" for k, v in sorted(stages.items(), key=lambda kv: -kv[1])) + "</p>")
    body.append("<h2>Open trades</h2>")
    if states:
        body.append("<table><tr><th>Trade</th><th>Since</th><th>Status</th><th>R now</th><th>Option P/L est.</th><th>What to do</th></tr>")
        for s in states:
            body.append(row(e(f"{s['symbol']} {s['dir']} {float(s['strike']):g}"), e(s["day"]), e(s["status"]),
                            s.get("rNow", "–"), s.get("optionPnl", "–"), e(s["action"])))
        body.append("</table>")
    else:
        body.append("<p>None.</p>")
    ps = paper_summary or {}
    body.append("<h2>Paper record</h2>")
    body.append(f"<p>Logged {ps.get('logged', 0)}, open {ps.get('open', 0)}, closed {ps.get('closed', 0)} "
                f"(desk picks {ps.get('closedPicks', 0)}" + (f", average ${ps['avgPickPnl']:,.2f} per contract" if ps.get("avgPickPnl") is not None else "") + ").</p>")
    if ana.get("option"):
        body.append(f"<p>Options: average ${ana['option']['avgPnl']:,.2f} per contract, win {ana['option']['win']:.0%}. "
                    f"Same trades in shares: average {ana['stock']['avgR']:+.3f}R, win {ana['stock']['win']:.0%}. "
                    f"Max drawdown ${ana['maxDrawdown']:,.2f}.</p>")
    if alerts:
        body.append("<h2>Today's alerts</h2><ul>" + "".join(
            f"<li>{datetime.fromtimestamp(a['ts']).strftime('%H:%M')} {e(a['title'])}: {e(a['text'])}</li>" for a in alerts) + "</ul>")
    body.append("<p style='color:#666'>Not financial advice. Estimates from Schwab quotes and Black-Scholes.</p>")
    css = ("body{font-family:system-ui,sans-serif;max-width:900px;margin:24px auto;padding:0 16px;color:#111}"
           "table{border-collapse:collapse;width:100%;font-size:14px}td,th{border:1px solid #ddd;padding:4px 6px;text-align:left}"
           "h1{font-size:22px}h2{font-size:17px;margin-top:22px}")
    return f"<!doctype html><html><head><meta charset='utf-8'><title>Desk report {e(day)}</title><style>{css}</style></head><body>{''.join(body)}</body></html>"


def trading_days_after(day_iso: str, bars: list[dict]) -> list[dict]:
    return [b for b in bars if (b.get("date") or datetime.utcfromtimestamp(b["time"]).date().isoformat()) > day_iso]


__all__ = ["trade_state", "match_real", "unmatched_positions", "stock_plan", "order_text", "atm_iv", "iv_rank",
           "AlertBook", "desk_alerts", "analytics", "slippage", "eod_report", "option_value", "math", "date"]
