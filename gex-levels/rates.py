"""The one risk-free rate used by every option formula in the app (Python and browser).

Every Black-Scholes price, greek and implied vol uses RISK_FREE_RATE, so values agree to the cent between the
GEX engine, the planner, the scanner, the desk, the tracker and the browser. static/trade.js carries the same
number; tests/test_rates.py fails if they ever differ. Change it here and in static/trade.js together.
"""
RISK_FREE_RATE = 0.04      # about the 3-month T-bill yield; continuous compounding; no dividends
