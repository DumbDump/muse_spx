#!/usr/bin/env python3
#!/usr/bin/env python3
"""SPX trend vertical-spread LIVE trader, 1DTE only by default, for Railway.

Copy of the 1DTE SPX Trend paper worker (spx_trend_paper_dte_trader.py)
adapted to LIVE trading Dec 29, 2026, user-approved. Same rules as paper
1DTE unless listed below. THIS TRADES REAL MONEY when ENABLE_TRADING=1.

- Tradier LIVE host only (api.tradier.com). The host is hardcoded
  and there is no host env override. TRADIER_API_KEY must be a LIVE key
  (same env var name as spx_trend_live_trader.py).
- DTE BUCKETS: three independent buckets, 1 DTE, 2 DTE and 3 DTE, each
  toggled by env: ENABLE_1DTE, ENABLE_2DTE, ENABLE_3DTE (each "1" =
  on; DEFAULTS: 1DTE on, 2DTE/3DTE off). A bucket that is off
  places no entries. Toggles are read at startup, so flipping one is a
  Railway variable change + single-service redeploy.
- EXPIRY SELECTION: on each entry day, bucket n targets the NEXT
  Tradier expiration on or after n calendar days out. If that day has
  no SPX expiry (weekend/holiday), the bucket rolls forward to the
  next listed expiry — e.g. Wed Dec 23, 2026: 1 DTE = Thu Dec 24,
  2 DTE and 3 DTE both = Mon Dec 28 (Dec 25 holiday + weekend);
  Friday: all three buckets = Monday. Buckets may therefore resolve
  to the same expiry, but see one-position-per-expiry below. A
  bucket skips only when no listed expiry exists on or after its
  target day.
- ONE POSITION PER EXPIRY (and per bucket): each enabled bucket
  holds at most one open spread, and each ACTUAL expiry carries at
  most one of this worker's spreads. When buckets roll forward to
  a shared expiry, the lowest-numbered bucket wins it; the others
  skip entry while that expiry is claimed by an open position, a
  working entry, an entry placed earlier in the same poll, or an
  existing filled tagged position (restart). On normal days the
  buckets sit on distinct expiries, so up to 3 spreads can be open
  at once. After the shared-expiry position closes, a bucket may
  enter that expiry again — still one at a time.
  Positions are held overnight. The hard exit is 12:57 p.m. PT on the
  bucket's EXPIRY day only (not on entry day); a spread still listed
  after its expiry day is hard-exited on the next poll.
- DAILY CAP: at most MAX_ROUND_TRIPS_PER_DAY completed round-trips per
  calendar day PER BUCKET (env, default 4 each, so up to 12/day with
  all three buckets enabled). Counted in memory from this worker's
  own spreads only, reset at midnight PT and on restart (guardrail,
  not a compliance control, as in live). When a bucket reaches its
  cap, that bucket's working entry orders are cancelled and it places
  no new entries that day; other buckets are unaffected and open
  positions keep being managed.

Strategy rules (identical to live):
- Direction from the 9/21 EMA crossover on BOTH 15-min and 5-min SPX
  bars; both must agree. Bullish -> bull put, bearish -> bear call.
- $5-wide spreads, short leg ~0.5% OTM snapped to nearest $5 strike,
  toward-money credit search to a $1.00 minimum credit (up to 4 steps,
  never ITM short), mid above $2.50 rejected, $0.70 cancel rule on a
  working entry whose spread mid falls below $0.70.
- Entry window 7:00 a.m.-12:00 p.m. PT, weekdays only. 1 contract
  per entry order (ENTRY_CONTRACTS; CONTRACTS env is log-only, as in
  live). Primary limit at the mid (nickel-rounded, $1.00 floor).
- Leg-collision avoidance vs every held SPXW strike in the live
  account (expiry-blind, as in live): shift away up to 3 steps, else
  skip. This includes the other buckets' and other workers' strikes,
  so buckets can block/shift each other exactly like a manual spread
  blocks the live worker.
- $4.90 stretch order per bucket, same rules as live: placed only
  after that bucket's primary fills, never after 12:00 p.m. PT, day
  order, cancelled when the bucket's position closes or the window
  ends. Both-filled -> one breakeven GTC for all 2 contracts at the
  average credit (verified-basis guard, as in live).
- Exits per bucket: standing day take-profit at 50% of credit,
  guarded poll fallback, 5-min trend-flip exit, expiry-day 12:57 p.m.
  PT hard exit. NO stop-loss. The flip exit (confirmed Dec 31, 2026)
  reads the 5-min 9/21 EMA ALONE: an open position closes as soon as
  the 5-min EMA flips opposite its entry direction, regardless of
  whether the 15-min EMA still agrees with the entry. This applies
  to adopted spreads too (adoption restores the entry direction).
- RESTART ADOPTION (Dec 31, 2026): on startup the worker reads the
  live account's positions + orders (includeTags=true) and adopts
  each still-held $5-wide SPX spread opened by a FILLED credit order
  tagged "muse-spx-1dte-live" into a bucket, resuming take-profit /
  trend-flip / hard-exit management. A working debit close on the
  adopted legs (tagged or manual) is adopted as the standing TP so
  no duplicate TP is placed. Manual/other-worker spreads (no filled
  tagged entry) are never adopted, managed, counted, or closed
  (their strikes still feed leg-collision avoidance).
- Every order tagged "muse-spx-1dte-live" (ORDER_TAG env). Pending
  -order collision checks are scoped by expiry and leg overlap; an
  untracked (pre-restart/manual) pending credit order for the
  expiry still blocks new entries, and a filled tagged position
  still held claims its expiry after a restart so no second bucket
  enters it.
- Nickel rule: all order prices rounded to $0.05, backstop in
  place_order, as in live.

Differences from the live worker:
- Live host; tag muse-spx-1dte-live; 1 contract/order; stretch off by default.
- 1/2/3 DTE buckets with env toggles instead of 0DTE only; one
  position per bucket and per actual expiry (shared roll-forward
  expiry: lowest bucket wins) instead of one position total; held
  overnight.
- NO VIX bump: VIX_OFFSET defaults to 0 (live code default is 0.70;
  live service runs 0 via env since Dec 21, 2026). Entries price at
  mid. Setting VIX_OFFSET in env re-arms the bump here too.
- Hard exit on expiry day only; daily cap per bucket (each bucket up
  to MAX_ROUND_TRIPS_PER_DAY round-trips/day);
  leg-collision shift cap MAX_SHIFT_STEPS defaults to 6 (live: 3) so
  three same-direction buckets can coexist under expiry-blind
  collision avoidance;
  a capped bucket's working entries are cancelled, others unaffected.
- Orphan-stretch sweep covers stretch-shaped day orders expiring
  today through today+7 (a bucket's stretch can expire up to a
  holiday-plus-weekend roll-forward past its target day, e.g.
  placed Wed Dec 23 for Mon Dec 28), still only when no position
  and no other order references its legs.

Safety:
- Orders placed ONLY when ENABLE_TRADING="1"; otherwise dry-run logs
  what it would place. Default ENABLE_TRADING is "0" (dry-run).
- Live quotes are real-time; mids are estimates, not brokerage marks.

Railway setup (when/if deployed — separate approval):
- New service, start command: python spx_1dte_trend_live_trader.py
- Env: TRADIER_API_KEY=<live key>, ENABLE_TRADING=0 first,
  ENABLE_TRADING=1, ENABLE_1DTE=1, ENABLE_2DTE=0, ENABLE_3DTE=0,
  ENABLE_STRETCH=0,
  CONTRACTS=1 (log-only), MAX_ROUND_TRIPS_PER_DAY=4.

Usage:
  TRADIER_API_KEY=xxx ENABLE_TRADING=0 python spx_1dte_trend_live_trader.py
  TRADIER_API_KEY=xxx python spx_1dte_trend_live_trader.py --check
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
ET = ZoneInfo("America/New_York")
HOST = "api.tradier.com"  # LIVE only, hardcoded, no env override
BASE = "https://%s" % HOST

API_KEY = os.environ.get("TRADIER_API_KEY", "")
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "0") == "1"
CONTRACTS = max(1, min(5, int(os.environ.get("CONTRACTS", "1"))))
# Dual-order entry: each entry order is ENTRY_CONTRACTS (1 live,
# Dec 29, 2026 user instruction), whatever CONTRACTS says — CONTRACTS
# is kept only for the startup log line, and Railway should carry
# CONTRACTS=1 to match.
ENTRY_CONTRACTS = 1
# Fixed credit for the second ("stretch") entry order: same legs as
# the primary, fills only if the spread's value rises to it.
# Dec 9, 2026: raised $3.50 -> $4.90 (user instruction).
STRETCH_CREDIT = float(os.environ.get("STRETCH_CREDIT", "4.90"))
ENABLE_STRETCH = os.environ.get("ENABLE_STRETCH", "0") == "1"
SPREAD_WIDTH = int(os.environ.get("SPREAD_WIDTH", "5"))
OTM_PCT = float(os.environ.get("OTM_PCT", "0.005"))
ENTRY_START = dtime(7, 0)
ENTRY_END = dtime(12, 0)
HARD_EXIT = dtime(12, 57)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
PROFIT_TARGET_FRACTION = float(os.environ.get("PROFIT_TARGET_FRACTION", "0.50"))
MIN_CREDIT = float(os.environ.get("MIN_CREDIT", "1.00"))
MAX_CREDIT = float(os.environ.get("MAX_CREDIT", "2.50"))
# A working entry order is cancelled when the spread's mid credit
# falls below this (Dec 1, 2026): a $1.00 limit sitting on a spread
# worth under $0.70 is stale — cancel it instead of waiting for the
# value to rise to it. Also the floor for placing one at all.
CANCEL_CREDIT = float(os.environ.get("CANCEL_CREDIT", "0.70"))
# Low-VIX entry bump (Dec 2, 2026): when VIX is under VIX_BUMP_MAX,
# the primary entry limit is the mid (or the $1.00 floor) plus
# VIX_OFFSET — ask for more credit in calm markets. The $2.50 cap
# still applies to the mid at selection time, so the bumped limit
# tops out at $3.20, always below the $4.90 stretch. A failed VIX
# read means no bump (place at the mid as before), never a skipped
# entry. VIX_OFFSET is env-overridable, default $0.70.
# (Trigger commit: Railway never deployed 5df035a3, so this
# comment-only change re-triggers the auto-deploy.)
VIX_OFFSET = float(os.environ.get("VIX_OFFSET", "0"))  # no VIX bump by default (matches live service VIX_OFFSET=0)
VIX_BUMP_MAX = float(os.environ.get("VIX_BUMP_MAX", "20"))
MIN_LEG_VOLUME = int(os.environ.get("MIN_LEG_VOLUME", "10"))
# Paper DTE: default 6 shifts (live: 3). Three same-direction buckets
# select the same base strikes; expiry-blind collision avoidance needs
# up to 4 shifts for the third bucket to coexist with the first two.
MAX_SHIFT_STEPS = int(os.environ.get("MAX_SHIFT_STEPS", "6"))
MAX_CREDIT_STEPS = int(os.environ.get("MAX_CREDIT_STEPS", "4"))
EMA_FAST = int(os.environ.get("EMA_FAST", "9"))
EMA_SLOW = int(os.environ.get("EMA_SLOW", "21"))
ORDER_TAG = os.environ.get("ORDER_TAG", "muse-spx-1dte-live")
MAX_ROUND_TRIPS_PER_DAY = max(1, int(os.environ.get("MAX_ROUND_TRIPS_PER_DAY", "4")))
# DTE bucket toggles (Dec 22, 2026): each bucket trades the next
# listed expiry on/after that many calendar days out (holiday/
# weekend roll-forward; buckets may share an expiry). All default ON.
ENABLE_DTE = {
    1: os.environ.get("ENABLE_1DTE", "1") == "1",
    2: os.environ.get("ENABLE_2DTE", "0") == "1",
    3: os.environ.get("ENABLE_3DTE", "0") == "1",
}


def log(msg):
    print("[%s] %s" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), msg), flush=True)


def api_get(path):
    req = urllib.request.Request(BASE + path)
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post_order(account, fields):
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/v1/accounts/%s/orders" % account, data=body, method="POST"
    )
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_account():
    profile = api_get("/v1/user/profile")
    account = profile["profile"]["account"]
    if isinstance(account, list):
        account = account[0]
    return account["account_number"]


def get_balances(account):
    return api_get("/v1/accounts/%s/balances" % account)["balances"]


def get_positions(account):
    data = api_get("/v1/accounts/%s/positions" % account)
    positions = data.get("positions")
    # Tradier returns the string "null" (not an object) when the account
    # is flat; treat any non-dict value as "no positions" instead of
    # crashing on .get().
    if not isinstance(positions, dict):
        return []
    pos = positions.get("position")
    if pos is None:
        return []
    if isinstance(pos, dict):
        return [pos]
    return pos


def get_spx_price():
    data = api_get("/v1/markets/quotes?symbols=SPX&greeks=false")
    quotes_obj = data.get("quotes")
    if not isinstance(quotes_obj, dict):
        raise ValueError("SPX quote unavailable (null quotes)")
    quote = quotes_obj.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("SPX quote unavailable (null quote)")
    return float(quote["last"])


def get_vix():
    """VIX index last price, same quote shape as get_spx_price."""
    data = api_get("/v1/markets/quotes?symbols=VIX&greeks=false")
    quotes_obj = data.get("quotes")
    if not isinstance(quotes_obj, dict):
        raise ValueError("VIX quote unavailable (null quotes)")
    quote = quotes_obj.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("VIX quote unavailable (null quote)")
    return float(quote["last"])


def vix_bump():
    """Low-VIX entry bump (Dec 2, 2026).

    Returns (bump, vix): (VIX_OFFSET, vix) when VIX is under
    VIX_BUMP_MAX, else (0.0, vix). A failed VIX read returns
    (0.0, None) — place at the mid as before, never skip the entry
    over it."""
    try:
        vix = get_vix()
    except Exception as exc:  # noqa: BLE001 - no bump, keep trading
        log("VIX unavailable (%s), no entry bump" % exc)
        return 0.0, None
    if vix >= VIX_BUMP_MAX:
        return 0.0, vix
    log("VIX %.2f under %.2f, entry bump +%.2f" % (vix, VIX_BUMP_MAX, VIX_OFFSET))
    return VIX_OFFSET, vix


def round_strike(price):
    return int(round(price / 5.0) * 5)


def option_symbol(expiry, strike, kind):
    return "SPXW%s%s%08d" % (expiry.strftime("%y%m%d"), kind, strike * 1000)


def get_expirations():
    """Return sorted expiry dates. Falls back to weekday-derived dates.
    NOTE: Tradier's expirations endpoint takes the underlying SPX, not
    the weekly root SPXW — SPXW returns HTTP 200 with JSON null. And
    includeAllRoots=true is required, otherwise only monthly expiries
    come back."""
    try:
        data = api_get("/v1/markets/options/expirations?symbol=SPX&includeAllRoots=true")
        dates = data["expirations"]["date"]
        if isinstance(dates, str):
            dates = [dates]
        out = sorted(date.fromisoformat(d) for d in dates)
        if out:
            return out
    except Exception as exc:  # noqa: BLE001 - fallback is intentional
        log("expirations endpoint failed (%s), using weekday calendar" % exc)
    out = []
    day = date.today()
    while len(out) < 12:
        day += timedelta(days=1)
        if day.weekday() < 5:
            out.append(day)
    return out


def get_chain(expiry):
    """Return {(strike, kind): option dict} for one expiry, or {} when
    the endpoint returns no usable chain data. The dicts carry bid, ask
    and volume, which the spread selector needs. Chains take the
    underlying SPX; SPXW returns JSON null. The returned option symbols
    are still SPXW, which is what legs use."""
    data = api_get(
        "/v1/markets/options/chains?symbol=SPX&expiration=%s&greeks=false"
        % expiry.isoformat()
    )
    options_obj = data.get("options")
    if not isinstance(options_obj, dict):
        return {}
    options = options_obj.get("option")
    if options is None:
        return {}
    if isinstance(options, dict):
        options = [options]
    out = {}
    for opt in options:
        try:
            out[(float(opt["strike"]), opt["option_type"])] = opt
        except (KeyError, TypeError, ValueError):
            continue
    return out


def chain_mid(opt):
    return (float(opt["bid"]) + float(opt["ask"])) / 2.0


def get_bars(interval):
    """Return the closes of SPX bars at the given timesales interval
    ("15min" or "5min"), chronological, regular session only
    (09:30-16:00 ET). Fetches the last 4 calendar days so the EMA is
    seeded even on a Monday (prior Friday's bars). Timesales times are
    ET; volume is 0 for the index, so only closes are used. Returns []
    when the endpoint gives nothing usable. Tradier treats `end` as
    exclusive, so request one day past today to include today's bars."""
    today = datetime.now(TZ).date()
    start = today - timedelta(days=4)
    end = today + timedelta(days=1)
    try:
        data = api_get(
            "/v1/markets/timesales?symbol=SPX&interval=%s&start=%s&end=%s&session_filter=all"
            % (interval, start.isoformat(), end.isoformat())
        )
    except Exception as exc:  # noqa: BLE001 - no bars, no trend
        log("timesales failed (%s), no trend this poll" % exc)
        return []
    series = data.get("series", {})
    rows = series.get("data")
    if rows is None:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    closes = []
    for row in rows:
        try:
            t = row.get("time", "")
            # "2026-11-09T09:30:00" in ET; keep regular session only.
            hhmm = t[11:16]
            if not ("09:30" <= hhmm <= "16:00"):
                continue
            closes.append(float(row["close"]))
        except (KeyError, TypeError, ValueError):
            continue
    return closes


def get_bars_15m():
    """15-minute SPX closes; see get_bars()."""
    return get_bars("15min")


def get_bars_5m():
    """5-minute SPX closes; see get_bars()."""
    return get_bars("5min")


def ema(values, period):
    """EMA series, seeded with the SMA of the first `period` values.
    Returns [] when there are not enough values."""
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _ema_direction(closes, label):
    """'bull'/'bear' from the 9/21 EMA crossover on the given closes,
    or (None, fast, slow) when there is no clear read (too few bars
    or the two EMAs are equal). Logs the insufficient-bars case for
    the named timeframe."""
    if len(closes) < EMA_SLOW:
        log("trend: only %d %s bars, need %d — no trend"
            % (len(closes), label, EMA_SLOW))
        return None, None, None
    fast = ema(closes, EMA_FAST)
    slow = ema(closes, EMA_SLOW)
    if not fast or not slow:
        return None, None, None
    f, s = fast[-1], slow[-1]
    if f > s:
        return "bull", f, s
    if f < s:
        return "bear", f, s
    return None, f, s


def trend_direction():
    """'bull' only when the 9/21 EMA crossover is bullish on BOTH the
    15-min and the 5-min SPX bars, 'bear' only when both are bearish.
    If the two timeframes disagree, or either has too few bars, there
    is no trend and no entry is placed that poll. The EMAs are seeded
    from prior sessions, so the read is valid from the open. Returns
    (direction, 15-min fast EMA, 15-min slow EMA)."""
    dir15, f15, s15 = _ema_direction(get_bars_15m(), "15-min")
    if dir15 is None:
        return None, f15, s15
    dir5, f5, s5 = _ema_direction(get_bars_5m(), "5-min")
    if dir5 is None:
        return None, f15, s15
    if dir15 != dir5:
        log("trend: 15m %s / 5m %s — no entry" % (dir15, dir5))
        return None, f15, s15
    return dir15, f15, s15


def trend_direction_5m():
    """'bull'/'bear' from the 9/21 EMA crossover on the 5-min bars
    alone, or None when there is no clear read. Used by the 5-min
    trend-flip exit (Dec 11, 2026): an open position closes when
    the 5-min trend flips against its direction."""
    dir5, _f5, _s5 = _ema_direction(get_bars_5m(), "5-min")
    return dir5


def held_spxw_strikes(account):
    """Strikes currently held in any open SPXW position in the live
    account, whatever lane opened them. Used to avoid opening a spread
    on a strike another strategy already holds."""
    strikes = set()
    for p in get_positions(account):
        sym = str(p.get("symbol", ""))
        if not sym.startswith("SPXW"):
            continue
        # Symbol: SPXW + YYMMDD + P/C + 8-digit strike (strike x 1000).
        m = re.search(r"[PC](\d{8})$", sym)
        if m:
            strikes.add(float(m.group(1)) / 1000.0)
    return strikes


def _credit_for(chain, short_strike, long_strike, kind):
    """Mid-based credit for a $5-wide spread, or (None, reason) when a
    leg is missing, has no two-sided quote, or is below the volume
    floor."""
    short_opt = chain.get((float(short_strike), kind))
    long_opt = chain.get((float(long_strike), kind))
    if short_opt is None or long_opt is None:
        return None, "missing %s leg at %d/%d" % (kind, short_strike, long_strike)
    for opt, label in ((short_opt, "short"), (long_opt, "long")):
        try:
            if float(opt["bid"]) <= 0 or float(opt["ask"]) <= 0:
                return None, "%s %s leg has no two-sided quote" % (label, kind)
            if int(opt.get("volume") or 0) < MIN_LEG_VOLUME:
                return None, "%s %s leg volume %s below %d" % (
                    label, kind, opt.get("volume"), MIN_LEG_VOLUME)
        except (KeyError, TypeError, ValueError):
            return None, "%s %s leg quote unreadable" % (label, kind)
    return round(chain_mid(short_opt) - chain_mid(long_opt), 2), None


def select_spread(spx, direction, chain, expiry, held_strikes):
    """Pick the vertical for the trend direction at the given expiry. Returns
    (short_strike, long_strike, kind, limit, legs, mid_credit) or
    (None, reason). mid_credit is the spread's mid credit at the
    returned strikes — the limit is the nickel-rounded mid (or the
    $1.00 floor in the fallback), so the caller uses mid_credit,
    not the limit, to judge what the spread is worth.
    Bull: sell the put ~OTM_PCT below SPX, buy the put WIDTH lower.
    Bear: sell the call ~OTM_PCT above SPX, buy the call WIDTH higher.
    Strikes snap to the nearest listed $5 strike. If either leg's
    strike is already held in an open SPXW position (any lane), the
    whole spread shifts one $5 step further out of the money — down
    for puts, up for calls — and is re-checked, up to
    MAX_SHIFT_STEPS times. If every nearby strike is held, the entry
    is skipped. The legs are then chosen so the spread pays at least
    MIN_CREDIT: when the mid credit is below the $1.00 floor, the
    whole spread shifts one $5 step TOWARD the money — up for puts,
    down for calls — and is re-checked, up to MAX_CREDIT_STEPS
    times, skipping strikes that are held and never letting the short
    strike go in the money. If no nearby strikes reach the floor,
    the limit is placed AT the floor on the out-of-the-money strikes
    and sits working until the spread's value rises to it. A spread
    above MAX_CREDIT is still rejected."""
    if direction == "bull":
        kind = "put"
        target = spx * (1 - OTM_PCT)
        strikes = sorted(s for (s, k) in chain if k == "put")
        below = [s for s in strikes if s <= target]
        if not below:
            return None, "no put strike at or below %.2f" % target
        short_strike = int(max(below))
        long_strike = short_strike - SPREAD_WIDTH
        toward = SPREAD_WIDTH    # up, closer to SPX
        away = -SPREAD_WIDTH     # down, further out of the money
        def otm_ok(s):
            return s < spx
    else:
        kind = "call"
        target = spx * (1 + OTM_PCT)
        strikes = sorted(s for (s, k) in chain if k == "call")
        above = [s for s in strikes if s >= target]
        if not above:
            return None, "no call strike at or above %.2f" % target
        short_strike = int(min(above))
        long_strike = short_strike + SPREAD_WIDTH
        toward = -SPREAD_WIDTH   # down, closer to SPX
        away = SPREAD_WIDTH      # up, further out of the money
        def otm_ok(s):
            return s > spx
    # Leg-collision avoidance: if either leg's strike is already held
    # in an open SPXW position (any lane), shift the whole spread one
    # $5 step further out of the money and re-check, up to
    # MAX_SHIFT_STEPS times. If every nearby strike is held, skip the
    # entry instead of doubling up on a leg.
    shifts = 0
    while (float(short_strike) in held_strikes
           or float(long_strike) in held_strikes):
        if shifts >= MAX_SHIFT_STEPS:
            return None, "strikes near %d/%d held after %d shifts, skipping" % (
                short_strike, long_strike, shifts)
        short_strike += away
        long_strike += away
        shifts += 1
    if shifts:
        log("spread shifted %d step(s) to %d/%d to avoid held strikes"
            % (shifts, short_strike, long_strike))
    base_short, base_long = short_strike, long_strike
    # Credit search: choose legs that pay at least MIN_CREDIT. When
    # the mid credit is below the floor, shift the whole spread one
    # $5 step toward the money and re-check, up to MAX_CREDIT_STEPS
    # times, skipping strikes that are held and never letting the
    # short strike go in the money.
    credit = None
    credit_steps = 0
    while credit_steps <= MAX_CREDIT_STEPS:
        if (float(short_strike) in held_strikes
                or float(long_strike) in held_strikes):
            # These strikes are held: move one step toward the money
            # instead of using them.
            if credit_steps >= MAX_CREDIT_STEPS:
                break
            new_short = short_strike + toward
            if not otm_ok(new_short):
                break
            short_strike += toward
            long_strike += toward
            credit_steps += 1
            continue
        credit, reason = _credit_for(chain, short_strike, long_strike, kind)
        if credit is None:
            return None, reason
        if credit > MAX_CREDIT:
            return None, "credit %.2f above %.2f" % (credit, MAX_CREDIT)
        if credit >= MIN_CREDIT:
            break
        if credit_steps >= MAX_CREDIT_STEPS:
            break
        new_short = short_strike + toward
        if not otm_ok(new_short):
            break
        short_strike += toward
        long_strike += toward
        credit_steps += 1
    if credit is not None and credit >= MIN_CREDIT:
        if credit_steps:
            log("spread moved %d step(s) toward the money to %d/%d "
                "for $%.2f credit"
                % (credit_steps, short_strike, long_strike, credit))
        # Nickel rule (Nov 25, 2026): the mid credit can land between
        # 5-cent ticks (e.g. $1.73); the limit is the nearest nickel.
        limit = round_nickel(credit)
    else:
        # No nearby strikes reach the floor: fall back to the limit
        # floor on the out-of-the-money base strikes.
        short_strike, long_strike = base_short, base_long
        credit, reason = _credit_for(chain, short_strike, long_strike, kind)
        if credit is None:
            return None, reason
        limit = MIN_CREDIT
        log("mid credit %.2f below $%.2f floor after %d step(s) — "
            "limit placed at $%.2f"
            % (credit, MIN_CREDIT, credit_steps, limit))
    legs = [
        ("sell_to_open", option_symbol(expiry, short_strike, "P" if kind == "put" else "C"), ENTRY_CONTRACTS),
        ("buy_to_open", option_symbol(expiry, long_strike, "P" if kind == "put" else "C"), ENTRY_CONTRACTS),
    ]
    return (short_strike, long_strike, kind, limit, legs, credit), None


def get_pending_orders(account):
    """Return working orders (status pending/open) with leg symbols,
    tag and type."""
    data = api_get("/v1/accounts/%s/orders" % account)
    orders_obj = data.get("orders")
    # Same empty-response quirk as positions: a non-dict value means no
    # orders, not a crash.
    if not isinstance(orders_obj, dict):
        return []
    orders = orders_obj.get("order")
    if orders is None:
        return []
    if isinstance(orders, dict):
        orders = [orders]
    pending = []
    for order in orders:
        if order.get("status") not in ("pending", "open"):
            continue
        legs = order.get("leg")
        if isinstance(legs, dict):
            legs = [legs]
        symbols = {leg.get("option_symbol") for leg in (legs or [])}
        symbols.discard(None)
        pending.append({
            "id": order.get("id"),
            "tag": order.get("tag"),
            "type": order.get("type"),
            "duration": order.get("duration"),
            "price": order.get("price"),
            "symbols": symbols,
        })
    return pending


def has_blocking_pending_order(account, legs, exclude_id=None, ignore_credit=False, ignore_debit=False):
    """True when the worker already has a pending order that would
    collide with the given legs: same tag, or the same leg symbols.
    Matching on leg symbols means the check works even for orders
    placed before tagging, and even if the provider does not echo the
    tag back. exclude_id skips one order the caller just cancelled, so
    a stale feed listing it does not block the replacement. ignore_credit
    is True only for debit placements: a credit order is a take-profit
    or an entry for a position that may be gone, and Tradier may refuse
    to cancel it, so a debit close must not wait on it. ignore_debit
    is True only for credit placements: a debit order is the GTC
    take-profit or a close for a position that may be gone, so a new
    entry must not wait on it. Credit placements keep the old rule, so
    no duplicate entry is ever placed."""
    new_symbols = {symbol for _, symbol, _ in legs}
    new_expiries = {_expiry_from_symbol(str(sym)) for sym in new_symbols}
    new_expiries.discard(None)
    for order in get_pending_orders(account):
        if exclude_id is not None and str(order["id"]) == str(exclude_id):
            continue
        if ignore_credit and order.get("type") == "credit":
            continue
        if ignore_debit and order.get("type") == "debit":
            continue
        if order["symbols"] == new_symbols:
            return True, order["id"]
        if order["tag"] == ORDER_TAG:
            # Paper DTE: all buckets share one tag and may share an
            # expiry (holiday roll-forward), so a tag match blocks
            # only when the pending order overlaps the new legs
            # (same leg symbol) — a sibling bucket's disjoint-strike
            # order for the same expiry does not block. Unknown
            # expiry on either side still blocks (safe).
            order_expiries = {_expiry_from_symbol(str(sym))
                              for sym in order.get("symbols", set())}
            order_expiries.discard(None)
            if not new_expiries or not order_expiries:
                return True, order["id"]
            if (new_expiries & order_expiries) and (order["symbols"] & new_symbols):
                return True, order["id"]
    return False, None


def place_order(account, order_type, price, legs, duration="day", exclude_order_id=None):
    """legs: list of (side, symbol, qty). Returns the API response dict.
    Never creates a second pending order: if a colliding order is already
    pending, the placement is skipped and logged. Nickel backstop
    (Nov 25, 2026): every price is rounded to the nearest $0.05 here,
    so no path can place a non-nickel SPX order even if a caller
    forgets to round."""
    _nickel = round_nickel(price)
    if abs(_nickel - price) > 0.001:
        log("price %.2f rounded to nickel %.2f" % (price, _nickel))
        price = _nickel
    blocked, blocking_id = has_blocking_pending_order(
        account, legs, exclude_id=exclude_order_id,
        ignore_credit=(order_type == "debit"),
        ignore_debit=(order_type == "credit"))
    if blocked:
        log("SKIPPED %s order at %.2f: pending order %s already exists"
            % (order_type, price, blocking_id))
        return {"blocked": True, "blocking_order_id": blocking_id}
    fields = {
        "class": "multileg",
        "symbol": "SPX",
        "type": order_type,
        "duration": duration,
        "price": "%.2f" % price,
        "tag": ORDER_TAG,
    }
    for i, (side, symbol, qty) in enumerate(legs):
        fields["option_symbol[%d]" % i] = symbol
        fields["side[%d]" % i] = side
        fields["quantity[%d]" % i] = str(qty)
    if not ENABLE_TRADING:
        log("DRY RUN: would place %s order at %.2f: %s"
            % (order_type, price, legs))
        return {"dry_run": True}
    resp = api_post_order(account, fields)
    order = resp.get("order", resp)
    log("PLACED %s order id=%s price=%.2f legs=%s"
        % (order_type, order.get("id"), price, legs))
    return resp


def cancel_order(account, order_id):
    """Cancel one working order. Tradier cancels via DELETE on the order."""
    req = urllib.request.Request(
        BASE + "/v1/accounts/%s/orders/%s" % (account, order_id), method="DELETE"
    )
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cancel_confirmed(account, order_id):
    """Attempt to cancel order_id. Return True only when the order is
    confirmed gone: the DELETE succeeded, or the order is no longer
    listed among pending orders (it filled or was cancelled on its
    own). Return False when the cancel was refused AND the order is
    still pending — the caller must keep tracking it and must NOT
    place a replacement order, or the old order can fill alongside
    the new one and open a second position. That is the duplicate
    entry that left the 7325/7330 bear call unmanaged on Nov 17, 2026:
    the old cancel was swallowed as "ignoring" and the worker forgot
    the order while it was still working."""
    try:
        cancel_order(account, order_id)
        return True
    except Exception as exc:  # noqa: BLE001 - check the feed, do not assume
        log("cancel of order %s refused (%s), checking if still pending"
            % (order_id, exc))
    try:
        for order in get_pending_orders(account):
            if str(order.get("id")) == str(order_id):
                return False
    except Exception as exc:  # noqa: BLE001 - cannot confirm, stay safe
        log("cancel check for order %s failed (%s), assuming still pending"
            % (order_id, exc))
        return False
    return True


def has_pending_credit_entry(account, expiry=None, exclude_ids=None):
    """(True, order_id) when any pending CREDIT order has SPXW legs
    expiring on `expiry` (default: today) — an entry order, the
    worker's own or a manual one. Paper DTE: scoped per bucket expiry;
    order ids in `exclude_ids` (the buckets' tracked working/stretch
    entries) do not block here (the expiry-claim check arbitrates
    sibling buckets: one position per actual expiry), but an
    UNTRACKED same-expiry credit order does block. This covers a
    restart, where the in-memory working entry is lost but the
    pre-restart entry order is still working. GTC take-profits and
    closes are debit orders and never block here. A failed
    pending-orders read is treated as blocking: a new entry must not
    be placed on an unread feed."""
    exclude = {str(i) for i in (exclude_ids or []) if i is not None}
    today = expiry if expiry is not None else datetime.now(TZ).date()
    try:
        pending = get_pending_orders(account)
    except Exception as exc:  # noqa: BLE001 - stay safe, skip the entry
        log("pending credit-entry check failed (%s), entry skipped this poll"
            % exc)
        return True, None
    for order in pending:
        if order.get("type") != "credit":
            continue
        if str(order.get("id")) in exclude:
            continue
        for sym in order.get("symbols", set()):
            if (str(sym).startswith("SPXW")
                    and _expiry_from_symbol(str(sym)) == today):
                return True, order.get("id")
    return False, None


def close_legs_for(legs):
    """Closing legs for open legs: buy back shorts, sell longs."""
    out = []
    for leg in legs:
        side = "buy_to_close" if float(leg["quantity"]) < 0 else "sell_to_close"
        out.append((side, leg["symbol"], abs(int(leg["quantity"]))))
    return out


def _expiry_from_symbol(symbol):
    """Expiry date parsed from an option symbol (the first 6-digit
    YYMMDD run). Returns None when no expiry parses."""
    match = re.search(r"(\d{6})", symbol)
    if not match:
        return None
    code = match.group(1)
    return date(2000 + int(code[0:2]), int(code[2:4]), int(code[4:6]))


def _leg_kind_strike(symbol):
    """(kind, strike) from an SPXW symbol, or (None, None)."""
    m = re.search(r"([PC])(\d{8})$", str(symbol))
    if not m:
        return None, None
    return ("put" if m.group(1) == "P" else "call", float(m.group(2)) / 1000.0)


def group_spreads(legs):
    """Group position legs (one expiry) into vertical spreads. Each spread is a
    list of position dicts: one short + one long, same kind, strikes
    SPREAD_WIDTH apart, same |quantity|. Returns a list of spreads;
    unpaired legs are dropped. This matters when the account holds
    more than one spread (e.g. the worker's own plus a manual
    one): the worker must manage only its own spread, never a
    mixture of legs from two spreads."""
    shorts = []
    longs = []
    for leg in legs:
        kind, strike = _leg_kind_strike(leg.get("symbol", ""))
        if kind is None:
            continue
        qty = float(leg.get("quantity", 0))
        if qty < 0:
            shorts.append((kind, strike, leg))
        elif qty > 0:
            longs.append((kind, strike, leg))
    spreads = []
    used_longs = set()
    for kind, s_strike, s_leg in shorts:
        # Long leg is WIDTH further OTM: puts lower, calls higher.
        want = s_strike - SPREAD_WIDTH if kind == "put" else s_strike + SPREAD_WIDTH
        for i, (l_kind, l_strike, l_leg) in enumerate(longs):
            if i in used_longs:
                continue
            if (l_kind == kind and l_strike == want
                    and abs(float(l_leg.get("quantity", 0))) == abs(float(s_leg.get("quantity", 0)))):
                spreads.append([s_leg, l_leg])
                used_longs.add(i)
                break
    return spreads


group_0dte_spreads = group_spreads  # source name, kept for reference


def position_value_and_basis(account, entry=None):
    """Return (buyback, credit, legs) for the open SPX trend spread —
    the worker's OWN spread only, tracked in memory via `entry` (the
    entry dict for a spread the worker placed itself in this process
    run). Only legs expiring on the entry's expiry. A multi-day
    double calendar (the
    SPX worker's position) has legs expiring after today and is
    ignored, so this worker never manages another lane's position.
    With no entry the worker is flat, period: it never infers a
    position from the account, so a manual spread or its own
    pre-restart spread is never picked up. When an entry is given,
    only the spread whose strikes match it is returned; anything else
    (including a manual spread alongside the worker's) is ignored,
    and no match means flat. This prevents a GTC or close from being
    built out of legs from two different spreads — the bug that
    produced a rejected order with mixed legs. The worker shorts the
    spread, so the position's market value is negative (what it would
    cost to buy back) and its cost basis is negative (the credit
    received). buyback = -value, credit = -basis, P&L = credit -
    buyback. Returns (0.0, 0.0, []) when flat."""
    if entry is None:
        # No in-memory entry: the worker is flat. It never reads the
        # account to infer a position, so nothing can be picked up.
        return 0.0, 0.0, []
    expiry = entry.get("expiry") or datetime.now(TZ).date()
    legs = [p for p in get_positions(account)
            if str(p.get("symbol", "")).startswith("SPXW")
            and _expiry_from_symbol(str(p.get("symbol", ""))) == expiry]
    if not legs:
        return 0.0, 0.0, []
    spreads = group_spreads(legs)
    chosen = None
    for sp in spreads:
        strikes = {_leg_kind_strike(l.get("symbol", ""))[1] for l in sp}
        if (float(entry["short_strike"]) in strikes
                and float(entry["long_strike"]) in strikes):
            chosen = sp
            break
    if chosen is None:
        # The tracked spread is gone (closed, or never opened): flat.
        # Any other spread open in the account is not the worker's.
        return 0.0, 0.0, []
    symbols = ",".join(p["symbol"] for p in chosen)
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbols)
    quotes = data["quotes"]["quote"]
    if isinstance(quotes, dict):
        quotes = [quotes]
    mids = {q["symbol"]: (float(q["bid"]) + float(q["ask"])) / 2.0 for q in quotes}
    value = 0.0
    basis = 0.0
    for leg in chosen:
        mid = mids.get(leg["symbol"], 0.0)
        value += float(leg["quantity"]) * mid * 100.0
        basis += float(leg["cost_basis"])
    return -value, -basis, chosen


def gtc_order_working(account, order_id):
    """True when the given order id is still a working debit order.
    Order-id lookup only: the worker verifies the GTC it placed
    itself in this run, and never picks up an order by its legs."""
    if order_id is None:
        return False
    for order in get_pending_orders(account):
        if (str(order.get("id")) == str(order_id)
                and order.get("type") == "debit"):
            return True
    return False


def order_still_pending(account, order_id):
    """True when the given order id is still a working order of any
    type. Used to tell which of the two entry orders filled: an
    order the worker did not cancel that is no longer pending has
    filled."""
    if order_id is None:
        return False
    for order in get_pending_orders(account):
        if str(order.get("id")) == str(order_id):
            return True
    return False


def order_status(account, order_id):
    """Return the Tradier status of an order ('filled', 'canceled',
    'pending', 'open', 'rejected', ...), or None if the order is not
    in the recent orders feed. Fix B (Dec 10, 2026): 'no longer
    pending' alone cannot tell a filled order from a canceled one —
    a canceled stretch looks identical to a filled one — so the
    fill check verifies the real status before setting the flag."""
    if order_id is None:
        return None
    data = api_get("/v1/accounts/%s/orders" % account)
    orders_obj = data.get("orders")
    if not isinstance(orders_obj, dict):
        return None
    orders = orders_obj.get("order")
    if orders is None:
        return None
    if isinstance(orders, dict):
        orders = [orders]
    for order in orders:
        if str(order.get("id")) == str(order_id):
            return order.get("status")
    return None


def round_nickel(price):
    """Round a per-share price to the nearest $0.05 (Nov 25, 2026):
    SPX options trade in 5-cent increments, so every order price the
    worker places must be a multiple of $0.05. Half a nickel rounds
    up (0.875 -> 0.90, 0.88 -> 0.90, 2.625 -> 2.65). Computed in
    integer cents to dodge float error, and floored at $0.05 — a
    $0.00 price would be rejected."""
    price = float(price)
    sign = -1.0 if price < 0 else 1.0
    cents = int(abs(price) * 100.0 + 0.5)
    nickels = (cents + 2) // 5
    return sign * max(0.05, nickels * 5 / 100.0)


def place_gtc_close(account, legs, price, label):
    """Place a standing GTC debit close for the worker's OWN open
    spread at an explicit per-share price. Returns the order id, or
    None when the placement is blocked. No check for a pre-existing
    GTC is done: the worker tracks its GTC by order id in memory
    and never picks up an order it did not place."""
    price = round_nickel(max(price, 0.01))
    close_legs = close_legs_for(legs)
    resp = place_order(account, "debit", price, close_legs, duration="day")
    if resp.get("blocked") or resp.get("dry_run"):
        return None
    order = resp.get("order", resp)
    log("GTC %s placed id=%s buyback %.2f" % (label, order.get("id"), price))
    return order.get("id")


def place_gtc_take_profit(account, legs, credit):
    """Place the standing GTC take-profit for the worker's OWN open
    spread: a debit order to buy it back at 50% of the credit
    received. Only ever called for a spread the worker opened itself
    in this run. Returns the order id, or None when the placement is
    blocked. No check for a pre-existing GTC is done: the worker
    tracks its GTC by order id in memory and never picks up an order
    it did not place."""
    contracts = max(abs(int(leg["quantity"])) for leg in legs)
    if credit <= 0 or contracts <= 0:
        return None
    price = round_nickel(PROFIT_TARGET_FRACTION * credit / (contracts * 100.0))
    return place_gtc_close(account, legs, price, "take-profit")


def place_breakeven_gtc(account, legs, credit):
    """Place the standing GTC breakeven close for a position opened
    by BOTH entry orders (Nov 25, 2026): one debit order for all
    contracts together at the average entry credit — buy back at
    exactly what was received, no profit, no loss. `credit` is the
    position's TOTAL credit (all four contracts), so the per-share price
    is the average of the two fill credits. Returns the order id,
    or None when the placement is blocked."""
    contracts = max(abs(int(leg["quantity"])) for leg in legs)
    if credit <= 0 or contracts <= 0:
        return None
    price = round_nickel(credit / (contracts * 100.0))
    return place_gtc_close(account, legs, price, "breakeven")


def verified_basis(account, entry):
    """Two consecutive position reads that must agree (same legs and
    credit within a cent) before the caller trusts the basis. A fill
    landing between the reads — or a torn snapshot — makes them
    disagree, and the caller retries next poll. Used for the
    breakeven close, whose price comes straight from the basis: a
    stale credit would place the close at the wrong average (a
    breakeven computed from one order's credit over all four
    contracts' legs locks in a loss). Same re-verify pattern as
    the poll-fallback guard (Nov 19, 2026). Returns
    (buyback, credit, legs), or (None, None, None) when the reads
    disagree or the spread is gone."""
    b1, c1, l1 = position_value_and_basis(account, entry=entry)
    if not l1:
        return None, None, None
    b2, c2, l2 = position_value_and_basis(account, entry=entry)
    if not l2:
        return None, None, None

    def _sig(legs):
        return sorted((l.get("symbol"), float(l.get("quantity", 0))) for l in legs)

    if _sig(l1) != _sig(l2) or abs(c1 - c2) > 0.01:
        log("breakeven basis re-read disagreed (credit %.2f vs %.2f), retrying next poll"
            % (c1, c2))
        return None, None, None
    return b2, c2, l2


def close_position(account, legs, reason, entry=None):
    """Buy back the open spread at the mid. Cancels a blocking order
    first — the working GTC take-profit, or an unfilled entry for the
    same strikes — so the close is the only order working on these
    legs. The close is a DEBIT order for the buy-back cost — the worker
    is short the spread, so closing costs money; a negative or zero
    buy-back is floored at $0.01, since Tradier rejects a zero/negative
    price. Returns early when the position is already gone. The
    `entry` hint keeps the re-read scoped to the worker's own spread
    when the account holds more than one spread."""
    buyback, credit, fresh_legs = position_value_and_basis(account, entry=entry)
    if not fresh_legs:
        log("closing (%s): position already closed, nothing to do" % reason)
        return {"already_closed": True}
    legs = fresh_legs
    contracts = max(abs(int(leg["quantity"])) for leg in legs)
    price = round_nickel(buyback / (contracts * 100.0))
    close_legs = close_legs_for(legs)
    blocked, blocking_id = has_blocking_pending_order(account, close_legs)
    if blocked:
        try:
            cancel_order(account, blocking_id)
            log("closing (%s): cancelled working order %s to place the close"
                % (reason, blocking_id))
        except Exception as exc:  # noqa: BLE001 - retry next poll
            log("closing (%s): cancel of order %s failed (%s), close skipped, will retry"
                % (reason, blocking_id, exc))
            return {"blocked": True, "blocking_order_id": blocking_id}
    log("closing (%s): buyback=%.2f credit=%.2f pnl=%.2f debit=%.2f"
        % (reason, buyback, credit, credit - buyback, max(price, 0.01)))
    # exclude_order_id: the cancel above just removed this order, but a
    # stale feed may still list it — do not let it block its own close.
    return place_order(account, "debit", max(price, 0.01), close_legs,
                       exclude_order_id=blocking_id if blocked else None)


def fallback_exit_allowed(account, entry, gtc_working, buyback, credit, fraction, below):
    """Whether the poll-based fallback may close the spread now.

    Guards against one-poll phantom prints. Nov 19, 2026: a $150
    buyback print tripped the 50% target on the 7335/7340, cancelling
    the working $0.80 GTC to place a $1.15 close that then blocked
    re-placing the GTC — the same pattern as the Nov 18 QQQ exit.
    Two guards, as in the QQQ workers:
    (1) profit target only: when the take-profit GTC is working, let
        it fill — the fallback fires only when no GTC is working. A
        stop skips this guard: the 50% GTC is far out of the money
        when the stop triggers, so it cannot protect the position.
    (2) re-verify the target on a fresh read; skip the close when the
        trigger print did not hold, or when the re-read legs are not
        the tracked spread's legs.
    `below` True: exit triggers when buyback <= fraction * credit
    (profit target). False: buyback >= fraction * credit (stop).
    Returns True only when the close may proceed.
    """
    if below and gtc_working:
        log("poll exit: take-profit GTC working, letting it fill")
        return False
    _b2, _c2, _l2 = position_value_and_basis(account, entry=entry)
    if not _l2 or _c2 <= 0:
        log("poll exit: position gone on re-read, skipping close")
        return False
    if entry is not None:
        _strikes = {_leg_kind_strike(l.get("symbol", ""))[1] for l in _l2}
        if (float(entry["short_strike"]) not in _strikes
                or float(entry["long_strike"]) not in _strikes):
            log("poll exit: re-read legs do not match the tracked spread, skipping close")
            return False
    if (_b2 <= fraction * _c2) if below else (_b2 >= fraction * _c2):
        return True
    log("poll exit: trigger print %.2f did not hold on re-read (buyback %.2f), skipping close"
        % (buyback, _b2))
    return False


def pnl_snapshot(account, entry=None):
    bal = get_balances(account)
    entries = entry if isinstance(entry, (list, tuple)) else [entry]
    unrealized = 0.0
    open_legs = 0
    for e in entries:
        if e is None:
            continue
        buyback, credit, legs = position_value_and_basis(account, entry=e)
        if legs:
            unrealized += credit - buyback
            open_legs += len(legs)
    log("P&L equity=%.2f realized_today=%.2f unrealized=%.2f open_legs=%d"
        % (float(bal["equity"]), float(bal["close_pl"]),
           unrealized, open_legs))


def heartbeat_line(now, legs, buyback, credit, spx_txt, flat_state):
    """One short status line per poll: flat/open, SPX, and state."""
    if legs:
        return ("heartbeat: open %d legs buyback %.2f on credit %.2f pnl %.2f SPX %s"
                % (len(legs), buyback, credit, credit - buyback, spx_txt))
    return "heartbeat: flat SPX %s %s" % (spx_txt, flat_state)


def _legs_are_own_spread(legs, open_spread):
    """True when `legs` are exactly the worker's tracked spread: two
    legs, same kind, $5 apart, strikes matching open_spread. Anything
    else — unpaired condor legs (the fallback 'all legs' read),
    another spread, a single leg — is not the worker's spread."""
    if not legs or len(legs) != 2 or open_spread is None:
        return False
    try:
        short = float(open_spread["short_strike"])
        long = float(open_spread["long_strike"])
    except (KeyError, TypeError, ValueError):
        return False
    if abs(short - long) != SPREAD_WIDTH:
        return False
    kind = open_spread.get("kind")
    expiry = open_spread.get("expiry")
    strikes = set()
    for leg in legs:
        leg_kind, strike = _leg_kind_strike(leg.get("symbol", ""))
        if strike is None or (kind is not None and leg_kind != kind):
            return False
        if expiry is not None and _expiry_from_symbol(str(leg.get("symbol", ""))) != expiry:
            return False
        strikes.add(strike)
    return strikes == {short, long}


class RoundTripCounter:
    """Count completed round-trips for the daily cap — the worker's
    OWN $5-wide vertical spreads only.

    The old code counted ANY open -> flat transition of whatever
    position_value_and_basis() returned. That misfired twice on
    2026-11-16: the Nov 16 iron condors closing pre-market counted
    (their unpaired legs fall back to 'all legs', so they read as a
    position), and a transient empty positions read counted too —
    3/3 by 07:36 PT on 1 real round-trip, sidelining the worker
    until a manual restart. Two guards now apply: (1) a poll only
    counts as 'holding' when the legs are exactly the tracked
    spread — condor legs and other spreads never arm the counter.
    (2) a round-trip completes only after 2 consecutive polls with
    the own spread gone, so one empty read cannot count. Only the
    worker's own spread can arm the counter: a manual spread closing,
    an iron condor expiring, or a spread orphaned by a restart never
    counts. Undercounting stays possible (a spread that opens and
    closes within one poll, or a close while the worker is down) —
    the safe direction for a cap.
    """

    def __init__(self):
        self.holding_own = False
        self.flat_polls = 0

    def reset(self):
        self.holding_own = False
        self.flat_polls = 0

    def poll(self, legs, open_spread):
        """Feed one poll's legs + tracked spread. Returns True when a
        round-trip just completed."""
        if _legs_are_own_spread(legs, open_spread):
            self.holding_own = True
            self.flat_polls = 0
            return False
        if not self.holding_own:
            return False
        self.flat_polls += 1
        if self.flat_polls < 2:
            return False
        self.holding_own = False
        self.flat_polls = 0
        return True


def _is_stretch_shape(symbols, today):
    """True when 2 symbols form a stretch entry: a $5-wide vertical —
    two legs, same expiry, same kind (both puts or both calls),
    strikes SPREAD_WIDTH apart. Paper DTE: the expiry must fall in
    today..today+7 (a bucket stretch targets its entry day's expiry,
    which holiday roll-forward can push up to ~a week out, e.g.
    placed Wed Dec 23 for Mon Dec 28; the day order itself dies at
    that day's close)."""
    if len(symbols) != 2:
        return False
    kinds = set()
    strikes = set()
    expiries = set()
    for s in symbols:
        exp = _expiry_from_symbol(s)
        if exp is None or not (today <= exp <= today + timedelta(days=7)):
            return False
        expiries.add(exp)
        kind, strike = _leg_kind_strike(s)
        if kind is None:
            return False
        kinds.add(kind)
        strikes.add(strike)
    if len(kinds) != 1 or len(strikes) != 2 or len(expiries) != 1:
        return False
    return abs(max(strikes) - min(strikes)) == SPREAD_WIDTH


_ORPHAN_STRETCH_CANCEL_TRIED = set()


def cancel_orphaned_stretch_orders(account):
    """Cancel a stretch entry left working after its trade closed in
    a previous process. The tracked-state cleanup in run_once only
    knows orders this process placed, so a restart orphans the
    stretch: Dec 1, 2026, the 7380/7375 bull put's $3.50 stretch
    stayed working after its $0.50 take-profit GTC filled, because
    the 08:46 push restarted the worker and the no-adoption rule
    meant the new process never tracked the trade. Runs on
    confirmed-flat polls only. A stretch is a day credit order at
    exactly STRETCH_CREDIT for a 2-leg $5-wide SPXW vertical
    expiring today..today+7. It is cancelled only when nothing else
    references its legs: no open position holds them and no other
    working order does — a still-working primary means the trade
    may still fill, and an open position means the stretch is a
    live second-chance entry. Tradier does not echo order tags in
    the orders feed (verified Dec 1, 2026 — the feed has no "tag"
    key), so the shape + price + no-other-reference checks are the
    scoping. A manual day order at exactly $4.90 for the same shape
    with no position and no other order on its legs would also be
    cancelled; the user does not place those, and every cancel is
    logged with the order id."""
    try:
        pending = get_pending_orders(account)
    except Exception as exc:  # noqa: BLE001 - retry next poll
        log("orphan-stretch sweep: pending orders read failed (%s)" % exc)
        return
    try:
        positions = get_positions(account)
    except Exception as exc:  # noqa: BLE001 - retry next poll
        log("orphan-stretch sweep: positions read failed (%s), skipping" % exc)
        return
    held = set()
    for p in positions:
        sym = str(p.get("symbol", ""))
        if sym.startswith("SPXW"):
            held.add(sym)
    today = datetime.now(TZ).date()
    for order in pending:
        if order.get("type") != "credit":
            continue
        if order.get("duration") != "day":
            continue
        try:
            price = float(order.get("price"))
        except (TypeError, ValueError):
            continue
        if abs(price - STRETCH_CREDIT) > 0.005:
            continue
        symbols = order.get("symbols") or set()
        if not _is_stretch_shape(symbols, today):
            continue
        if symbols & held:
            continue
        # Another working order on the same legs (the primary) means
        # the trade may still fill — leave the stretch alone.
        if any(str(o.get("id")) != str(order.get("id"))
               and (o.get("symbols") or set()) == symbols
               for o in pending):
            continue
        order_id = str(order["id"])
        if order_id in _ORPHAN_STRETCH_CANCEL_TRIED:
            continue
        _ORPHAN_STRETCH_CANCEL_TRIED.add(order_id)
        try:
            cancel_order(account, order["id"])
            log("orphan-stretch sweep: cancelled stretch order %s "
                "(no position, no other order on its legs)" % order["id"])
        except Exception as exc:  # noqa: BLE001 - retry is pointless, it is gone or refused
            log("orphan-stretch sweep: cancel of order %s refused (%s)"
                % (order["id"], exc))


def _spread_legs_for_entry(entry, expiry):
    """(side, symbol, qty) tuples for a credit vertical from a tracked
    entry dict — the same construction select_spread uses, so the
    stretch placed after the primary fills is the identical spread."""
    side = "P" if entry["kind"] == "put" else "C"
    return [
        ("sell_to_open", option_symbol(expiry, entry["short_strike"], side), ENTRY_CONTRACTS),
        ("buy_to_open", option_symbol(expiry, entry["long_strike"], side), ENTRY_CONTRACTS),
    ]


def bucket_expiry(today, dte, expirations):
    """Expiry for bucket `dte` on entry day `today`: the NEXT listed
    Tradier expiration on or after `dte` calendar days out. Weekend/
    holiday target days roll forward to the next expiry (e.g. Wed
    Dec 23, 2026: 2 DTE and 3 DTE both land Mon Dec 28), so buckets
    may share an expiry. Returns None only when no listed expiry
    exists on/after the target day."""
    target = today + timedelta(days=dte)
    later = [e for e in expirations if e >= target]
    return min(later) if later else None


def enabled_dtes():
    """DTE buckets enabled by env toggles, in order."""
    return [d for d in (1, 2, 3) if ENABLE_DTE.get(d)]


def hard_exit_due(now, expiry):
    """Hard exit fires 12:57 p.m. PT on the expiry day only — never on
    the entry day of a 1/2/3 DTE spread held overnight. A spread still
    listed after its expiry day (settlement lag) is due immediately."""
    if expiry is None:
        return False
    if now.date() > expiry:
        return True
    return now.date() == expiry and now.time() >= HARD_EXIT


class Bucket:
    """State for one DTE bucket. Mirrors the live worker's single
    position state, one instance per DTE, so each bucket holds at
    most one open spread. Entries this process placed, plus spreads
    adopted on startup from filled tagged orders, are tracked."""

    def __init__(self, dte):
        self.dte = dte
        self.working_entry = None    # primary entry order dict
        self.stretch_entry = None    # stretch entry order dict
        self.primary_filled = False  # sticky fill flags, as in live
        self.stretch_filled = False
        self.breakeven_active = False
        self.gtc_is_breakeven = False
        self.stretch_place_blocked = False
        self.working_gtc = None
        self.own_entries = []        # every entry this run placed
        self.orphan_gtcs = {}        # duplicate-spread GTC ids by key
        self.open_spread = None      # tracked open spread entry dict
        self.flat_polls = 0          # 2-poll flat confirmation, as live
        self.rt_counter = RoundTripCounter()
        self.last_skip_log_date = None
        self.last_status = "flat"

    @property
    def label(self):
        return "%dDTE" % self.dte


def _entry_strikes(entry):
    if not entry:
        return set()
    return {float(entry["short_strike"]), float(entry["long_strike"])}


def _poll_ctx(account):
    """Per-poll shared reads, fetched lazily once: trend, expirations,
    SPX, 5-min direction, and the held-strike set for leg-collision
    avoidance. The held set starts from account positions plus the
    strikes of every bucket's tracked/working entries, and grows as
    entries are placed this poll, so two buckets cannot select the
    same strikes in the same poll before either fills."""
    return {"account": account, "trend": None, "trend_read": False,
            "dir5": None, "dir5_read": False, "expirations": None,
            "spx": None, "held": None, "sweep_done": False,
            "no_trend_logged": False,
            # One position per actual expiry: expiry -> claiming bucket
            # label, recorded as entries are placed this poll.
            "expiry_claims": {},
            # Expiries claimed by filled tagged positions no bucket
            # tracks (restart); None until read, False = read failed.
            "tagged_claims": None, "tagged_claims_read": False}


def _ctx_trend(ctx):
    if not ctx["trend_read"]:
        ctx["trend"] = trend_direction()
        ctx["trend_read"] = True
    return ctx["trend"]


def _ctx_dir5(ctx):
    if not ctx["dir5_read"]:
        ctx["dir5"] = trend_direction_5m()
        ctx["dir5_read"] = True
    return ctx["dir5"]


def _ctx_expirations(ctx):
    if ctx["expirations"] is None:
        ctx["expirations"] = get_expirations()
    return ctx["expirations"]


def _ctx_spx(ctx):
    if ctx["spx"] is None:
        ctx["spx"] = get_spx_price()
    return ctx["spx"]


def _ctx_held(ctx, buckets):
    if ctx["held"] is None:
        held = held_spxw_strikes(ctx["account"])
        for b in buckets.values():
            held |= _entry_strikes(b.open_spread)
            held |= _entry_strikes(b.working_entry)
            held |= _entry_strikes(b.stretch_entry)
        ctx["held"] = held
    return ctx["held"]


def _entry_symbols(entry):
    if not entry or not entry.get("expiry"):
        return set()
    side = "P" if entry.get("kind") == "put" else "C"
    return {option_symbol(entry["expiry"], entry["short_strike"], side),
            option_symbol(entry["expiry"], entry["long_strike"], side)}


def _tagged_position_claims(account, buckets):
    """Expiries claimed by this worker's filled tagged entry orders
    whose legs are still held but which no bucket tracks — the
    restart case (bucket attribution lost, expiry still claimed, so
    no bucket enters a second spread on it). Manual/other-worker
    positions carry no such order and never claim an expiry here.
    A filled order whose legs are no longer held claims nothing, so
    re-entry after a close is allowed."""
    tracked = set()
    for b in buckets.values():
        for attr in ("open_spread", "working_entry", "stretch_entry"):
            tracked |= _entry_symbols(getattr(b, attr, None))
    held_symbols = {str(p.get("symbol")) for p in get_positions(account)}
    if not held_symbols:
        return set()
    data = api_get("/v1/accounts/%s/orders?includeTags=true" % account)
    orders_obj = data.get("orders")
    if not isinstance(orders_obj, dict):
        return set()
    orders = orders_obj.get("order")
    if orders is None:
        return set()
    if isinstance(orders, dict):
        orders = [orders]
    claims = set()
    for order in orders:
        if (order.get("status") != "filled" or order.get("type") != "credit"
                or order.get("tag") != ORDER_TAG):
            continue
        legs = order.get("leg")
        if isinstance(legs, dict):
            legs = [legs]
        symbols = {str(leg.get("option_symbol")) for leg in (legs or [])}
        symbols.discard("None")
        if symbols & tracked:
            continue
        if symbols & held_symbols:
            for sym in symbols:
                expiry = _expiry_from_symbol(sym)
                if expiry is not None:
                    claims.add(expiry)
    return claims


def _orders_feed(account):
    """All recent orders with tags (includeTags=true), as a list."""
    data = api_get("/v1/accounts/%s/orders?includeTags=true" % account)
    orders_obj = data.get("orders")
    if not isinstance(orders_obj, dict):
        return []
    orders = orders_obj.get("order")
    if orders is None:
        return []
    if isinstance(orders, dict):
        orders = [orders]
    return orders


def _order_legs(order):
    legs = order.get("leg")
    if isinstance(legs, dict):
        legs = [legs]
    return legs or []


def adopt_open_spreads(account, buckets, today=None):
    """Restart adoption (Dec 31, 2026): adopt still-held spreads this
    worker opened before a restart, so TP/flip/hard-exit management
    resumes instead of orphaning them.

    A spread is adopted only when ALL hold: a FILLED credit order
    tagged ORDER_TAG opened it (sell_to_open + buy_to_open, same
    kind/expiry, strikes SPREAD_WIDTH apart, expiry today or later),
    and both legs are still held in the account with opposite equal
    quantities. Manual/other-worker spreads have no such order and
    are never adopted. Each adopted spread goes to the lowest free
    bucket (1DTE first; extra duplicate spreads append to that
    bucket's own_entries for the backstop path). A working debit
    close on the exact adopted legs — tagged or manual — is adopted
    as bucket.working_gtc so no duplicate take-profit is placed; with
    none working, the normal poll places the 50% TP. Returns the
    number adopted. Read failures raise; the caller logs and the
    tagged-claim check still blocks re-entry on the expiry."""
    today = today or datetime.now(TZ).date()
    positions = {str(p.get("symbol")): p for p in get_positions(account)}
    orders = _orders_feed(account)
    # Working debit closes by exact leg-symbol set (TP adoption).
    working_closes = {}
    for order in orders:
        if order.get("status") not in ("pending", "open"):
            continue
        if order.get("type") != "debit":
            continue
        symbols = frozenset(str(l.get("option_symbol"))
                            for l in _order_legs(order))
        if len(symbols) == 2:
            working_closes.setdefault(symbols, order.get("id"))
    adopted = 0
    seen = set()
    for order in orders:
        if (order.get("status") != "filled" or order.get("type") != "credit"
                or order.get("tag") != ORDER_TAG):
            continue
        legs = _order_legs(order)
        if len(legs) != 2:
            continue
        by_side = {l.get("side"): str(l.get("option_symbol")) for l in legs}
        short_sym = by_side.get("sell_to_open")
        long_sym = by_side.get("buy_to_open")
        if not short_sym or not long_sym:
            continue
        key = frozenset((short_sym, long_sym))
        if key in seen:
            continue  # primary+stretch fills of one spread
        s_kind, s_strike = _leg_kind_strike(short_sym)
        l_kind, l_strike = _leg_kind_strike(long_sym)
        expiry = _expiry_from_symbol(short_sym)
        if (s_kind is None or s_kind != l_kind or expiry is None
                or expiry != _expiry_from_symbol(long_sym)
                or expiry < today
                or abs(s_strike - l_strike) != SPREAD_WIDTH
                or not short_sym.startswith("SPXW")):
            continue
        short_pos = positions.get(short_sym)
        long_pos = positions.get(long_sym)
        if not short_pos or not long_pos:
            continue  # already closed; claims nothing, adopt nothing
        try:
            s_qty = float(short_pos.get("quantity", 0))
            l_qty = float(long_pos.get("quantity", 0))
        except (TypeError, ValueError):
            continue
        if not (s_qty < 0 < l_qty and abs(s_qty) == abs(l_qty)):
            continue
        seen.add(key)
        entry = {
            "id": order.get("id"),
            "direction": "bull" if s_kind == "put" else "bear",
            "short_strike": int(s_strike),
            "long_strike": int(l_strike),
            "kind": s_kind,
            "expiry": expiry,
            "adopted": True,
        }
        bucket = None
        for dte in sorted(buckets):
            if buckets[dte].open_spread is None:
                bucket = buckets[dte]
                break
        if bucket is None:
            bucket = buckets[sorted(buckets)[0]]
            entry["dte"] = bucket.dte
            bucket.own_entries.append(entry)
            log("adopted duplicate spread %s/%s %s exp %s into %s "
                "backstop (all buckets occupied)"
                % (entry["short_strike"], entry["long_strike"], s_kind,
                   expiry, bucket.label))
            adopted += 1
            continue
        entry["dte"] = bucket.dte
        bucket.open_spread = entry
        bucket.working_entry = entry
        bucket.primary_filled = True
        # Never place a fresh stretch entry for an adopted spread.
        bucket.stretch_place_blocked = True
        bucket.flat_polls = 0
        bucket.own_entries.append(entry)
        tp_id = working_closes.get(key)
        if tp_id is not None:
            bucket.working_gtc = tp_id
        log("adopted open spread %s/%s %s exp %s x%d into %s "
            "(filled tagged order %s); %s"
            % (entry["short_strike"], entry["long_strike"], s_kind,
               expiry, int(abs(s_qty)), bucket.label, order.get("id"),
               ("working TP %s adopted, no duplicate placed" % tp_id)
               if tp_id is not None else
               "no working TP, poll will place 50% TP"))
        adopted += 1
    if not adopted:
        log("adoption: no open tagged spreads to adopt")
    return adopted


def _ctx_tagged_claims(ctx, buckets):
    """Tagged-position expiry claims for this poll, read lazily once.
    Returns a set, or False when the read failed (entry must skip:
    an unread feed cannot prove the expiry is unclaimed)."""
    if not ctx["tagged_claims_read"]:
        ctx["tagged_claims_read"] = True
        try:
            ctx["tagged_claims"] = _tagged_position_claims(
                ctx["account"], buckets)
        except Exception as exc:  # noqa: BLE001 - stay safe, skip entry
            log("tagged-position claim check failed (%s), entry skipped "
                "this poll" % exc)
            ctx["tagged_claims"] = False
    return ctx["tagged_claims"]


def _expiry_claim_reason(account, bucket, buckets, ctx, expiry):
    """Why `expiry` is already claimed for another spread, or None
    when this bucket may enter it. Buckets are polled lowest-first,
    so the lowest-numbered bucket wins a shared roll-forward
    expiry; any other bucket's open/working entry, an entry placed
    earlier this poll, or an untracked filled tagged position
    (restart) claims the expiry against this bucket."""
    for dte in sorted(buckets):
        other = buckets[dte]
        if other is bucket:
            continue
        for attr in ("open_spread", "working_entry", "stretch_entry"):
            entry = getattr(other, attr, None)
            if entry is not None and entry.get("expiry") == expiry:
                return "%s %s" % (other.label,
                                  attr.replace("_", " "))
    claimer = ctx["expiry_claims"].get(expiry)
    if claimer is not None and claimer != bucket.label:
        return "%s entry placed this poll" % claimer
    tagged = _ctx_tagged_claims(ctx, buckets)
    if tagged is False:
        return "claim check unavailable"
    if expiry in tagged:
        return "existing tagged position on this expiry"
    return None


def _manage_bucket(account, bucket, buckets, now, cap, ctx):
    """One poll for one bucket. Mirrors the live worker's loop body,
    scoped to this bucket's expiry/state. `cap` is the per-bucket
    daily round-trip counter dict {"date": date,
    "counts": {dte: int}}."""
    today = now.date()
    label = bucket.label
    # Duplicate-entry backstop identity recovery, as in live: if the
    # tracked spread is gone but an entry this run placed (this
    # bucket) still has an open position, manage that spread instead
    # of going flat and entering on top of it.
    if bucket.open_spread is None:
        _kept = []
        for _entry in list(bucket.own_entries):
            if _entry is bucket.working_entry:
                _kept.append(_entry)
                continue
            _b, _c, _lgs = position_value_and_basis(account, entry=_entry)
            if _lgs:
                _kept.append(_entry)
                if bucket.open_spread is None:
                    bucket.open_spread = _entry
                    log("%s: managing untracked own spread %s/%s exp %s (duplicate entry)"
                        % (label, _entry["short_strike"], _entry["long_strike"],
                           _entry.get("expiry")))
        bucket.own_entries = _kept
    buyback, credit, legs = position_value_and_basis(
        account, entry=bucket.open_spread or bucket.working_entry)
    if bucket.rt_counter.poll(legs, bucket.open_spread):
        cap["counts"][bucket.dte] = cap["counts"].get(bucket.dte, 0) + 1
        log("%s: round-trip completed; %d/%d today (this bucket)"
            % (label, cap["counts"][bucket.dte], MAX_ROUND_TRIPS_PER_DAY))
    if legs:
        bucket.flat_polls = 0
        bucket.last_status = "open %d legs pnl %.2f" % (len(legs), credit - buyback)
        # Sticky fill flags, verified by real order status (Fix B).
        if bucket.working_entry is not None and not order_still_pending(account, bucket.working_entry["id"]):
            if order_status(account, bucket.working_entry["id"]) == "filled":
                bucket.primary_filled = True
        if bucket.stretch_entry is not None and not order_still_pending(account, bucket.stretch_entry["id"]):
            if order_status(account, bucket.stretch_entry["id"]) == "filled":
                bucket.stretch_filled = True
        position_contracts = max(abs(int(leg["quantity"])) for leg in legs)
        if bucket.open_spread is None:
            bucket.open_spread = bucket.working_entry or bucket.stretch_entry
        expiry = (bucket.open_spread or {}).get("expiry")
        if expiry is not None:
            ctx["expiry_claims"].setdefault(expiry, label)
        # 5-min trend-flip exit, per bucket, any day the position is
        # held (including days after entry and adopted spreads).
        # _ctx_dir5 reads the 5-min EMA alone, so this fires even
        # while the 15-min EMA still agrees with the entry direction
        # (Dec 31, 2026 user pick, 1DTE live only).
        _pos_entry = bucket.open_spread or bucket.working_entry or bucket.stretch_entry
        _pos_dir = _pos_entry.get("direction") if _pos_entry else None
        if _pos_dir in ("bull", "bear"):
            _dir5 = _ctx_dir5(ctx)
            if _dir5 is not None and _dir5 != _pos_dir:
                log("%s: 5-min trend flip: position is %s, 5-min EMA now %s — closing"
                    % (label, _pos_dir, _dir5))
                if bucket.stretch_entry is not None and not bucket.stretch_filled:
                    if cancel_confirmed(account, bucket.stretch_entry["id"]):
                        log("%s: stretch entry order %s cancelled (trend flip)"
                            % (label, bucket.stretch_entry["id"]))
                        bucket.stretch_entry = None
                if bucket.working_entry is not None and not bucket.primary_filled:
                    if cancel_confirmed(account, bucket.working_entry["id"]):
                        log("%s: entry order %s cancelled (trend flip)"
                            % (label, bucket.working_entry["id"]))
                        bucket.working_entry = None
                close_position(account, legs, "5-min trend flip (%s)" % label,
                               entry=_pos_entry)
                bucket.working_gtc = None
                return
        # Stretch placement: only after this bucket's primary fills,
        # never after 12:00, attempted once if blocked. Same legs and
        # expiry as the primary.
        if (ENABLE_STRETCH and bucket.primary_filled and bucket.stretch_entry is None
                and not bucket.stretch_filled
                and not bucket.stretch_place_blocked
                and now.time() < ENTRY_END):
            _stretch_entry = bucket.open_spread or bucket.working_entry
            if _stretch_entry is not None:
                _stretch_legs = _spread_legs_for_entry(
                    _stretch_entry, _stretch_entry["expiry"])
                _resp = place_order(account, "credit", STRETCH_CREDIT,
                                    _stretch_legs,
                                    exclude_order_id=(bucket.working_entry["id"]
                                                      if bucket.working_entry is not None
                                                      else None))
                if _resp.get("blocked"):
                    bucket.stretch_place_blocked = True
                    log("%s: stretch entry blocked, continuing with primary only" % label)
                elif _resp.get("dry_run"):
                    pass
                else:
                    _order2 = _resp.get("order", _resp)
                    bucket.stretch_entry = {
                        "id": _order2.get("id"),
                        "direction": _stretch_entry["direction"],
                        "short_strike": _stretch_entry["short_strike"],
                        "long_strike": _stretch_entry["long_strike"],
                        "kind": _stretch_entry["kind"],
                        "expiry": _stretch_entry["expiry"],
                        "dte": bucket.dte,
                    }
                    bucket.own_entries.append(bucket.stretch_entry)
                    log("%s: stretch entry order %s placed at %.2f (primary filled)"
                        % (label, bucket.stretch_entry["id"], STRETCH_CREDIT))
        # Window end with a position open: cancel still-working entry
        # orders (they are pending new entries, not part of the open
        # position). The open position keeps being managed.
        if now.time() >= ENTRY_END:
            if bucket.working_entry is not None and not bucket.primary_filled:
                if cancel_confirmed(account, bucket.working_entry["id"]):
                    log("%s: entry order %s cancelled, window ended (position open)"
                        % (label, bucket.working_entry["id"]))
                    bucket.working_entry = None
                else:
                    log("%s: entry order %s still working at window end (position open), keeping it tracked"
                        % (label, bucket.working_entry["id"]))
            if bucket.stretch_entry is not None and not bucket.stretch_filled:
                if cancel_confirmed(account, bucket.stretch_entry["id"]):
                    log("%s: stretch entry order %s cancelled, window ended (position open)"
                        % (label, bucket.stretch_entry["id"]))
                    bucket.stretch_entry = None
                else:
                    log("%s: stretch entry order %s still working at window end (position open), keeping it tracked"
                        % (label, bucket.stretch_entry["id"]))
        # BOTH entry orders filled (>=2x ENTRY_CONTRACTS, Fix A): breakeven
        # GTC for all contracts at the average credit, verified basis.
        if (bucket.primary_filled and bucket.stretch_filled
                and position_contracts >= 2 * ENTRY_CONTRACTS and not bucket.breakeven_active):
            _gtc_clear = True
            if bucket.working_gtc is not None and not bucket.gtc_is_breakeven:
                if cancel_confirmed(account, bucket.working_gtc):
                    log("%s: take-profit GTC %s cancelled for breakeven close"
                        % (label, bucket.working_gtc))
                    bucket.working_gtc = None
                else:
                    log("%s: take-profit GTC %s still working, breakeven close will retry next poll"
                        % (label, bucket.working_gtc))
                    _gtc_clear = False
            if _gtc_clear:
                _b, _c, _legs = verified_basis(
                    account, bucket.open_spread or bucket.working_entry)
                if _legs is None:
                    log("%s: breakeven close skipped this poll (basis not verified)" % label)
                    breakeven_gtc = None
                else:
                    breakeven_gtc = place_breakeven_gtc(account, _legs, _c)
                if breakeven_gtc is not None:
                    bucket.working_gtc = breakeven_gtc
                    bucket.gtc_is_breakeven = True
                    bucket.breakeven_active = True
                    log("%s: breakeven mode: both entries filled, closing %d contracts at average credit %.2f"
                        % (label, position_contracts, _c / (position_contracts * 100.0)))
                else:
                    log("%s: breakeven GTC blocked, will retry next poll" % label)
        # Standing GTC take-profit, verified by order id each poll and
        # re-placed if it vanished. Breakeven mode re-places breakeven.
        if bucket.working_gtc is not None and not gtc_order_working(account, bucket.working_gtc):
            log("%s: tracked GTC %s no longer working, will re-place"
                % (label, bucket.working_gtc))
            bucket.working_gtc = None
            bucket.gtc_is_breakeven = False
        if bucket.working_gtc is None:
            if bucket.breakeven_active:
                _b, _c, _legs = verified_basis(
                    account, bucket.open_spread or bucket.working_entry)
                if _legs is not None:
                    bucket.working_gtc = place_breakeven_gtc(account, _legs, _c)
                bucket.gtc_is_breakeven = bucket.working_gtc is not None
            else:
                bucket.working_gtc = place_gtc_take_profit(account, legs, credit)
                bucket.gtc_is_breakeven = False
        # Backstop: any OTHER open own spread in this bucket (duplicate
        # entry) gets a GTC, the guarded 50% fallback, and its expiry
        # -day hard exit. Manual/other-bucket spreads never touched.
        for _entry in list(bucket.own_entries):
            if (bucket.open_spread is not None
                    and _entry["short_strike"] == bucket.open_spread["short_strike"]
                    and _entry["long_strike"] == bucket.open_spread["long_strike"]
                    and _entry.get("kind") == bucket.open_spread.get("kind")
                    and _entry.get("expiry") == bucket.open_spread.get("expiry")):
                continue
            _b, _c, _legs = position_value_and_basis(account, entry=_entry)
            if not _legs:
                continue
            _key = (_entry["short_strike"], _entry["long_strike"],
                    _entry["kind"], _entry.get("expiry"))
            _gtc = bucket.orphan_gtcs.get(_key)
            if _gtc is not None and not gtc_order_working(account, _gtc):
                log("%s: orphan GTC %s no longer working, will re-place" % (label, _gtc))
                _gtc = None
            if _gtc is None:
                _gtc = place_gtc_take_profit(account, _legs, _c)
                bucket.orphan_gtcs[_key] = _gtc
            if _c > 0 and _b <= PROFIT_TARGET_FRACTION * _c:
                if fallback_exit_allowed(
                        account, _entry,
                        _gtc is not None and gtc_order_working(account, _gtc),
                        _b, _c, PROFIT_TARGET_FRACTION, True):
                    log("%s: profit target hit on duplicate spread %s/%s: buyback %.2f on credit %.2f"
                        % (label, _entry["short_strike"], _entry["long_strike"], _b, _c))
                    close_position(account, _legs,
                                   "50%% profit target (duplicate spread %s)" % label,
                                   entry=_entry)
                    bucket.orphan_gtcs.pop(_key, None)
                    continue
            if hard_exit_due(now, _entry.get("expiry")):
                log("%s: hard exit: closing duplicate spread %s/%s exp %s"
                    % (label, _entry["short_strike"], _entry["long_strike"],
                       _entry.get("expiry")))
                close_position(account, _legs,
                               "hard exit (duplicate spread %s)" % label,
                               entry=_entry)
                bucket.orphan_gtcs.pop(_key, None)
        # HARD EXIT: 12:57 p.m. PT on the expiry day only.
        if hard_exit_due(now, expiry):
            log("%s: hard exit: closing open spread exp %s" % (label, expiry))
            close_position(account, legs, "hard exit expiry day (%s)" % label,
                           entry=bucket.open_spread or bucket.working_entry)
            bucket.working_gtc = None
            return
        # Guarded 50% profit-target fallback (GTC normally fills first).
        if credit > 0 and buyback <= PROFIT_TARGET_FRACTION * credit:
            if fallback_exit_allowed(
                    account, bucket.open_spread or bucket.working_entry,
                    bucket.working_gtc is not None and gtc_order_working(account, bucket.working_gtc),
                    buyback, credit, PROFIT_TARGET_FRACTION, True):
                log("%s: profit target hit: buyback %.2f on credit %.2f"
                    % (label, buyback, credit))
                close_position(account, legs, "50%% profit target (%s)" % label,
                               entry=bucket.open_spread or bucket.working_entry)
                bucket.working_gtc = None
            return
        return
    # Flat for this bucket: 2 consecutive flat polls before cleanup or
    # entry, so one empty positions read cannot orphan a live spread.
    bucket.flat_polls += 1
    bucket.last_status = "flat"
    if bucket.flat_polls < 2:
        return
    _just_closed = (bucket.open_spread is not None or bucket.primary_filled
                    or bucket.stretch_filled)
    bucket.open_spread = None
    if bucket.working_gtc is not None:
        try:
            cancel_order(account, bucket.working_gtc)
            log("%s: tracked GTC %s cancelled (spread gone)"
                % (label, bucket.working_gtc))
        except Exception as exc:  # noqa: BLE001 - best effort
            log("%s: tracked GTC %s cancel failed (%s), ignoring"
                % (label, bucket.working_gtc, exc))
        bucket.working_gtc = None
    bucket.breakeven_active = False
    bucket.gtc_is_breakeven = False
    bucket.primary_filled = False
    bucket.stretch_filled = False
    bucket.stretch_place_blocked = False
    if _just_closed:
        if bucket.working_entry is not None:
            if cancel_confirmed(account, bucket.working_entry["id"]):
                log("%s: entry order %s cancelled (spread gone)"
                    % (label, bucket.working_entry["id"]))
                bucket.working_entry = None
            else:
                log("%s: entry order %s still working (spread gone), keeping it tracked"
                    % (label, bucket.working_entry["id"]))
        if bucket.stretch_entry is not None:
            if cancel_confirmed(account, bucket.stretch_entry["id"]):
                log("%s: stretch entry order %s cancelled (spread gone)"
                    % (label, bucket.stretch_entry["id"]))
                bucket.stretch_entry = None
            else:
                log("%s: stretch entry order %s still working (spread gone), keeping it tracked"
                    % (label, bucket.stretch_entry["id"]))
    # Orphan-stretch sweep once per poll (any confirmed-flat bucket).
    if not ctx["sweep_done"]:
        ctx["sweep_done"] = True
        cancel_orphaned_stretch_orders(account)
    in_window = ENTRY_START <= now.time() < ENTRY_END
    if bucket.working_entry is not None and not in_window:
        if cancel_confirmed(account, bucket.working_entry["id"]):
            log("%s: entry order %s cancelled, window ended"
                % (label, bucket.working_entry["id"]))
            bucket.working_entry = None
        else:
            log("%s: entry order %s still working at window end, keeping it tracked"
                % (label, bucket.working_entry["id"]))
    if bucket.stretch_entry is not None and not in_window:
        if cancel_confirmed(account, bucket.stretch_entry["id"]):
            log("%s: stretch entry order %s cancelled, window ended"
                % (label, bucket.stretch_entry["id"]))
            bucket.stretch_entry = None
        else:
            log("%s: stretch entry order %s still working at window end, keeping it tracked"
                % (label, bucket.stretch_entry["id"]))
    if not in_window:
        return
    if not ENABLE_DTE.get(bucket.dte):
        return
    # Per-bucket daily cap: cancel this bucket's working entries and
    # place no new ones; other buckets are unaffected.
    if cap["counts"].get(bucket.dte, 0) >= MAX_ROUND_TRIPS_PER_DAY:
        for _attr in ("working_entry", "stretch_entry"):
            _e = getattr(bucket, _attr)
            if _e is not None and cancel_confirmed(account, _e["id"]):
                log("%s: entry order %s cancelled, daily cap reached"
                    % (label, _e["id"]))
                setattr(bucket, _attr, None)
        log("%s: daily cap reached (%d/%d round-trips this bucket), "
            "no new entries today"
            % (label, cap["counts"].get(bucket.dte, 0),
               MAX_ROUND_TRIPS_PER_DAY))
        return
    direction, ema_fast, ema_slow = _ctx_trend(ctx)
    if direction is None:
        if not ctx["no_trend_logged"]:
            ctx["no_trend_logged"] = True
            log("no trend (EMA %d %s / EMA %d %s), skipping entries"
                % (EMA_FAST,
                   ("%.2f" % ema_fast) if ema_fast is not None else "?",
                   EMA_SLOW,
                   ("%.2f" % ema_slow) if ema_slow is not None else "?"))
        return
    expiry = bucket_expiry(today, bucket.dte, _ctx_expirations(ctx))
    if expiry is None:
        if bucket.last_skip_log_date != today:
            bucket.last_skip_log_date = today
            log("%s: no listed expiry on/after %d calendar day(s) out (%s), skipping bucket today"
                % (label, bucket.dte,
                   (today + timedelta(days=bucket.dte)).isoformat()))
        return
    # One position per actual expiry: when buckets roll forward to a
    # shared expiry, only the lowest-numbered bucket may hold/enter
    # it. A losing bucket skips, and any working entry it already
    # has on the claimed expiry is cancelled so it cannot fill as a
    # second spread.
    _claim = _expiry_claim_reason(account, bucket, buckets, ctx, expiry)
    if _claim is not None:
        for _attr in ("working_entry", "stretch_entry"):
            _e = getattr(bucket, _attr)
            if _e is not None and _e.get("expiry") == expiry:
                if cancel_confirmed(account, _e["id"]):
                    log("%s: entry order %s cancelled, expiry %s claimed "
                        "by %s" % (label, _e["id"], expiry, _claim))
                    setattr(bucket, _attr, None)
                else:
                    log("%s: entry order %s still working on claimed "
                        "expiry %s, keeping it tracked"
                        % (label, _e["id"], expiry))
        log("%s: skipping entry: expiry %s already claimed (%s), one "
            "position per expiry" % (label, expiry, _claim))
        return
    try:
        spx = _ctx_spx(ctx)
    except Exception as exc:  # noqa: BLE001 - retry next poll
        log("SPX price unavailable (%s), skipping" % exc)
        return
    chain = get_chain(expiry)
    if not chain:
        log("%s: no chain data for %s, skipping" % (label, expiry))
        return
    held = _ctx_held(ctx, buckets)
    selected, reason = select_spread(spx, direction, chain, expiry, held)
    if selected is None:
        log("%s: no %s spread: %s (SPX %.2f)" % (label, direction, reason, spx))
        return
    short_strike, long_strike, kind, spread_credit, spread_legs, mid_credit = selected
    # $0.70 cancel rule, as in live.
    if mid_credit is not None and mid_credit < CANCEL_CREDIT:
        if bucket.working_entry is not None:
            if cancel_confirmed(account, bucket.working_entry["id"]):
                log("%s: entry order %s cancelled, spread credit %.2f below %.2f"
                    % (label, bucket.working_entry["id"], mid_credit, CANCEL_CREDIT))
                bucket.working_entry = None
            else:
                log("%s: entry order %s still working, credit below %.2f, keeping it tracked"
                    % (label, bucket.working_entry["id"], CANCEL_CREDIT))
        if bucket.stretch_entry is not None:
            if cancel_confirmed(account, bucket.stretch_entry["id"]):
                log("%s: stretch entry order %s cancelled, spread credit %.2f below %.2f"
                    % (label, bucket.stretch_entry["id"], mid_credit, CANCEL_CREDIT))
                bucket.stretch_entry = None
            else:
                log("%s: stretch entry order %s still working, credit below %.2f, keeping it tracked"
                    % (label, bucket.stretch_entry["id"], CANCEL_CREDIT))
        log("%s: spread credit %.2f below %.2f, skipping entry"
            % (label, mid_credit, CANCEL_CREDIT))
        return
    # Keep a working entry only while trend, strikes and expiry match.
    _ref_entry = bucket.working_entry or bucket.stretch_entry
    if _ref_entry is not None:
        if (_ref_entry["direction"] != direction
                or _ref_entry["short_strike"] != short_strike
                or _ref_entry["long_strike"] != long_strike
                or _ref_entry.get("expiry") != expiry):
            _cancel_ok = True
            if bucket.working_entry is not None:
                if cancel_confirmed(account, bucket.working_entry["id"]):
                    log("%s: entry order %s cancelled, trend/strikes moved"
                        % (label, bucket.working_entry["id"]))
                    bucket.working_entry = None
                else:
                    log("%s: entry order %s still working, replacement skipped this poll"
                        % (label, bucket.working_entry["id"]))
                    _cancel_ok = False
            if bucket.stretch_entry is not None:
                if cancel_confirmed(account, bucket.stretch_entry["id"]):
                    log("%s: stretch entry order %s cancelled, trend/strikes moved"
                        % (label, bucket.stretch_entry["id"]))
                    bucket.stretch_entry = None
                else:
                    log("%s: stretch entry order %s still working, replacement skipped this poll"
                        % (label, bucket.stretch_entry["id"]))
                    _cancel_ok = False
            if not _cancel_ok:
                return
            bucket.primary_filled = False
            bucket.stretch_filled = False
        else:
            return  # same trend/strikes/expiry: leave working
    # No new entry while an UNTRACKED same-expiry credit order is
    # working (a pre-restart entry or a manual order for this
    # expiry); sibling buckets' tracked entries are excluded here
    # because the expiry-claim check above already arbitrates them.
    _tracked_ids = [getattr(_b, _attr, {}).get("id")
                    for _b in buckets.values()
                    for _attr in ("working_entry", "stretch_entry", "open_spread")
                    if getattr(_b, _attr, None)]
    _blocked_credit, _blocking_id = has_pending_credit_entry(
        account, expiry, exclude_ids=_tracked_ids)
    if _blocked_credit:
        log("%s: no entry: pending credit order %s for %s still working, skipping this poll"
            % (label, _blocking_id, expiry))
        return
    # VIX bump only if VIX_OFFSET env re-arms it; default 0 = mid.
    bump, _vix = vix_bump() if VIX_OFFSET else (0.0, None)
    if bump:
        spread_credit = round_nickel(spread_credit + bump)
    log("%s entry: SPX %.2f %s EMA %d %.2f / EMA %d %.2f, %s %d/%d %s exp %s "
        "primary limit %.2f x %d (stretch %.2f placed only after the primary fills)"
        % (label, spx, direction, EMA_FAST, ema_fast, EMA_SLOW, ema_slow,
           kind, short_strike, long_strike,
           "bull put" if kind == "put" else "bear call", expiry,
           spread_credit, ENTRY_CONTRACTS, STRETCH_CREDIT))
    # Claim this expiry for the rest of the poll before placing, so
    # a sibling bucket resolving to the same expiry skips even if
    # this placement is dry-run/blocked or fills instantly.
    ctx["expiry_claims"][expiry] = label
    resp = place_order(account, "credit", spread_credit, spread_legs)
    if resp.get("blocked") or resp.get("dry_run"):
        return
    order = resp.get("order", resp)
    bucket.working_entry = {
        "id": order.get("id"),
        "direction": direction,
        "short_strike": short_strike,
        "long_strike": long_strike,
        "kind": kind,
        "expiry": expiry,
        "dte": bucket.dte,
    }
    bucket.own_entries.append(bucket.working_entry)
    # Reserve these strikes for later buckets this poll.
    held |= _entry_strikes(bucket.working_entry)


def process_poll(account, buckets, now, cap):
    """One poll across all buckets. `buckets` maps DTE -> Bucket;
    `cap` is {"date": date|None, "counts": {dte: int}}, mutated in
    place. Weekday/window gating for entries is inside; open
    positions are managed whenever this is called (run_once skips
    weekends)."""
    today = now.date()
    if cap.get("date") != today:
        cap["date"] = today
        cap["counts"] = {d: 0 for d in buckets}
        for b in buckets.values():
            b.rt_counter.reset()
        log("round-trip counts reset for %s (cap %d/day per bucket)"
            % (today.isoformat(), MAX_ROUND_TRIPS_PER_DAY))
    ctx = _poll_ctx(account)
    for dte in sorted(buckets):
        _manage_bucket(account, buckets[dte], buckets, now, cap, ctx)
    try:
        spx_txt = "%.2f" % _ctx_spx(ctx)
    except Exception:
        spx_txt = "?"
    log("heartbeat: SPX %s | %s | round-trips %s"
        % (spx_txt,
           " | ".join("%s %s" % (buckets[d].label, buckets[d].last_status)
                      for d in sorted(buckets)),
           " ".join("%s %d/%d" % (buckets[d].label,
                                  cap["counts"].get(d, 0),
                                  MAX_ROUND_TRIPS_PER_DAY)
                    for d in sorted(buckets))))


def run_once():
    if not API_KEY:
        log("TRADIER_API_KEY is not set, exiting")
        return 1
    account = resolve_account()
    buckets = {d: Bucket(d) for d in (1, 2, 3)}
    log("account %s connected (LIVE host %s, trading %s, contracts %d/order, stretch %.2f, "
        "spread $%d, short %.1f%% OTM, EMA %d/%d 15-min+5-min entry, "
        "5-min flip exit, hard exit %s PT on expiry day, "
        "max %d round-trip(s)/day per bucket, buckets %s, VIX_OFFSET %.2f)"
        % (account, HOST, "ENABLED" if ENABLE_TRADING else "dry-run",
           ENTRY_CONTRACTS, STRETCH_CREDIT, SPREAD_WIDTH, OTM_PCT * 100,
           EMA_FAST, EMA_SLOW, HARD_EXIT.strftime("%H:%M"),
           MAX_ROUND_TRIPS_PER_DAY,
           ",".join("%dDTE=%s" % (d, "on" if ENABLE_DTE[d] else "off")
                    for d in (1, 2, 3)),
           VIX_OFFSET))
    try:
        adopt_open_spreads(account, buckets)
    except Exception as exc:  # noqa: BLE001 - claims still guard expiry
        log("adoption failed (%s); tagged-claim check still blocks "
            "re-entry on claimed expiries" % exc)
    last_pnl_day = {}
    cap = {"date": None, "counts": {d: 0 for d in buckets}}
    while True:
        try:
            now = datetime.now(TZ)
            if now.weekday() >= 5:
                time.sleep(POLL_SECONDS)
                continue
            for hour in (6, 8):
                if now.hour == hour and last_pnl_day.get(hour) != now.date():
                    pnl_snapshot(account, [b.open_spread or b.working_entry
                                           for b in buckets.values()])
                    last_pnl_day[hour] = now.date()
            process_poll(account, buckets, now, cap)
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            log("error: %s" % exc)
        time.sleep(POLL_SECONDS)
    return 0


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        if not API_KEY:
            log("TRADIER_API_KEY is not set, exiting")
            return 1
        account = resolve_account()
        pnl_snapshot(account)
        return 0
    return run_once()


if __name__ == "__main__":
    sys.exit(main())
