"""One standard of evidence for every "does this setup make money?" verdict in the app: the Edge tracker (intraday
GEX setups), the Opportunities tab and the Trade Desk (swing setups) all call verdict() below.

Verdicts, on R per trade (after costs where the caller has them):
  data      fewer than MIN_N trades: nothing can be said
  proven    at least PROVEN_MIN_N trades AND the 95% interval of the average lies above zero after adjusting for
            how many setups are being tracked (Bonferroni: with 10 setups, one would look "proven" by luck far
            too often at a plain 95%)
  losing    at least MIN_N trades and the plain 95% interval lies below zero (no adjustment: when the question is
            "should this be hidden?", the cautious answer is the easier one)
  positive / negative   anything in between: not enough evidence either way

The desk also has a looser bar, paper_eligible(): pooled average above zero with t >= 1 over 30+ trades. That is
enough to PAPER-trade a setup and start its live record, never enough to call it proven.
"""
from __future__ import annotations

import math
from statistics import NormalDist

MIN_N = 20               # trades before any verdict
PROVEN_MIN_N = 50        # trades before "proven"
CONFIDENCE = 0.95
PAPER_MIN_N, PAPER_MIN_T = 30, 1.0
_N = NormalDist()


def z_for(m: int = 1, confidence: float = CONFIDENCE) -> float:
    """Two-sided z for `confidence`, Bonferroni-adjusted for m setups tested side by side."""
    m = max(1, int(m or 1))
    return _N.inv_cdf(1 - (1 - confidence) / (2 * m))


def summarize(values) -> dict:
    """n, mean, sd, se, t of a list of R values."""
    v = [float(x) for x in values if x is not None and x == x]
    n = len(v)
    if not n:
        return {"n": 0}
    mean = sum(v) / n
    out = {"n": n, "exp": mean}
    if n >= 2:
        sd = math.sqrt(sum((x - mean) ** 2 for x in v) / (n - 1))
        se = sd / math.sqrt(n)
        out.update(sd=sd, se=se, t=(mean / se) if se > 0 else (math.inf if mean > 0 else -math.inf if mean < 0 else 0.0))
    return out


def interval(st: dict, m: int = 1) -> tuple[float, float] | None:
    """(lo, hi) of the average at 95%, adjusted for m setups."""
    if st.get("n", 0) < 2 or st.get("se") is None:
        return None
    z = z_for(m)
    return st["exp"] - z * st["se"], st["exp"] + z * st["se"]


def verdict(st: dict, m: int = 1, min_n: int = MIN_N, proven_n: int = PROVEN_MIN_N) -> dict:
    """st: {"n", "exp", "se"} (summarize() output, or any stats dict with those keys).
    m: how many setups are tracked side by side (for the adjustment)."""
    n = st.get("n", 0) or 0
    if n < min_n or st.get("se") is None:
        return {"v": "data", "label": f"Not enough data ({n}/{min_n})"}
    adj = interval(st, m)
    plain = interval(st, 1)
    if n >= proven_n and adj[0] > 0:
        return {"v": "proven", "label": "Proven edge"}
    if plain[1] < 0:
        return {"v": "losing", "label": "Losing"}
    if st["exp"] > 0:
        need = f" (needs {proven_n} trades)" if n < proven_n else ""
        return {"v": "positive", "label": f"Positive, not proven yet{need}"}
    return {"v": "negative", "label": "Negative so far"}


def paper_eligible(st: dict) -> bool:
    """Good enough to paper-trade (and to appear on the desk as paper): n >= 30, average > 0, t >= 1."""
    return (st.get("n", 0) or 0) >= PAPER_MIN_N and (st.get("exp") or 0) > 0 and (st.get("t") or 0) >= PAPER_MIN_T


RULES_TEXT = (f"Proven: {PROVEN_MIN_N}+ trades and the whole 95% range of the average above zero, adjusted for the number "
              f"of setups tracked. Losing: {MIN_N}+ trades and the whole 95% range below zero. Paper-eligible (desk): "
              f"{PAPER_MIN_N}+ trades, average above zero, t of {PAPER_MIN_T:g} or more.")
