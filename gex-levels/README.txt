GEX LEVELS - live dealer gamma dashboard (Schwab / thinkorswim data)
====================================================================

What it does
- Every 30 seconds it pulls the full option chain from Schwab (the same data
  thinkorswim uses), computes dealer gamma exposure (GEX) for every expiration
  you pick, and shows it in your browser at http://127.0.0.1:8050
- Chart: 1-minute candles with the top GEX levels (purple = negative gamma,
  cyan = positive gamma), Put Wall, Call Wall, yellow dashed GEX Flip, and
  PDH/PDL. The right panel shows net GEX by strike, lined up with the price axis.
  Flame icons mark strikes where today's volume is more than 2x open interest.
- Open interest comes in automatically every morning. You never type it in.
- It runs outside thinkorswim, so it does not slow your charts down.


STEP 1 - Install Python (one time)
- Install Python 3.11 or newer from python.org (Windows installer).
- On the first installer screen, tick "Add python.exe to PATH".


STEP 2 - Try the demo (no login needed)
- Unzip this folder anywhere, e.g. C:\Users\<you>\gex-levels
- Double-click  start-demo.bat
  The first run installs the packages (about a minute), then your browser opens
  with the 11/25 QQQ data.


STEP 3 - Create your Schwab developer app (one time, approval can take 1-3 days)
1. Go to developer.schwab.com and register (use your normal email).
2. Dashboard -> Apps -> Create App:
     API Product:   Market Data Production  (add Accounts and Trading too if offered)
     Callback URL:  https://127.0.0.1:8182      <- type exactly this
     App name:      anything, e.g. GEX Levels
3. Wait until the app status says "Ready For Use".
4. Open the app and copy the App Key and the Secret.


STEP 4 - Connect it
1. In this folder, copy config.example.json and rename the copy to config.json
2. Open config.json in Notepad and paste your App Key and Secret between the
   quotes. Save.
3. Double-click  start.bat
4. A Schwab login page opens. Log in with your Schwab brokerage login and approve.
5. The browser then shows a security warning for https://127.0.0.1:8182. This is
   expected (the program catches the login on your own PC). Click
   Advanced -> Continue. The window says you can close it.
6. The dashboard opens at http://127.0.0.1:8050

About once a week Schwab makes you log in again. start.bat opens the login page
for you when that happens. If the dashboard is already running when the login
expires (or Schwab ends it early, e.g. "InvalidTokenError: token_invalid"), it
opens the Schwab login page in your browser by itself: log in, approve, click
Advanced -> Continue on the 127.0.0.1 warning, and it reconnects without a
restart. About 12 hours before the 7 days are up, a banner offers "Log in now"
so it never expires in the middle of the session. If you close the login page
without finishing, use the banner's button (it won't reopen by itself for 30
minutes).

If the login page keeps coming back every few minutes:
- Fixed: after a login made through the login page (including the weekly one at
  start), the dashboard could not renew the 30-minute access key, so about every
  30 minutes every request failed with "token_invalid" and the login page came
  back. To check, open 127.0.0.1:8050/api/login: "canRenew" should be true.
- One rejected request no longer sends you to the login page: the dashboard first
  checks with one real request and only asks you to log in if Schwab really ended
  the login. Token renewals (every 30 minutes) happen one at a time, so the
  dashboard's own parts can't cancel each other's login.
- Only one program may use your Schwab app key. A second program with the same key
  and its own login (an older copy of this dashboard in another folder, a script,
  another tool) ends this login each time it logs in, and this one ends that one.
  Close or remove the other one. Two copies in the same folder share the login
  safely.
- Changing your Schwab password also ends it.


Use it on your phone (iPhone or Android)
- The dashboard keeps running on your PC; the phone opens it in its browser.
  Nothing is installed on the phone, and it stays read-only.
- At home (same Wi-Fi):
  1. Close the dashboard window, then double-click start-phone.bat instead of
     start.bat.
  2. If Windows asks about the firewall, tick "Private networks" only and
     click Allow.
  3. On the PC, click the "Phone" button at the top and scan the QR code with
     the phone's camera. That link signs the phone in (one time).
- Away from home: install Tailscale (free) on the PC and the phone and sign
  in to both with the same account. Restart start-phone.bat; the Phone
  button then shows a second QR code marked "Tailscale". It works from
  anywhere, private and encrypted, with no router changes.
- Every device other than the PC needs the access code once (8 wrong tries
  lock that device for 15 minutes). Lost a phone or shared the code? Click
  "Sign out all phones" in the Phone panel, or delete phone_access.json.
- Add it to the home screen so it opens like an app:
  iPhone: Safari > Share > Add to Home Screen (it asks for the code once).
  Android: Chrome > menu > Add to Home screen.
- Never forward the port on your router, and don't use it on public Wi-Fi
  without Tailscale.
- No window, screen off: start-background-phone.bat runs it hidden in the
  background with phone access (stop it with stop-background.bat). To have
  that start by itself with Windows, run install-autostart-phone.bat once
  instead of install-autostart.bat. In phone mode the PC is kept awake day
  and night so the phone can always reach it; the screen still turns off and
  you can lock the PC. Only the PC sleeping, shutting down or closing a laptop
  lid stops it. To keep it awake during market hours only, put
  "keep_awake": "market" in config.json. The first time, Windows may ask
  about the firewall for pythonw.exe: tick "Private networks" only, Allow.
- The phone layout: Simple mode shows the price chips, the chart and the game
  plan below it (scroll down). Tables in the Trade view scroll sideways.

NAVIGATION (the rail, Dec 2026)
A bar down the left side (along the bottom on a phone) switches between every
tool: Desk (home), Chart, Scanner, Signals, Trade, Edge and Record. The box at
its foot shows the market verdict, the number of trades and the data status
from every page (red = DELAYED or STALE; click it for the Desk). Every tool
runs on the same server numbers, so the desk, the chart, the scanner, the
signals, the Edge tracker and the track record always agree.

TRADE DESK (the home screen, added Dec 2026)
The dashboard now opens on the Trade Desk. It answers, in one screen: which way
the market leans, which 0-5 trades are worth taking, the exact contract, the
entry, stop and three targets, the size for your account, and why.
- Market verdict: CALLS, PUTS or STAND ASIDE, from the SPY/QQQ/IWM/SPX trends
  (20/50/200-day), VIX regime, breadth (sectors above their 50-day, equal-weight
  vs SPY), sector leaders, SPY dealer gamma and ES futures.
- Every signal on your watchlist goes through the same gates, in order:
  conflict -> evidence (the setup must make money after costs over 30+ trades,
  t >= 1; a setup with a losing record is never traded) -> market -> relative strength vs SPY -> entry not missed (not more than 0.6 ATR past the signal close and not
  already through the stop) ->
  contract (delta 0.60-0.80, enough days for the hold, spread <= 8%, OI >= 250,
  no expiry past an earnings date, no crossed quote, option quote not older
  than 15 minutes in market hours) -> the option itself must make money after
  the spread, decay and commissions -> reward/risk to Target 2 >= 1 ->
  portfolio (not already held, not 0.8+ correlated with a pick) -> size (one
  contract must fit your risk per trade).
  The "Why not the others" table shows where each signal stopped. When nothing
  passes it says "No trade" - that is the desk working, not broken.
- Size: Risk panel -> "Change limits". Account (blank = Schwab net liquidation
  value), risk per trade (default 1%), open-risk cap (5%), max positions (5).
  A trade whose single contract risks more than your per-trade limit is never
  shown as a pick: it is listed apart under "Passed every check but too large
  for your per-trade risk" (one per stock), so you can see it without sizing
  into it.
- Paper trading: every pick is logged at the ask and scored against what the
  stock did next (a third off at T1 and the stop to break-even, a third at T2,
  the rest at T3 or the time stop). "Download all paper trades (.csv)".
  Treat the desk as paper-only until 30 picks have closed with a positive
  average. Too-large trades are logged too (marked "too large", kind=oversize
  in the CSV) but don't count toward the 30. The same contract on the same day
  is logged once, even when two setups point to it.
- Evidence words, the same on the desk, the Edge tab and the Signals view:
  Proven = 50+ trades and the whole 95% range above zero after adjusting for
  the number of setups tested (Bonferroni); Losing = 20+ trades and the 95%
  range below zero; otherwise "positive, not proven" / "negative so far" /
  "needs more data". The desk paper-trades "positive, not proven" setups;
  only Proven ones are called proven.
- Live prices: the SPY/QQQ/IWM/SPX tiles and the VIX tile show the live Schwab
  quote and today's change; the trend words and the verdict use completed
  daily closes on purpose. Each ticket says whether its stock price is live.
  In market hours a stock with no live quote is not traded (Desk) or listed
  as skipped (Signals), because yesterday's close would hide a missed entry.
  The desk re-runs every 15 minutes while open (Re-evaluate runs it now).
- Open trades panel (top of the Desk): every open desk trade (paper, plus
  your real Schwab position on the same contract, matched by symbol, strike,
  expiration and call/put) with the live stock price, R so far, an option P/L
  estimate if sold at the bid now, days held vs the time stop, and what the
  plan says to do: hold, near stop, EXIT through the stop, target 1 (sell a
  third, stop to break-even), target 2, target 3, time stop. Stops and targets
  are on the stock price and act as soon as it trades there, like the
  backtest. Other option positions are listed under "not from the desk".
- Each ticket also shows: the same trade in shares (size from your per-trade
  risk, reward:risk after slippage), the IV rank (where today's 30-day
  at-the-money IV sits in this stock's saved chain snapshots; "building" until
  30 days are saved; a warning above 80), and the thinkorswim order written out
  step by step with the 1st-trgs-OCO bracket. The app never sends orders: type
  the steps into thinkorswim and check every field.
- Alerts (the bell on the rail turns them on/off): new desk trade, price in a
  trade's entry zone, stop / targets / time stop on open trades, and the data
  check. Raised by the server every minute in market hours even with no page
  open, shown when you next open a page; sound, and a desktop notification
  when the browser allows it.
- Data check: at 9:45 ET on market days the live-data check (the Health panel
  check) runs by itself. If it finds a problem, new picks pause for the day
  until a check passes ("Check now" on the Desk).
- Paper analytics: equity curve, drawdown, options vs the same trades in
  shares, results by setup and market verdict, and your real-fill slippage
  (your Schwab fills on desk contracts vs the ask the desk logged).
- End-of-day report: "Today's report" on the Desk; saved automatically at
  16:15 ET to history/reports/desk_<date>.html.
- When the market is closed the desk says so and shows the last session's
  trades for planning; option quotes are not age-checked out of hours.
- No picks are made when data is STALE or DELAYED, and picks are paper-only
  once the daily loss limit is hit.
- "Chart ->" closes the desk; the Desk item on the rail reopens it.
  Untick "open on start" to start on the chart instead.

Chart features
- Timeframes: 1m 5m 15m 30m 1h 4h D W M (1h/4h bars start at the 9:30 ET open,
  like thinkorswim). Your last choice is remembered.
- "Pre / post" toggle (on by default): pre-market (from 4:00 am ET / 3:00 am CT)
  and after-hours (to 8:00 pm ET / 7:00 pm CT) candles on intraday charts, in
  muted colors. 1m shows the last two dates so you see yesterday's session plus
  this morning's pre-market. 1h/4h pre-market bars stay separate from the open.
  VWAP stays the standard regular-session VWAP (from the 9:30 ET open).
- Volume bars, session VWAP (intraday), and an O/H/L/C/Vol readout at the top
  left that follows your mouse.
- "Next" chips show the nearest key level above and below price and the distance.
- Toggles: GEX levels, Walls, Flip, PDH/PDL, VWAP, Volume, Expected move,
  GEX history, GEX panel.
- Expected move: daily (white dashed) and weekly (gray dashed) bands from the
  at-the-money straddle, centered on the previous close. They are locked the
  first time the dashboard reads them each day / week (start it before the
  open for textbook bands). Saved in history\expected_moves.json.
- GEX history: the panel under the chart plots net GEX through the day (one
  point per minute while the dashboard runs) and lists wall moves and regime
  flips. Saved in the history folder, one file per symbol per day.
- Alerts (bell button): sound / toast / optional desktop pop-up when price
  crosses the flip, walls, top levels, PDH/PDL or expected-move bands, and when
  a wall moves or the gamma regime flips. Works while the page is open (it can
  be in a background tab). Each level alerts at most once every 5 minutes.


Simple mode, game plan and live setups (new)
- Two views, switch at the top left: Simple (default) and Pro. The first time
  you open the dashboard it asks which one you want. The ? button explains
  every term in plain English.
- Simple: the chart shows only the scored key levels (1-5 stars, red =
  resistance above price, green = support below, yellow dashed = GEX flip),
  plus your positions. The right panel shows today's game plan.
- Pro: every tool and setting as before. The "Plan" button shows the game
  plan in place of the GEX panel.
- Game plan (updates with every refresh):
  * Headline: what kind of day to expect (range, trend, volatile, stretched,
    at the flip) and how to trade it.
  * Bias (bullish / bearish / neutral) with the reasons: VWAP, 5-min EMA 9 vs
    21, above/below the flip, and how stretched price is in its expected move.
  * Key levels: nearby levels merged into zones and rated by GEX size, how
    many levels sit at the same price, and (after 8+ logged days) how that
    kind of level has held in your level log.
  * If / then: entry, stop, targets and reward:risk for the main scenarios.
    "Plan this" opens the Trade planner with them filled in. Scenarios with
    reward:risk under 1 are flagged instead.
  * Intraday (0-1 DTE) and swing (1-7 day) ideas. Swing ideas can open the
    Spread builder.
- Live setups (during market hours, on completed 5-minute bars only):
  bounce / rejection at a 3+ star level in positive gamma, breakout /
  breakdown through one on above-average volume, GEX flip reclaim / loss, and
  squeeze fired. Each has entry, stop, target (the next 2+ star level) and
  reward:risk (only 1.0 or better is shown). Status changes to target hit,
  stopped (if a bar touches both, it counts as stopped) or expired (90 min).
- Everything is rules-based and an estimate, not advice. Orders stay in
  thinkorswim.

Edge tracker and volatility check (Trade > Edge tab)
- Scores every setup automatically so you can see which ones have actually
  made money on your symbols:
  * Each finished day, the levels the dashboard saved that morning are
    replayed bar by bar with the same rules as the live setups (only bars
    after the levels were saved count, so nothing later in the day leaks in).
  * Setups the plan showed you live are saved with the real option quotes at
    that moment, and scored three ways in dollars: a single option at the
    money, a debit spread to the target, and a credit spread sold beyond the
    stop (bought at the ask, sold at the bid, spread paid again to close; the
    exit is estimated with the option's implied volatility; $0.65 per contract
    per leg is charged to open and again to close).
- Result rule (same as the live setup cards): target or stop, whichever a
  5-minute bar touches first (a bar touching both counts as stopped),
  otherwise closed after 90 minutes or at the end of the session.
- For each setup type: signals, win rate, average win and loss (in R, units
  of risk), expectancy (average R per signal), a 95% range (widened for the
  number of setups tested), the worst result,
  and breakdowns by gamma regime, level stars, time of day and volatility.
- Verdicts: Proven edge needs 50+ signals and the whole adjusted 95% range
  above 0; Losing needs 20+ signals and the 95% range below 0; otherwise
  positive / negative so far, or how many signals it still needs. Losing
  setups are greyed out and lose their "Plan this" button on the plan.
- GEX levels tested on your own history (Edge tab, bottom): once 30+ daily
  chain snapshots exist (history/snapshots, saved each evening), the levels
  computed from each evening's snapshot are scored on the NEXT day only:
  does positive gamma give smaller ranges than negative, do the call/put walls
  contain price more often than chance (vs the expected-move baseline), and
  does the flip separate up and down days. Until 30 days exist it shows
  "building" - it never shows a result it can't back up.
- Volatility check: implied volatility vs a forecast from the last 5, 10 and
  20 days' moves. Rich (1.25x or more): spreads usually fit better than single
  options. Cheap (0.85x or less): buying options is favored.
- Files: history/edge_<SYMBOL>_<days>d.json. It replays up to 60 saved days;
  days older than Schwab's 5-minute history are marked "no data". Days saved
  before this version only kept the main levels and are marked approximate.

Close estimate ("Close est." chip and pink/lilac dotted lines)
- For the nearest expiration (0DTE on most days), from open interest only.
- Pin: the strike with the most open interest (calls + puts) for that
  expiration inside the remaining expected move. Open interest is fixed for the
  day, so the pin is stable; hedging of that open interest (especially when
  dealers are long gamma, above the flip) tends to hold price near it late in
  the day.
- Max pain: the price where all of that expiration's options are worth the
  least in total, i.e. where option sellers keep the most premium.
  It uses every strike of that expiration (one extra Schwab request, at most
  every 30 minutes, since open interest doesn't change during the day).
- Most useful in the last 1-2 hours, when price is above the flip and the
  two agree. Below the flip, on news, or with a big trend day it can fail.
  It is an estimate, not a prediction.

Dealers: standard / flow (toolbar)
- Standard (default): the usual GEX assumption, dealers long every call and
  short every put. This is what most GEX sites show.
- Flow: an estimate of the real dealer book. While the app runs during the
  session it records bought/sold flow per contract (Trade > Flow) and saves it
  in the history folder. The next morning, when open interest updates, new
  contracts are assigned to the side that traded aggressively (customers
  buying = dealers short, customers selling = dealers long); falling open
  interest shrinks positions proportionally. Contracts with no recorded flow
  keep the standard assumption. The chip shows how much of the open interest
  is tracked; it starts at 0% and builds up each trading day the app runs.
- With "Est. today" on, today's volume is signed by today's flow.
- Trade > Flow shows the overnight open-interest change per strike next to
  the previous day's flow: which positions were really opened or closed.
- The flow stream watches the nearest 3 expirations, 16 strikes each side
  (config.json: "flow_expirations", "flow_strikes_each_side").
- GEX history and the level log always use the standard model.
- It is an estimate: only exchanges know who actually traded.

Indicators (click "Indicators" at the end of the chart toolbar)
- On the price chart: up to 4 EMAs (default 9 / 21 / 50 / 200, any length),
  Bollinger Bands (20, 2), Keltner Channels (20, 1.5 x average true range, thinkorswim defaults), VWAP +/-1 and
  +/-2 standard-deviation bands, and the opening range (5/15/30/60 min).
- Panels under the chart: RSI (14), MACD (12, 26, 9) and a TTM-style Squeeze.
  Squeeze: the strip along the bottom is red while Bollinger Bands are inside
  the Keltner Channels (volatility compressed) and turns green when it fires;
  the bars show momentum (cyan/blue above zero, yellow/red below).
- ATR shows in the price readout (typical bar size; useful for stop distance).
- Values follow your mouse in the readout and panel headers. Panels scroll and
  zoom with the main chart. Settings are remembered; "Reset to defaults" in
  the menu. Defaults: the 4 EMAs, ATR, RSI and Squeeze.
- Calculated in your browser from the candles on screen (no extra Schwab
  calls). They use thinkorswim-style math (EMA seeded with an SMA, Wilder RSI
  and ATR), so values should be very close to thinkorswim. EMAs, BB, RSI, MACD
  include pre/post bars when "Pre / post" is on (like thinkorswim with
  extended hours on); VWAP bands and opening range use the regular session.
- Long EMAs need enough bars: EMA 200 on 1m only covers the last few days.
- During live 1m streaming the indicators update at each refresh (every 30s).

Export levels (thinkorswim / TradingView)
- Click "Export levels" -> pick thinkorswim or TradingView -> Copy.
- thinkorswim: Studies -> Edit Studies -> Create -> paste -> OK.
  TradingView: Pine Editor -> New indicator -> paste -> Save -> Add to chart.
- The script has today's walls, flip, top GEX levels, expected-move bands and
  PDH/PDL as fixed numbers, so it's tiny and fast. Paste a fresh copy each
  morning (it is also saved in the exports folder).
- By default the lines only show on the symbol they were made for.


Scanner
- Click "Scanner" to rank a watchlist (edit the box, press Scan) by net GEX,
  regime, distance to flip/walls, expected move and where price sits inside
  it. Click a row to open that symbol on the chart.
- Adding symbols: type them separated by commas or spaces, paste a column
  copied from Excel straight into the box, or click "Load list (.xlsx / .csv)"
  and pick a file (Excel: the column headed Symbol or Ticker, otherwise the
  column that looks like tickers; old .xls files: save as .xlsx first).
- Data age column: how old each row's chain is. Rows whose data is DELAYED or
  STALE are shown with the age in red and are never ranked.
- Up to 200 symbols. The list is remembered, so you only load the file once.
  Each symbol is a full option chain from Schwab (limit: about 120 requests a
  minute), so the first scan of a big list takes a couple of minutes and big
  lists refresh less often: every 1 min up to 40 symbols, 3 min up to 100,
  5 min above that. The chart and Trade views are never slowed by the scan.
- Lists over 40 symbols use the selected "Next N days" window for the Event
  and EM columns (one request per symbol) instead of the 45-day look.
- Uses the "Next N days" setting from the header.
- Columns (the "ⓘ How it's calculated" button lists every formula):
    Net GEX $/1%: estimated dealer hedging per 1% move, $ millions. It already
      is "GEX per 1% move"; nothing else is scaled on top of it.
    % of daily $ vol: Net GEX / 20-session average daily dollar volume x 100.
      The cross-symbol comparison (ETFs and stocks in the same units).
      Indexes (SPX, NDX, RUT, XSP, VIX) have no share volume: n/a.
      Market cap / float (Schwab fundamentals; ETFs: shares x price ~ AUM)
      is in the Net GEX tooltip as basis points of cap.
    vs own history: percentile vs the last 20 / 60 sessions THIS APP recorded
      ("building n/20" until then; Schwab has no past open interest).
    Δ since last session: change in Net GEX in two parts that add up:
      "price" = today's positions re-priced from the last session's price;
      "other" = everything else combined: new open interest, expired
      contracts, time decay and IV changes. "Other" is NOT new dealer
      positioning by itself; the data can't separate those effects.
    0-2 DTE: share of gamma expiring within 2 days (of the next 35 days).
      ⌛ on a wall: most of it expires in the first expiration.
    📌 pin: big positive-gamma strike next to price, mostly expiring today or
      tomorrow. A tendency, not a target.
    ⇄ regime change: confirmed when a completed 5-minute bar closes beyond the
      flip by the Flip buffer (default 0.25%). One alert per change, no repeat
      within 30 minutes; works while the Scanner is open in market hours.
- Points column / Top 10: unvalidated ranking points 0-100, NOT a
  probability of winning and not backtested. Every name shows each factor's
  points (size vs $ volume 25, distance to flip/walls 25, unusual vs own
  history 15, change since last session 10, Net GEX $ 5, recent regime switch
  10, pin 5, 0-2 DTE 5, fair liquidity -5); the total is their sum. Thin
  options are left out of the Top 10. Events/earnings play no part in it.
- Rank by: Top opportunities (ranking points), Net GEX in $,
  vs daily $ volume, strongest positive / negative, largest change, vs
  market cap. Column headers still sort too.
- The first scan of a big list also loads 20 days of volume per symbol (kept
  on disk, shared with Opportunities), so it takes a few minutes the first time.


Trade view (click "Trade")
Order entry stays in thinkorswim: every contract has a "Copy .QQQ261127C640"
button. Paste that symbol into Active Trader / the Trade tab and place the
order yourself.
- Cards at the top: gamma regime, next level above/below, 0DTE time decay
  ($ per hour for the at-the-money straddle and call, time to expiry), and how
  much of today's expected move is already used.
- (1) Trade planner: pick Long call or Long put. Target and stop default to the
  next GEX level in each direction (change them or type your own), pick how
  soon you expect the move. Every candidate contract shows bid/ask, spread,
  delta, IV, open interest, cost, estimated P/L at target and at stop,
  % return, reward:risk and breakeven. "Liquid only" hides wide/thin ones.
- (2) Spread builder: bull call / bear put debit spreads toward the next
  levels, bull put / bear call credit spreads sold beyond both the wall and
  the expected move to that expiration (its at-the-money straddle, measured
  from the current price), and an iron condor between them. Shows debit/credit
  (mid and natural), max profit/loss, breakevens, rough probability of profit,
  a payoff chart with the GEX levels, and the matching thinkorswim order text.
  "Fits regime" marks debit spreads in negative gamma and credit spreads in
  positive gamma.
- (3) Option chain: calls and puts around the money for any expiration,
  strikes colored by net GEX with CW/PW/FLIP/LVL tags, thin contracts faded
  (or hidden). Click any price to copy that contract's thinkorswim symbol.
- P/L numbers are estimates (Black-Scholes with each contract's IV, buying at
  the ask, selling at the bid, $0.65 per contract each way). Planning aid
  only, not financial advice.


Live streaming, positions and flow (needs "Accounts and Trading Production")
- After adding that product to your Schwab app, log in once more so the new
  permission is included: close the black window, delete schwab_token.json in
  this folder, run start.bat and log in.
- Streaming is ON by default (set "streaming": false in config.json to turn
  it off). "LIVE" at the top right means it's working.
- Everything here is read-only: the program never places, changes or
  cancels orders. The positions tab, the journal and the risk guard need this
  product too.


Trade view tabs added
- (4) My positions: account value, day P/L, risk per underlying (delta in
  shares and dollars, gamma, theta per day, vega), each position with P/L,
  greeks, DTE and breakeven. Your strikes and breakevens are also drawn on the
  chart (toggle "My positions"). Account numbers show only the last 4 digits.
- (5) Flow: estimated premium bought vs sold by strike (calls bought + puts
  sold = bullish, puts bought + calls sold = bearish) and a list of large
  trades, from Schwab's live option quotes for the nearest 3 expirations,
  +/-16 strikes (config.json: "flow_expirations", "flow_strikes_each_side"). Estimate: trades at/near the ask count as bought, at/near the
  bid as sold. It only covers what the dashboard saw since it started.
- (6) Level log: each morning's first levels are saved, then checked against
  5-minute bars: touched or not, held or broke, and the bounce within 30
  minutes. Stats show hold rates per level type. Builds up day by day.


Signals (formerly "Opportunities"; the Signals item on the rail)
- Scans your watchlist and lists the strongest option trades, ranked, each as:
  SYMBOL - BUY CALL/PUT - strike - expiration - entry - targets 1 / 2 - stop -
  estimated win probability - day trade or swing.
- Your watchlist: "Load watchlist" takes the thinkorswim export (.csv) or an
  Excel file (.xlsx). Or: in thinkorswim, open the watchlist's menu -> Export to file,
  and save the .csv into this folder with "watchlist" in its name (e.g. the
  default 2026-11-29-watchlist.csv). The newest such file is used; export again
  any time and it's picked up on the next scan. (Or set "watchlist_file" in
  config.json.) Schwab's API can't read thinkorswim watchlists directly.
- Day-trade track record: built by this app from how price reacted at the GEX
  levels on the days it ran (past option data can't be downloaded), so it is
  empty on day one and grows every session for the liquid names the day scan
  watches (no need to open anything). Until a setup has enough history, day
  trades that pass the market-odds and option-value checks are listed under
  "Untested day trades" (marked UNTESTED, no alerts); untick "untested day
  trades" to hide them. Swing trades are backtested on 5 years of daily bars,
  so they work from day one.
- When nothing qualifies, the box under Top trades says which filters are
  blocking how many candidates. Lowering the probability only helps when
  "market odds" or "track record" is the reason.
- Swing trades (2-10 days): five setups on the last completed daily bar, each
  backtested on that stock's own ~5 years of daily bars with the same rules:
    Pullback to the 20-day EMA in a trend, Breakout of the 20-day range on 1.5x
    volume, Mean reversion (2-day RSI under 10 above the 200-day / over 90 below
    it), Bollinger band re-entry, and Squeeze release. Calls and puts.
  Entry = next open; stop and targets in ATRs (average daily range); stop is
  checked first inside a bar; gaps fill at the open; time exit after the
  holding period. A "win" = exiting at +0.3R or better.
- Today's top movers (on by default, "+ today's top movers"): the day's top 10
  gainers, losers and volume leaders of the S&P 500 and the Nasdaq Composite
  (Schwab movers) are scanned too, up to 30 that aren't on your watchlist. They
  are collected during the session and kept for the after-close scan (when
  today's bar is complete). Trades on them are tagged "today's top gainer...".
- Day trades: the dashboard's live GEX setups (bounce/rejection, breakout,
  flip, squeeze) on the liquid names of your watchlist (up to 15: SPY, QQQ,
  IWM, NVDA, TSLA, AAPL, AMD, META, MSFT, AMZN, GOOGL, AVGO, PLTR, MU, ...),
  every 5 minutes during the session. Their track record comes from the Edge
  tracker and builds up from the days the dashboard runs.
- Contract: swing = expiration ~30 days out (14-50), delta ~0.65; day trade =
  0-1 days, delta ~0.55. Only liquid contracts (open interest, spread at most
  ~8% of the price, premium $0.30+). Entry = the mid price (the limit to work);
  the option EV check assumes the worse fill (ask in, bid out, commissions).
  Stop and targets =
  the option re-priced (Black-Scholes, its own IV) at the stock's stop and
  targets after the time it typically takes to get there, so time decay is in.
- Estimated win probability = the LOWER of (1) the setup's track record on that
  stock and (2) the market odds: the chance, from the option's implied
  volatility, that the stock reaches Target 2 before the stop.
- Filters (top of the view): minimum win probability (default 60%), minimum
  past trades (20), minimum average result (+0.05R). Trades below them are
  listed under "Watching" with the reason. You can set 80%, but expect very
  few trades: buying calls/puts rarely wins that often, and the scanner won't
  inflate the numbers. Ranked by expected profit per $1 risked on the option,
  scaled by how much history backs it, with small bonuses for trading with the
  market (SPY trend), options flow agreeing and high volume.
- Warnings: against the market trend, and an event (earnings/news) priced into
  the option before expiration (those don't qualify).
- Schedule: at start-up, 9:45 am ET, hourly during the session, after the
  close (16:10 ET); day trades every 5 minutes in the session. "Scan now" any
  time. The first scan of the day downloads daily history for every symbol
  (about 2 minutes for ~200 symbols); later scans reuse it.
- Alerts: a sound and a pop-up on the page when a new trade qualifies (once per
  trade), and optionally a Windows notification ("Enable desktop alerts").
  They work while the dashboard page is open, even in a background tab.
- The scanner keeps its own record: every qualifying swing pick is saved and
  scored after its holding period (history\opps_log.json).
- It never places orders. Estimates, not guarantees.

Futures levels ("Futures" button, Pro mode)
- Today's GEX levels in futures prices: SPX and SPY levels on /ES, NDX and QQQ levels
  on /NQ. The same prices work on /MES and /MNQ (same index, smaller contract).
- Index options (SPX, NDX) are converted with the basis (futures price minus index
  price, in points); ETF options (SPY, QQQ) with the ratio (futures / ETF). Rounded
  to the 0.25 tick.
- The cash index is only priced during regular hours, so the offset is measured then
  and saved (history\futures_offsets.json). Pre-market and overnight the last saved
  offset is used and its time is shown; the very first time, before any regular
  session has been seen, the live offset is used and marked approximate.
- "Copy thinkorswim" / "Copy TradingView" give a level script for the futures chart.
- Needs futures quotes on your Schwab account (if thinkorswim shows /ES prices, it works).

Daily risk guard (the "Risk" chip in the header)
- Click it to turn it on and set a maximum daily loss ($), a maximum number of trades
  per day, and when to warn (default 80% of a limit).
- Day P/L = your accounts' net liquidation value now minus at the start of the day,
  so trades you already closed count. Deposits/withdrawals made today also move it.
- Trades are counted from the journal (each new opening order = one trade).
- Amber near a limit, red with a banner and a sound when one is hit. It only warns:
  it never places, changes or blocks orders. Settings: history\risk.json.

Trade journal (Trade > (8) Journal)
- Reads your filled trades from Schwab (read-only, the last 60 days the first time,
  then new ones at most once a minute) and pairs them into round trips per contract,
  first-in-first-out. P/L includes commissions and fees.
- For each trade, the conditions at entry: gamma regime and distance to the flip and
  walls (from the GEX history the dashboard saved that minute), the dashboard setup
  that fired just before it in the same direction, and IV rich / cheap.
  These only exist for times the dashboard was running.
- Rule checks: no setup, bought options while IV was rich, sold while cheap,
  breakout trades in positive gamma, fades in negative gamma, opened after the daily
  loss limit or over the trade limit, 0DTE opened in the last 30 minutes.
- Stats: P/L, win rate and per-trade result overall, when you followed your rules vs
  broke one, and by regime, flip side, setup, time of day, IV, position type and
  underlying. Type a note on any trade (saved in history\journal_notes.json).
- Fills are saved in history\journal_fills.json, so the context is kept for good.

Dealer greeks (Trade > (9) Dealer greeks)
- Charm: the dealers' hedge buying/selling from time passing alone (price and IV
  unchanged), until today's close (or the next close after hours). Biggest on
  expiration day. 0DTE is measured to 30 minutes before the close.
- Vanna: the dealers' hedge buying/selling if implied volatility falls 1 point
  (reverse the sign for a 1-point rise). Explains "vanna rallies" after events.
- Gamma roll-off: how much of the gamma expires with the nearest expiration, by
  Friday, and by the next monthly / quarterly OPEX, plus where the call wall, put wall
  and flip would be once the nearest expiration is gone.
- By expiration and by strike. Same dealer model and expirations window as the chart.
  $ millions, + = dealers buy. Black-Scholes with each contract's IV.

IV skew (Trade > (10) IV skew)
- Skew: 25-delta put IV minus 25-delta call IV for the expiration nearest 30 days.
- At-the-money IV and the expected move per expiration; term structure shape
  (normal / flat / inverted).
- Charts: the IV smile (nearest and ~30-day expirations) and the term structure.
- One reading is saved each trading day after 10:00 ET (history\iv_history.json);
  after 5+ days the cards say how today compares with them.


Run in the background (starts with Windows, restarts itself)
- One time: run start.bat once and log in to Schwab, close it, then run
  install-autostart.bat. From then on the dashboard starts hidden every time
  you log in to Windows. Open it with open-dashboard.bat or a bookmark to
  http://127.0.0.1:8050 (closing the browser tab doesn't stop it).
- A watchdog (supervisor.py) restarts it within a minute if it crashes, and
  if it stops answering for 3 minutes. It won't start a second copy: running
  start.bat while the background copy runs just opens the page.
- stop-background.bat stops it cleanly (the watchdog exits too).
  start-background.bat starts it again without logging off.
  remove-autostart.bat undoes all of this.
- With phone access: install-autostart-phone.bat / start-background-phone.bat
  (see "Use it on your phone").
- Keep awake: during US market hours on trading days it asks Windows not to
  sleep (the screen can still turn off); with phone access, all the time. It can't stop you putting the PC to
  sleep or closing a laptop lid. Turn off with "keep_awake": false in
  config.json. If the PC is off, nothing runs.
- Schwab login: every 7 days Schwab needs a fresh login. The Health chip
  warns a day ahead; the login page opens in your browser by itself.

Health (the "Health" chip next to Risk)
- Green = all fine. Amber / red = something needs a look; a red problem also
  shows a banner. Click it for: Schwab connection, login expiry, live stream,
  Opportunities scans, chain snapshots (flags a missed day), backups, disk
  space, restarts in the last 24 h, keep-awake, errors in the log.
- Logs: logs/app-YYYY-MM-DD.log, everything the app prints, 30 days kept.
- "Check live data" (in the Health panel): pulls real data for SPY, QQQ, IWM,
  SPX and three stocks from your Scanner list, and checks every field the math
  relies on: price present and fresh, expirations, implied vol present and in
  the right units (compared with vol worked out from the option's own price),
  gamma present and in the right units (compared with Black-Scholes), open
  interest, bid/ask quotes, delta signs, the GEX result, daily and 5-minute
  bars, market-cap units, login and stream. Takes about 30 seconds; best run
  during market hours. "Copy report" gives a text version with no account
  numbers, positions or keys, safe to share for help.

Missing implied volatility (e.g. index options at some times of day)
- If Schwab sends no IV for some contracts, the app works it out from each
  option's bid/ask price (out-of-the-money options; the far wings follow a
  smile fitted to the real points). Tested to reproduce the gamma profile within
  about 1.5% on a realistic chain.
- If there's no IV and no prices to work from, the flip, ATM IV, term structure
  and model expected moves are shown as unavailable with a warning, never
  guessed; walls still use Schwab's gamma. Such symbols are left out of the
  Scanner's Top 10.

Backups
- Every evening after the snapshots (and whenever the last one is over 30 h
  old) it zips the app's records - signals, GEX history, journal, level log,
  regime state, settings, watchlist - into <backup folder>/daily (30 kept)
  and copies new chain snapshots into <backup folder>/chains.
- Default folder: backups\ inside the app folder. Better: another drive or a
  synced folder, e.g. in config.json:  "backup_dir": "C:\\Users\\you\\OneDrive\\gex-backup"
- config.json and schwab_token.json are NOT backed up (they hold your keys).
  "Back up now" in the Health panel runs one at once.
- To restore: unzip a daily zip into the app folder (it holds the history
  folder), and copy the chains folder back into history\chains.

Daily option-chain snapshots (your own options history)
- 15 minutes after each close (also on half days) it saves the full option
  chain - every contract to 60 days out: open interest, volume, bid/ask, IV,
  greeks - for SPY, QQQ, IWM, SPX, your Scanner list, your Opportunities
  watchlist and whatever you hold (up to 250 symbols), in
  history\chains\<SYMBOL>\<date>.json.gz (about 20-30 bytes per contract;
  roughly 5-10 MB a day for 200 symbols).
- Schwab has no past chains or open interest, so a day the app wasn't
  running after the close can't be filled in later (Health flags it).
- Open interest in a snapshot is what Schwab showed that day (the previous
  close's, updated each morning); prices and IV are from after the close.
- Used now to price option exits in the Track record; the data is there for
  backtesting GEX setups later.

Track record (the Record item on the rail)
- Every signal is recorded the moment it appears in market hours, with the
  price and option quote then, and scored after the session it depends on:
    Scanner Top 10: did price reach the nearest level (within 0.05%) by the end
      of the next session, and did it hold (no 5-minute close over 0.10%
      through it)? Split by ranking points (0-39 / 40-59 / 60+), by level type,
      and next-day range vs the expected move for positive vs negative gamma.
      This is the test of whether the ranking points mean anything.
    Regime switches: did the new regime last to the close; range after it.
    Pins: closed within 0.20% of the strike on expiration?
    Signals trades (incl. untested day trades): R on the stock (swing:
      the backtest's own rules; day: half at T1, rest at T2, stop or close)
      and an estimated option return (entry at the ask shown; exit at that
      day's snapshot when the exit is at a close, else Black-Scholes at the
      signal's IV, marked "model").
- Rates come with a 95% range; under 30 cases they're marked "too few to
  judge". Give it weeks. "Download CSV" exports every signal for Excel.
- Scoring runs every 30 minutes and after the close (or "Score finished
  signals now"). Off in demo mode.

Portfolio risk (Trade view, tab 11)
- All accounts together: beta-weighted delta (in SPY shares), gamma ($ change
  in delta per 1% move), theta per day, vega per vol point.
- Stress test: P/L for SPY -10% to +10% x implied vol -10 to +10 points, now
  or one day later. Each option is re-priced with Black-Scholes; shares move
  1:1. "SPY move x beta" uses each stock's 60-day beta vs SPY (1.0 when there
  isn't enough history - marked *); "same %" moves everything the same.
- Limits (warnings only, nothing is blocked): worst stress-test loss,
  beta-weighted delta, share of the worst loss in one name, short gamma.
  When on, they also show on the Risk chip.
- Missing data is listed under "Data notes" (an option without IV gets 30%
  and is named; a position without a price is left out and named).


Events and IV
- Event detection: if one expiration's IV implies a much bigger move than the
  others (earnings, CPI, FOMC...), a "Event priced" chip shows the implied
  move and dates. Also in the Scanner (Event column) and Trade view.
- Trade planner "IV at exit": Same as now / After event (IV crush) / 20%
  lower / 20% higher. "After event" uses the IV the options imply once the
  event has passed.
- "Est. today" toggle (chart toolbar): also counts half of today's option
  volume as new positions, since open interest only updates overnight. An
  estimate; the history panel and level log always use plain open interest.


Daily use
- Double-click start.bat and leave the black window open while you trade.
- Buttons: QQQ, SPY, SPX, IWM, or type any symbol and press Enter.
- "Next expiration / 7 / 30 / 60 days" picks which expirations count.
  Bullflow-style totals: use 30 days. Pure intraday 0DTE read: Next expiration.
  Next expiration is exactly one expiration: today's during the day, the next one after
  today's close (Monday's on a weekend). The bar panel and the heatmap TOTAL column always
  add up every expiration in the window you picked.
- To stop: close the black window (or press Ctrl+C in it).


Keep private
- config.json and schwab_token.json give access to your Schwab account data.
  Don't share or upload them.


Good to know
- Half days / holidays: the Trade view reads today's real closing time from
  Schwab (e.g. 1:00 pm ET the day after Thanksgiving) for "reach target by
  the close" and the decay clock.
- SPX/NDX/RUT request more strikes (their strikes are 5-25 points apart) so
  the levels cover about +/-6% like QQQ.
- If Schwab refuses a long price history (e.g. 4h), the dashboard retries
  with less history; if price history fails completely, the GEX levels still
  show with a notice at the top.
- Adjusted (non-standard) option contracts are left out of the GEX.


How the numbers are calculated
- GEX per contract = open interest x 100 x gamma x price^2 x 1% (in $ millions).
  Calls count as positive and puts as negative (dealers long calls, short puts).
- Gamma uses each contract's own implied volatility from Schwab.
- One risk-free rate (4%, rates.py) is used by every Black-Scholes calculation:
  GEX gamma, implied vol, the desk, the planner (static/trade.js), the Edge
  tracker, the track record and portfolio stress tests. tools/validate_live.py
  compares it with the rate Schwab reports in the chain.
- The flip is where total GEX crosses zero when the price is moved up and down
  across +/-6%. If it's outside that range, the page says so.
- Open interest updates once a day before the open. Volume during the day is
  new positioning that open interest doesn't show until the next morning.
- Estimates only. Not financial advice.


Files
  server.py            web server + Schwab connection
  gex.py               GEX math
  candles.py           price history for every timeframe
  history.py           intraday GEX history + expected-move locks
  export.py            thinkorswim / TradingView level scripts
  trade.py             option-chain data for the Trade view
  accounts.py          read-only positions, P/L and greeks
  flow.py              option-flow estimate from the live quote stream
  dealer.py            flow-adjusted dealer positioning (Dealers: flow)
  levellog.py          daily level hold/break log
  plan.py              game plan, key-level stars and live setups
  edge.py              edge tracker and volatility check
  phone.py             phone access (start-phone.bat)
  futures.py           GEX levels in /ES and /NQ prices
  journal.py           trade journal from your Schwab fills
  risk.py              daily risk guard
  static/extras.js     Futures, risk chip, Journal / Dealer greeks / IV skew tabs
  rates.py             the one risk-free rate
  evidence.py          the evidence rule (proven / losing / needs data)
  gexbt.py             GEX levels tested on your saved chain snapshots
  desk.py              the Trade Desk (verdict, gates, contracts, sizing, paper)
  manage.py            open-trade management, share version, orders, IV rank,
                       alerts, paper analytics, end-of-day report
  static/desk.js       Trade Desk page
  static/shell.js      the navigation rail
  opps.py              Signals scanner (setups, backtests, contracts, odds)
  static/opps.js       Signals view and new-trade alerts
  static/trade.js      Trade view (planner, spreads, chain, decay)
  static/plan.js, edge.js, indicators.js, phone.js   other parts of the page
  scanplus.py          Scanner: size vs volume, history, concentration, pins, ranking
  snapshots.py         daily option-chain snapshots
  tracker.py           signal tracking and scoring (Track record)
  portfolio.py         portfolio stress tests and limits
  ops.py               logs, keep-awake, backups
  selfcheck.py         "Check live data" (Health panel)
  tokenguard.py        Schwab login: one-at-a-time renewals, login check
  supervisor.py        background watchdog
  static/pro.js        Track record view, Portfolio risk tab, Health chip
  install-autostart.bat / remove-autostart.bat   start with Windows (or not)
  install-autostart-phone.bat                     same, with phone access
  start-background.bat / stop-background.bat / open-dashboard.bat
  start-background-phone.bat                      background with phone access
  logs\               log files (created automatically)
  backups\            default backup folder (created automatically)
  exports\             saved level scripts (created automatically)
  history\             saved history (created automatically)
  stocks.py            the Stocks desk: setups, technicals, structure, gates, sizing,
                       paper book, watchlist, alerts (pure logic)
  stocks_api.py        Stocks desk endpoints and background refresh
  static/stocks.js     Stocks desk page (its own rail button)
  stocks_backtest.json the Stocks desk's long-run evidence (from research/backtest_stocks.py)
  stocks_sp500.csv     S&P 500 members and sectors (optional S&P 500 scan)
  history\stocks\      your Stocks settings, watchlist, positions, paper picks, alerts
  static/index.html    the page
  demo_chain.json      sample data for start-demo.bat
  start.bat            run live
  start-demo.bat       run with sample data

TESTING AND DATA CHECKS (added by the audit, Dec 2026)
- Data-status chip next to "updated": LIVE / DELAYED / STALE / MARKET CLOSED /
  DEMO. When Schwab marks data delayed, or the quote is more than 5 minutes
  old during the session, a warning banner shows and NO live setups are
  generated. If Schwab can't be reached, the last good levels are shown for
  up to 10 minutes, marked STALE; after that the error is shown instead.
- python tools/validate_live.py      live Schwab data check on your PC (read
  only): quotes vs chain, crossed quotes, IV and gamma vs Black-Scholes,
  put-call parity, bar sanity, previous close, freshness between polls,
  latency, login age. Add --yahoo to cross-check closes against Yahoo.
  Writes tools/validation/live_<date>.txt (no account data; safe to share).
- python -m pytest tests            the regression suite (needs
  requirements-dev.txt). Uses recorded historical data in tests/data and a
  scripted Schwab stand-in (tests/mock_schwab.py) - no login needed.
- node tests/ui/clickthrough.js http://127.0.0.1:8050 ui_out
  clicks every control of the running demo and records console errors.
- node tests/ui/desk_flow.js http://127.0.0.1:8050 ui_out
  checks the Trade Desk flow (verdict, tickets, risk form, close/reopen).
- tests/test_live_data.py moves the scripted market from 500 to 510 and checks
  every live page (chart, Trade, Scanner, plan, futures, IV, Desk tiles) shows
  the new price once its cache expires.
- node tests/ui/rail.js http://127.0.0.1:8050 ui_out
  opens every rail item on a desktop and a phone screen and checks each page
  opens, one overlay at a time, the verdict box fills, no errors.
- research/backtest_desk.py         walk-forward test of the desk's gates
  (results in research/results/desk_backtest.json).
- research/backtest_swing.py, research/backtest_intraday_proxy.py
  historical backtests; results in research/results/.


STOCKS DESK (added Dec 2026) - a second desk for shares, separate from options
- Open it from the "Stocks" button on the left rail. The options pages, their
  files and their settings are not changed by it. Its files live only in
  history\stocks\ (settings, watchlist, positions, paper picks, alerts). If
  stocks_api.py is ever missing or broken, the options dashboard still starts.
- Tabs: Picks (up to 5 trade tickets: buy/sell, entry zone, stop, Target 1/2/3,
  reward/risk after costs, confidence, share size), Scanner (every stock ranked
  by technical strength, with trend, RSI, MACD, VWAP, moving averages, relative
  volume, momentum, support/resistance, zones, institutional read), Watchlist
  (live prices, % change, signals, price/volume/setup alerts), Positions
  (positions you track here + every paper pick, with stop/target status and
  what to do next), Record & backtest (paper record, calibration, 5-year
  backtest by setup and by period). Click any stock for its chart and full read.
- Picks are only CONFIRMED when the setup fired on a completed daily bar, its
  long-run evidence is tradeable (30+ trades, positive after costs, t >= 1),
  and every gate passes (market, entry distance, reward/risk, events, risk
  limits). Setups still building evidence, forming on today's live bar, or on
  5-minute bars (VWAP reclaim, opening-range breakout) are shown as
  DEVELOPING and are never sized. Setups with a losing record are greyed out.
- No recommendation is made on incomplete data: a quote that is missing,
  delayed, or older than 5 minutes in the session, history that is short or
  ends on the wrong day, stale/delayed market data, or a failed 9:45
  "Check live data" all block picks, with the reason shown.
- Exit rule (Risk settings): "single" (default; whole position exits at the
  stop, Target 2 or the time stop) or "thirds" (a third at each target). The
  5-year backtest found single about 0.02R per trade better; both are shown.
- "Institutional activity" is estimated from daily price and volume (Schwab's
  API has no dark-pool or trade-by-trade data) and is labelled that way.
- Refresh: every 60 s in the session (quotes every 15 s on the watchlist),
  every 15 min when the market is closed. Stock requests share the server's
  Schwab request budget with the options pages.
- python research/backtest_stocks.py   rebuilds stocks_backtest.json
- python -m pytest tests/test_stocks.py tests/test_stocks_api.py   stock tests
- node tests/ui/stocks_flow.js http://127.0.0.1:8050 ui_out   Stocks page
  click-through (adds a watchlist symbol and a position: use the demo).
- python tools/options_regression.py capture <app folder> out.json --port N
  python tools/options_regression.py compare a.json b.json
  captures 26 options endpoints in demo mode and compares two builds.
- Paper picks and positions are records only. Nothing is ever sent to Schwab.


DEALER POSITIONING (added Dec 2026) - estimated, never confirmed holdings
The 🏦 Dealer button on the rail opens an ESTIMATE of how dealers (market
makers) are positioned in a symbol's options. Nobody outside the exchanges can
see what dealers actually hold, so every number carries a badge:
  DATA   what Schwab reported (price, open interest, volume, bid/ask, IV)
  CALC   arithmetic on that data, no assumption about who holds what
         (put/call ratios, largest open-interest strikes, overnight OI change)
  MODEL  needs a guess about the dealer's side of the trade: dealer gamma,
         delta, vanna and charm exposure, flip, walls, hedging pressure, and
         which side the customer was on
Tabs:
- Overview: confidence score, estimated dealer gamma (long/short), net GEX
  and net dealer delta (DEX), gamma flip, call/put walls (next to the
  largest open-interest strikes), vanna, charm, a plain-English summary and
  the gamma / dealer-delta curve vs price.
- Hedging pressure: what dealers may need to buy or sell if price moves
  -2% ... +2% ($, shares, % of the 20-day average volume, and whether it
  amplifies or damps the move); charm into the close and over a day; vanna
  for IV -1 / +1 point; all of it per expiration.
- By strike: dealer GEX by strike, plus a table of OI, volume, GEX, delta,
  vanna, charm and today's customer net flow per strike (⬇ CSV downloads it).
- 0DTE & intraday: today's expiration (or the next one if none expires today)
  on its own: share of gamma, flip, walls, volume vs open interest; and how
  net GEX, 0DTE GEX, the flip and the walls changed since the first snapshot
  and over the last 30 minutes.
- Flow & OI change: today's option trades classified bought / sold from the
  bid/ask, the customer net delta and what it did to the dealer book; the
  overnight change in open interest and who most likely opened it.
- Confidence & method: the Dealer Positioning Confidence Score (0-100) and its
  8 parts, the three dealer books side by side (standard OI-only assumption,
  flow-adjusted history, flow-adjusted + today's flow), the market data used
  and every assumption.
How the estimate is built:
- Start: dealers long every call and short every put in open interest (the
  industry's standard GEX assumption).
- Each overnight open-interest update, the new contracts are split into
  customer-long / customer-short using the previous day's classified flow
  (this history builds up each day the app runs with live streaming).
- During the day, today's classified flow is applied on top: whether a trade
  opened or closed a position, the dealer's position moves by minus the
  customer's net buying (if a dealer took the trade).
- Greeks are Black-Scholes at each contract's cleaned IV; price scenarios keep
  each contract's IV (sticky strike).
The confidence score rates the DATA behind the estimate (fresh quotes, real
IV, chain coverage, days of tracked history, how much of today's volume was
classified and how cleanly, whether OI is today's, whether the models agree),
not the market's direction. Stale or delayed quotes cap it at 40, missing IV
at 25, little classified flow at 50 / 65.
Snapshots: every 5 minutes in market hours for SPY and QQQ, and for any symbol
open on the Dealer page in the last 2 hours, saved in
history/positioning/<SYMBOL>_<date>_<days>d.jsonl.
config.json (optional):
  "dealer_symbols": ["SPY", "QQQ"]   symbols recorded in the background
  "dealer_participation": 1.0        share of customer volume assumed to be
                                     taken by dealers (1.0 = all, the same
                                     assumption standard GEX makes)
  "dealer_record": true              false turns the background recorder off
The option-flow stream now covers the chart's symbol and the Dealer page's
symbol (the 2 most recently viewed; about 200 contracts each).
Checks:
- python -m pytest tests/test_positioning.py tests/test_positioning_api.py
- node tests/ui/dealer_flow.js http://127.0.0.1:8050 ui_out
- python tools/validate_live.py --stream 120   adds the dealer-model checks on
  the live chain and listens to the live stream for 120 s (price ticks, option
  quote fields, volume, how much flow could be classified). Run it during
  market hours.
