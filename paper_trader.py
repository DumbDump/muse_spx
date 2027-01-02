#!/usr/bin/env python3
"""SPX double-calendar paper trader for Railway.

Dec 16, 2026: reverted from XSP back to SPX (user instruction
"Change mode2 to spx", picked "Build SPX Mode 2, push after close").
This undoes the Dec 13 XSP conversion while keeping the Dec 14
walk-up entry (rescaled x10) and the Dec 15 stop fix. Strikes $50
each side of SPX nearest $5, conversion spreads $5-wide,
CONVERSION_BUFFER $5.30 (worst case +$0.30/share), all order prices
in $0.05 nickel increments. The XSP positions still open in the
paper account (unconverted 697P/707C Dec 21/22 calendar with its
working $2.37 conversion GTC, and the converted Dec 21 pair) are
orphaned by this revert: every position/order read filters to the
SPXW root only, so XSP legs are never touched, never block entries,
and never get cleaned up. The converted SPX Dec 16 x3 / Dec 17 x3
pairs are recognized as converted: they do not block entries, and
leg-collision avoidance still applies to their strikes. Mode 1
points back at SPX too (walk defaults rescaled); deployed mode
remains Mode 2.

Implements one fixed rule set, nothing else:

- Tradier host is selectable via TRADIER_HOST (Dec 10, 2026):
  sandbox.tradier.com (paper, default) or api.tradier.com (live). The
  API key must match the host; the account is resolved from the profile,
  so the paper key gives the paper account and the live key gives the
  live account. Any other TRADIER_HOST value refuses to start.
- SPX double calendars only: sell the nearer expiry put and call, buy the
  next expiry at the same strikes.
- Strikes $50 each side of the current SPX price, rounded to the nearest
  5-point strike.
- Short leg 3-5 DTE at entry, long leg the next expiry after the short leg.
  Any weekday pair qualifies.
- Entry window 8:00 a.m.-12:30 p.m. America/Los_Angeles, weekdays only.
  (Mode 2 opens at 7:00 a.m.; see below.)
- Walk-up entry, no day skip: while flat and in the window, the worker
  evaluates every poll (3 minutes). When the cheapest pair previews at
  or under MAX_DEBIT, it bids $9.00 and walks up $0.10 every 30 seconds,
  cancelling and replacing at each step; a fill at any step
  opens the position. An unfilled cycle cancels and waits 5 minutes
  before the next cycle. Pairs over $12.00 are logged with their actual
  price and retried next poll.
- Mode 2 (MODE=2, Dec 1, 2026) changes the entry and the exit only;
  strikes, one-position gate, leg-collision avoidance, 50% stop and
  time exit are unchanged:
  * Window 7:00 a.m.-12:30 p.m. PT.
  * Short leg exactly 7 DTE, long leg the next expiry (8 DTE or more).
  * No IV gate (removed Dec 3, 2026, user instruction): every
    candidate with full chain data qualifies, subject only to the
    debit ceiling (none while MAX_DEBIT=0). The IV gate previously
    required the short leg's mid_iv to beat the long leg's on either
    side (Dec 2, 2026 — was both sides).
  * Entry walks up from the pair's bid (Dec 14, 2026, Option B):
    first attempt bids the calendar's bid price (long bids minus
    short asks) as one GTC debit order, cancelled after 5 minutes if
    unfilled; each unfilled attempt steps the next bid up $1.00
    (WALK_STEP_M2), capped at min(pair mid, $20.00 WALK_MAX_DEBIT),
    with a 60s cooldown while walking (WALK_COOLDOWN_SECONDS). The
    walk offset survives strike drift and skips; it resets on a fill
    and on a new trading day. WALK_STEP_M2=0 restores pure bid entry
    with the old 5-minute cooldown.
    Max debit: no ceiling (MAX_DEBIT=0, Dec 1, 2026 — the $12.00
    ceiling blocked every pair that morning, $16.20-16.85, so the user
    removed it entirely). A bid above the ceiling is not placed when
    one is set.
  * After a fill, instead of the 10% take-profit, the worker places a
    GTC conversion order: sell-to-close the far long legs and
    buy-to-open new long legs $5 further out-of-the-money at the short
    expiry (call +5, put -5), at a net credit of the fill debit + $5.30.
    A fill turns the calendar into two $5-wide vertical credit spreads
    with $5.30 in hand against a $5 max loss on the tested side, so
    the converted position is risk-free (worst case +$0.30). The
    conversion GTC is healed on every poll while the calendar is open,
    like the Mode 1 take-profit. The 10% poll exit does not run in
    Mode 2. Once converted, the spreads are left alone until expiry
    and do not block new entries (Dec 4, 2026 gate fix); the 50% stop
    and time exit apply only to an unconverted calendar.
- Max 5 contracts per trade, one position at a time — enforced by a
  hard gate, not just the per-poll read: before a walk-up cycle starts,
  and before every walk-up step, the worker re-reads open positions
  and aborts if any SPX calendar legs expiring after today are held.
  A stale or empty positions read at poll time can never open a second
  calendar, because the gate is re-checked fresh at entry time.
- Leg-collision avoidance: before starting a walk-up cycle, the worker
  reads every open SPX position in the account. If either of the
  calendar's strikes (put or call) is already held by another
  strategy, the pair is skipped
  and retried next poll — the strikes move with SPX, so a later poll
  offers clear strikes. This keeps the worker from doubling up on a
  leg another lane already holds.
- Exit at a 10% gain on the debit basis, per calendar: as soon as an
  entry fills, the worker places a GTC credit order to close that
  calendar at 110% of the debit actually paid, so the exit triggers
  the moment the market touches it — even between polls or overnight.
  The poll-based 10% check stays as a fallback for when no
  take-profit order is working. Exits are always per calendar (4
  legs), never one combined order across calendars: a combined close
  is rejected by Tradier (Nov 11: 43 rejections of a 12-leg order). The standing
  order caps the gain at exactly 10%: it will not capture an overshoot
  above the line the way a poll-time close at the mid could. There is no
  end-of-day forced close: a position that never reaches 10% stays open
  (and blocks new entries) until it does.
- Loss exit: close at the mid when the position's value falls to 50% of
  the debit paid (STOP_LOSS_FRACTION, default 0.50). Time exit: close
  when the short leg has 1 day or less to expiry, so a position that
  never reaches 10% cannot ride through short-leg expiry.
- No preview step: when the rules say enter or exit, the order is placed
  directly. Every placement and fill is logged immediately.
- Every order carries a tag ("muse-spx" by default, overridable with
  ORDER_TAG) so the worker's own orders are identifiable.
- At most one pending order at a time: before placing, the worker checks
  open orders and skips if an order with its tag, or with the same leg
  symbols, is already pending. Walk-up steps cancel the worker's own
  working order before replacing it; it never cancels anyone else's order.

Safety:

- Paper orders are placed ONLY when the environment variable
  ENABLE_TRADING is set to "1". Otherwise the program runs in dry-run mode:
  it evaluates the rules, logs exactly what it would place, and places
  nothing. Deploy with dry-run first and flip the flag only after the logs
  look right.
- The Tradier API key comes from the TRADIER_API_KEY environment variable
  (set it in Railway, never in this file or in git).

Railway setup:

- Push this file plus Procfile to a repo, create a Railway project from it,
  and set TRADIER_API_KEY to a Tradier key matching TRADIER_HOST
  (SANDBOX key for paper, live key for live).
- Procfile runs: worker: python paper_trader.py
- The worker loops forever, so Railway keeps it running. Logs are the
  P&L record: the program prints a heartbeat line every poll (so silence
  never means "is it running?"), a P&L line on the first poll of the
  6:00 a.m. and 8:00 a.m. PT hours on weekdays, plus a line for every
  entry, exit, skip, and error.

Notes:

- Tradier sandbox quotes are delayed about 15 minutes (paper host only;
  live quotes are real-time). Mids computed here
  are estimates, not live brokerage marks.
- Entry orders are day orders: an order left unfilled at the close
  expires with the session. The take-profit order is GTC and stays
  working across sessions. Positions are closed on the 10% gain exit,
  the 50% stop-loss, or the day before short-leg expiry, so a position
  may be carried overnight by design.

Usage:

  TRADIER_API_KEY=xxx ENABLE_TRADING=0 python paper_trader.py
  TRADIER_API_KEY=xxx python paper_trader.py --check   # one P&L snapshot, then exit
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
# Live/paper option (Dec 10, 2026, user instruction): TRADIER_HOST selects
# the Tradier host. Default is the paper (sandbox) host, so the existing
# paper deployment is unchanged unless this is set explicitly. Only the
# two known Tradier hosts are allowed; anything else refuses to start.
# The API key must match the host (sandbox key for paper, live key for
# live); the account is resolved from the profile, so the paper key gives
# the paper account and the live key gives the live account.
TRADIER_HOST = os.environ.get("TRADIER_HOST", "sandbox.tradier.com")
if TRADIER_HOST not in ("sandbox.tradier.com", "api.tradier.com"):
    raise SystemExit(
        "TRADIER_HOST must be sandbox.tradier.com (paper) or "
        "api.tradier.com (live), got %r" % TRADIER_HOST)
HOST = TRADIER_HOST
BASE = "https://%s" % HOST

API_KEY = os.environ.get("TRADIER_API_KEY", "")
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "0") == "1"
CONTRACTS = max(1, min(5, int(os.environ.get("CONTRACTS", "5"))))
# MAX_DEBIT <= 0 means no ceiling: any debit qualifies (Dec 1, 2026 —
# the $12 ceiling blocked every Mode 2 pair, $16.20-16.85, so the user
# removed it entirely). float("inf") keeps every <= comparison working
# unchanged; in Mode 1 the walk-up then runs until a fill, bidding up
# $0.10 every 30s from $9.00.
MAX_DEBIT = float(os.environ.get("MAX_DEBIT", "12.00"))
if MAX_DEBIT <= 0:
    MAX_DEBIT = float("inf")
# Display phrase for the skip log: with a ceiling it names the cap,
# without one the skip can only be the IV gate (Mode 2) or missing data.
CEILING_TEXT = ("" if MAX_DEBIT == float("inf")
                else "at or under %.2f " % MAX_DEBIT)
WALK_START = float(os.environ.get("WALK_START", "9.00"))
WALK_STEP = float(os.environ.get("WALK_STEP", "0.10"))
ENTRY_START = dtime(8, 0)
ENTRY_END = dtime(12, 30)
COOLDOWN_SECONDS = 300
# Configure mode (Dec 1, 2026): MODE=1 is the original setup (walk-up
# entry, 3-5 DTE short / next expiry long, 10% take-profit). MODE=2 is
# the alternate setup below. Selected by the MODE env var, default 1.
MODE = max(1, min(2, int(os.environ.get("MODE", "1"))))
# Mode 2: entry window opens at 7:00 a.m. PT (end still 12:30 p.m.),
# short leg 7 DTE, long leg the next expiry (8 DTE or more), entries
# only when the short leg's IV beats the long leg's IV on both sides,
# entry at the pair's bid as a GTC order cancelled after 5 minutes if
# unfilled, max debit removed Dec 1, 2026 (MAX_DEBIT=0 = no ceiling).
# replaces the 10% take-profit: it closes the far long legs and opens
# $5-further-OTM longs at the short expiry, turning the calendar into
# two $5-wide vertical credit spreads, at a net credit of the fill
# debit + $5.30 — the $5.30 covers the $5 width plus a $0.30 buffer,
# so the converted spreads are risk-free (worst case +$0.30). The 50%
# stop and the short-DTE <= 1 time exit still apply to an unconverted
# calendar; once converted, the spreads are left alone until expiry
# and do not block new entries (Dec 4, 2026 gate fix).
ENTRY_START_M2 = dtime(7, 0)
BID_CANCEL_SECONDS = int(os.environ.get("BID_CANCEL_SECONDS", "300"))
# Mode 2 bid walk-up (Dec 14, 2026, Option B, rescaled x10 for SPX
# Dec 16, 2026): bid-only entry went 0-for-12 on the first XSP
# morning — the pair bid sat ~$0.88 below mid in the thin 7-DTE
# chain. Each unfilled attempt steps the next bid up WALK_STEP_M2
# toward the pair mid, never above min(mid, WALK_MAX_DEBIT); the
# $20.00 hard cap bounds the 50%-stop dollars and the conversion
# credit demanded on wide-quote days. Cooldown while walking is
# WALK_COOLDOWN_SECONDS (the stepped price is new information; order
# life stays BID_CANCEL_SECONDS). The walk offset is preserved
# across strike drift and skips — SPX strikes move $5 at a time, and
# resetting would never reach mid — and resets on a fill and on a
# new trading day. NOTE: if Railway env still carries the XSP values
# WALK_STEP_M2=0.10 / WALK_MAX_DEBIT=2.00, they override these
# defaults and must be updated or unset at push time.
# WALK_STEP_M2=0 disables the walk-up entirely: pure bid entry with
# the old 5-minute cooldown, instant rollback without a push.
# (WALK_STEP above is Mode 1's separate step; do not reuse it.)
WALK_STEP_M2 = float(os.environ.get("WALK_STEP_M2", "1.00"))
WALK_MAX_DEBIT = float(os.environ.get("WALK_MAX_DEBIT", "20.00"))
WALK_COOLDOWN_SECONDS = int(os.environ.get("WALK_COOLDOWN_SECONDS", "60"))
CONVERSION_BUFFER = 5.30
# SPX revert (Dec 16, 2026): underlying SPX, option root SPXW,
# strikes $50 each side nearest $5, conversion spreads $5-wide.
# Open XSP positions are orphaned: filtered out everywhere below.
UNDERLYING = "SPX"
OPTION_ROOT = "SPXW"
STRIKE_OFFSET = 50
CONVERSION_WIDTH = 5
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "180"))
STOP_LOSS_FRACTION = float(os.environ.get("STOP_LOSS_FRACTION", "0.50"))
ORDER_TAG = os.environ.get("ORDER_TAG", "muse-spx")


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
    # crashing on .get(). This bit us on 2026-11-03: every poll errored
    # from the moment the account went flat until this guard was added.
    if not isinstance(positions, dict):
        return []
    pos = positions.get("position")
    if pos is None:
        return []
    if isinstance(pos, dict):
        return [pos]
    return pos


def _quote_last(symbol):
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbol)
    quotes_obj = data.get("quotes")
    # Sandbox sometimes returns JSON null here; raise a clean error so the
    # poll retries instead of dying on a NoneType subscript.
    if not isinstance(quotes_obj, dict):
        raise ValueError("%s quote unavailable (null quotes)" % symbol)
    quote = quotes_obj.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("%s quote unavailable (null quote)" % symbol)
    return float(quote["last"])


def get_underlying_price():
    """SPX spot, quoted directly (Dec 16, 2026 revert: no XSP read,
    no /10 fallback). A failed read raises and the poll retries."""
    return _quote_last("SPX")


def round_strike(price):
    """Nearest $5 strike (SPX strikes used here are $5 apart), half
    up: spot 6922.09 -> put 6870 (6872.09), call 6970 (6972.09)."""
    return int(price / 5.0 + 0.5) * 5


def _is_spxw_symbol(symbol):
    """True for SPXW option symbols. XSP symbols start with XSP, so
    the prefix check never matches the orphaned XSP positions still
    open in the account — they are ignored everywhere."""
    return str(symbol).startswith(OPTION_ROOT)


def option_symbol(expiry, strike, kind):
    return "%s%s%s%08d" % (OPTION_ROOT, expiry.strftime("%y%m%d"), kind,
                           strike * 1000)


def get_expirations():
    """Return sorted expiry dates. Falls back to weekday-derived dates.
    NOTE: Tradier's expirations endpoint takes the underlying symbol.
    symbol=SPX with includeAllRoots=true returns the daily SPXW
    expiries."""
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


def entry_start_time():
    """Entry window start for the configured mode: 7:00 a.m. PT in
    Mode 2, 8:00 a.m. PT in Mode 1. The window end (12:30 p.m.) is
    the same in both modes."""
    return ENTRY_START_M2 if MODE == 2 else ENTRY_START


def get_chain_mids(expiry):
    """Return {(strike, kind): mid} for one expiry, or {} when the endpoint
    returns no usable chain data (JSON null). Callers treat {} as 'this
    expiry skipped', never as a crash.
    NOTE: chains take the underlying symbol SPX; returned option
    symbols carry the SPXW root."""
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
    mids = {}
    for opt in options:
        try:
            mids[(float(opt["strike"]), opt["option_type"])] = (
                float(opt["bid"]) + float(opt["ask"])
            ) / 2.0
        except (KeyError, TypeError, ValueError):
            continue
    return mids


def find_best_pair(spot, expirations):
    """Return (qualifying, cheapest): the cheapest pair at or under
    MAX_DEBIT (or None), plus the cheapest pair at any debit (or None
    when no candidate had full chain data). The cheapest pair is what
    the skip line prints, so the log shows the actual price even on a
    skipped day."""
    put_strike = round_strike(spot - STRIKE_OFFSET)
    call_strike = round_strike(spot + STRIKE_OFFSET)
    today = datetime.now(TZ).date()
    best = None
    cheapest = None
    saw_chains = False
    for i, short_exp in enumerate(expirations):
        dte = (short_exp - today).days
        if dte < 3 or dte > 5:
            continue
        if i + 1 >= len(expirations):
            continue
        long_exp = expirations[i + 1]
        short_mids = get_chain_mids(short_exp)
        long_mids = get_chain_mids(long_exp)
        if short_mids or long_mids:
            saw_chains = True
        try:
            debit = (
                long_mids[(put_strike, "put")]
                + long_mids[(call_strike, "call")]
                - short_mids[(put_strike, "put")]
                - short_mids[(call_strike, "call")]
            )
        except KeyError:
            continue
        candidate = (short_exp, long_exp, put_strike, call_strike, round(debit, 2))
        if cheapest is None or candidate[4] < cheapest[4]:
            cheapest = candidate
        if debit <= MAX_DEBIT and (best is None or debit < best[4]):
            best = candidate
    if not saw_chains:
        # No chain data at all: a transient endpoint outage, not a "no
        # qualifying pair" day. Raise so the poll retries instead of
        # marking today skipped.
        raise ValueError("no option chains data from Tradier")
    return best, cheapest


def get_chain_quotes(expiry):
    """Return {(strike, kind): (bid, ask, mid, iv)} for one expiry, or
    {} when the endpoint returns no usable chain data. Mode 2 only:
    the bid entry needs the legs' bid/ask, and the IV gate needs the
    mid_iv greek. iv is None when the endpoint omits it, which fails
    the IV gate (a pair with an unknown IV never qualifies)."""
    data = api_get(
        "/v1/markets/options/chains?symbol=SPX&expiration=%s&greeks=true"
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
    quotes = {}
    for opt in options:
        try:
            bid = float(opt["bid"])
            ask = float(opt["ask"])
            greeks = opt.get("greeks") or {}
            iv = greeks.get("mid_iv")
            iv = None if iv is None else float(iv)
            quotes[(float(opt["strike"]), opt["option_type"])] = (
                bid, ask, (bid + ask) / 2.0, iv)
        except (KeyError, TypeError, ValueError):
            continue
    return quotes


def fmt_iv(iv):
    """Format a mid_iv for the skip log: two decimals, or 'n/a' when
    the chain omitted it (a missing IV fails that side of the gate)."""
    return "n/a" if iv is None else "%.2f" % iv


def find_best_pair_mode2(spot, expirations):
    """Mode 2 pair selection. Return (qualifying, cheapest): the
    cheapest pair at or under MAX_DEBIT (or None),
    plus the cheapest pair at any debit (or None when no candidate had
    full chain data). A candidate is (short_exp, long_exp, put_strike,
    call_strike, mid_debit, bid_price, s_put_iv, l_put_iv, s_call_iv,
    l_call_iv) — the four mid_iv values ride along so the skip log can
    say why a pair was skipped. The short leg is exactly 7 DTE,
    the long leg the next listed expiry (8 DTE or more), strikes $50
    each side like Mode 1. No IV gate (removed Dec 3, 2026, user
    instruction): every candidate with full chain data qualifies,
    subject only to MAX_DEBIT. The bid
    price is the calendar's bid: long bids minus short asks — the
    price the entry order pays."""
    put_strike = round_strike(spot - STRIKE_OFFSET)
    call_strike = round_strike(spot + STRIKE_OFFSET)
    today = datetime.now(TZ).date()
    best = None
    cheapest = None
    saw_chains = False
    for i, short_exp in enumerate(expirations):
        if (short_exp - today).days != 7:
            continue
        if i + 1 >= len(expirations):
            continue
        long_exp = expirations[i + 1]
        if (long_exp - today).days < 8:
            continue
        short_q = get_chain_quotes(short_exp)
        long_q = get_chain_quotes(long_exp)
        if short_q or long_q:
            saw_chains = True
        try:
            s_put, s_call = short_q[(put_strike, "put")], short_q[(call_strike, "call")]
            l_put, l_call = long_q[(put_strike, "put")], long_q[(call_strike, "call")]
        except KeyError:
            continue
        mid_debit = (l_put[2] + l_call[2]) - (s_put[2] + s_call[2])
        bid = (l_put[0] + l_call[0]) - (s_put[1] + s_call[1])
        candidate = (short_exp, long_exp, put_strike, call_strike,
                     round(mid_debit, 2), round(bid, 2),
                     s_put[3], l_put[3], s_call[3], l_call[3])
        if cheapest is None or candidate[4] < cheapest[4]:
            cheapest = candidate
        # No IV gate (removed Dec 3, 2026): every candidate with full
        # chain data qualifies, subject only to MAX_DEBIT.
        if mid_debit <= MAX_DEBIT and (best is None or candidate[4] < best[4]):
            best = candidate
    if not saw_chains:
        raise ValueError("no option chains data from Tradier")
    return best, cheapest


def get_pending_orders(account):
    """Return working orders (status pending/open) with leg symbols, tag,
    and normalized (side, symbol, qty) legs. The legs let callers match
    an order's exact structure (e.g. this calendar's conversion GTC),
    not just its symbol set."""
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
        norm_legs = []
        for leg in (legs or []):
            try:
                qty = int(float(leg.get("quantity")))
            except (TypeError, ValueError):
                qty = None
            norm_legs.append((leg.get("side"), leg.get("option_symbol"), qty))
        pending.append({
            "id": order.get("id"),
            "tag": order.get("tag"),
            "type": order.get("type"),
            "duration": order.get("duration"),
            "symbols": symbols,
            "legs": norm_legs,
        })
    return pending


def has_blocking_pending_order(account, legs, exclude_id=None, ignore_credit=False):
    """True when the worker already has a pending order that would collide
    with the given legs: same tag, or the same leg symbols. Matching on leg
    symbols means the check works even for orders placed before tagging, and
    even if the provider does not echo the tag back. exclude_id skips one
    order the caller just cancelled, so a stale feed listing it does not
    block the replacement close. ignore_credit is True only for debit
    placements: a credit order is a take-profit for a position, and when
    the worker is flat it is stale (the position closed another way) —
    Tradier may also refuse to cancel it (Nov 10: GTC 41563112, HTTP 400
    'order not available to be canceled'), so a debit entry must not wait
    on it. Credit placements (take-profit, credit close) keep the old
    rule, so no duplicate GTC is ever placed."""
    new_symbols = {symbol for _, symbol, _ in legs}
    # exclude_id may be one id or an iterable of ids (a close can cancel
    # both a take-profit and a conversion GTC before placing).
    if exclude_id is None:
        exclude_ids = set()
    elif isinstance(exclude_id, (list, tuple, set)):
        exclude_ids = {str(i) for i in exclude_id}
    else:
        exclude_ids = {str(exclude_id)}
    for order in get_pending_orders(account):
        if str(order["id"]) in exclude_ids:
            continue
        if ignore_credit and order.get("type") == "credit":
            continue
        if order["tag"] == ORDER_TAG or order["symbols"] == new_symbols:
            return True, order["id"]
    return False, None


def place_order(account, order_type, price, legs, duration="day", exclude_order_id=None):
    """legs: list of (side, symbol, qty). Returns the API response dict.
    Never creates a second pending order: if a colliding order is already
    pending, the placement is skipped and logged. Nickel backstop
    (Dec 16, 2026 revert): SPX options trade in $0.05 increments, so
    every price is rounded to the nearest nickel here, so no path
    can place a non-nickel order even if a caller forgets to round."""
    _nickel = round_nickel(price)
    if abs(_nickel - price) > 0.001:
        log("price %.2f rounded to nickel %.2f" % (price, _nickel))
        price = _nickel
    blocked, blocking_id = has_blocking_pending_order(
        account, legs, exclude_id=exclude_order_id,
        ignore_credit=(order_type == "debit"))
    if blocked:
        log("SKIPPED %s order at %.2f: pending order %s already exists"
            % (order_type, price, blocking_id))
        return {"blocked": True, "blocking_order_id": blocking_id}
    fields = {
        "class": "multileg",
        "symbol": UNDERLYING,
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
        log("DRY RUN: would place %s order at %.2f: %s" % (order_type, price, legs))
        return {"dry_run": True}
    resp = api_post_order(account, fields)
    order = resp.get("order", resp)
    log("PLACED %s order id=%s price=%.2f legs=%s" % (order_type, order.get("id"), price, legs))
    return resp


def _expiry_from_symbol(symbol):
    """Expiry date parsed from an option symbol (the first 6-digit
    YYMMDD run). Returns None when no expiry parses."""
    match = re.search(r"(\d{6})", symbol)
    if not match:
        return None
    code = match.group(1)
    return date(2000 + int(code[0:2]), int(code[2:4]), int(code[4:6]))


def _strike_from_symbol(symbol):
    """Strike parsed from an option symbol (SPXW261221P06870000 -> 6870).
    Returns None when no strike parses."""
    match = re.search(r"(\d{6})([PC])(\d{8})", symbol)
    if not match:
        return None
    return int(match.group(3)) // 1000


def group_calendar_legs(legs):
    """Group open legs into double calendars.

    One calendar = short put + short call (same short expiry) + long put
    + long call (next expiry, same strikes). Returns a list of
    ((short_exp, long_exp, put_strike, call_strike), legs) in expiry
    order. A leg that matches no calendar (e.g. a stray single leg) is
    returned as its own one-leg group so it is never silently merged
    into another calendar's close."""
    # SPXW legs only: orphaned XSP positions still open in the
    # account must never be grouped or managed here.
    legs = [l for l in legs if _is_spxw_symbol(l["symbol"])]
    shorts = [l for l in legs if float(l["quantity"]) < 0]
    longs = [l for l in legs if float(l["quantity"]) > 0]
    groups = []
    used = set()
    # Calendars are keyed off their short legs. All calendars opened
    # in one week share the same short expiry, so expiry alone cannot
    # separate them — pair by strike instead: this worker always sets
    # strikes $50 each side of SPX, so a calendar's call strike is its
    # put strike + 100 (6870/6970). Each short
    # put anchors one calendar; its short call is the call at the same
    # expiry with strike put+100 (2 x $50 offset), and its long legs
    # are the same
    # strikes at the next expiry.
    short_puts = [l for l in shorts
                  if re.search(r"\d{6}P\d{8}", l["symbol"])]
    for sp in short_puts:
        short_exp = _expiry_from_symbol(sp["symbol"])
        put = _strike_from_symbol(sp["symbol"])
        if short_exp is None or put is None:
            continue
        call = put + 2 * STRIKE_OFFSET
        sc = next((l for l in shorts
                   if _expiry_from_symbol(l["symbol"]) == short_exp
                   and _strike_from_symbol(l["symbol"]) == call
                   and re.search(r"\d{6}C\d{8}", l["symbol"])), None)
        if sc is None:
            continue
        long_exps = sorted({_expiry_from_symbol(l["symbol"]) for l in longs
                            if _expiry_from_symbol(l["symbol"]) is not None
                            and _expiry_from_symbol(l["symbol"]) > short_exp})
        if not long_exps:
            continue
        long_exp = long_exps[0]
        lp = next((l for l in longs
                   if _expiry_from_symbol(l["symbol"]) == long_exp
                   and _strike_from_symbol(l["symbol"]) == put), None)
        lc = next((l for l in longs
                   if _expiry_from_symbol(l["symbol"]) == long_exp
                   and _strike_from_symbol(l["symbol"]) == call), None)
        if lp is None or lc is None:
            continue
        cal = [sp, sc, lp, lc]
        for l in cal:
            used.add(l["symbol"])
        groups.append(((short_exp, long_exp, put, call), cal))
    for l in legs:
        if l["symbol"] not in used:
            groups.append(((None, None, None, None), [l]))
    return groups


def calendar_values(account):
    """Return one (value, basis, legs) tuple per open calendar, instead
    of one aggregate across all calendars. Each tuple is the 4 legs of
    a single double calendar, valued on mids, with its own cost basis.
    The aggregate position_value_and_basis() is kept for the P&L /
    heartbeat reporting, which wants the whole-book number."""
    today = datetime.now(TZ).date()
    legs = [p for p in get_positions(account)
            if _is_spxw_symbol(p["symbol"])
            and _expiry_from_symbol(p["symbol"]) is not None
            and _expiry_from_symbol(p["symbol"]) > today]
    if not legs:
        return []
    symbols = ",".join(p["symbol"] for p in legs)
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbols)
    quotes = data["quotes"]["quote"]
    if isinstance(quotes, dict):
        quotes = [quotes]
    mids = {q["symbol"]: (float(q["bid"]) + float(q["ask"])) / 2.0 for q in quotes}
    out = []
    for key, cal_legs in group_calendar_legs(legs):
        value = sum(float(l["quantity"]) * mids.get(l["symbol"], 0.0) * 100.0
                    for l in cal_legs)
        basis = sum(float(l["cost_basis"]) for l in cal_legs)
        out.append((value, basis, cal_legs))
    return out


def position_value_and_basis(account):
    """Return (net_value, net_basis, legs) for open SPXW legs.
    Only this worker's own double-calendar legs are returned: SPXW
    legs expiring after today. Orphaned XSP positions and other
    lanes' positions
    are ignored, so this worker never closes another lane's position.
    The worker closes its own calendar at short-leg DTE <= 1, so its
    legs never expire today in normal operation."""
    today = datetime.now(TZ).date()
    legs = [p for p in get_positions(account)
            if _is_spxw_symbol(p["symbol"])
            and _expiry_from_symbol(p["symbol"]) is not None
            and _expiry_from_symbol(p["symbol"]) > today]
    if not legs:
        return 0.0, 0.0, []
    symbols = ",".join(p["symbol"] for p in legs)
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbols)
    quotes = data["quotes"]["quote"]
    if isinstance(quotes, dict):
        quotes = [quotes]
    mids = {q["symbol"]: (float(q["bid"]) + float(q["ask"])) / 2.0 for q in quotes}
    value = 0.0
    basis = 0.0
    for leg in legs:
        mid = mids.get(leg["symbol"], 0.0)
        value += float(leg["quantity"]) * mid * 100.0
        basis += float(leg["cost_basis"])
    return value, basis, legs


def short_expiry_from_legs(legs):
    """Expiry date of the short leg, parsed from the option symbols.

    The first 6-digit run in a symbol is the YYMMDD expiry
    (SPXW261221... alike). The short leg is the
    earliest-expiring leg with a negative quantity. Returns None when
    no expiry parses."""
    expiries = []
    for leg in legs:
        if float(leg["quantity"]) >= 0:
            continue
        match = re.search(r"(\d{6})", leg["symbol"])
        if match:
            code = match.group(1)
            expiries.append(date(2000 + int(code[0:2]), int(code[2:4]), int(code[4:6])))
    return min(expiries) if expiries else None


def close_legs_for(legs):
    """Closing legs for open legs: buy back shorts, sell longs."""
    out = []
    for leg in legs:
        side = "buy_to_close" if float(leg["quantity"]) < 0 else "sell_to_close"
        out.append((side, leg["symbol"], abs(int(leg["quantity"]))))
    return out


def round_nickel(price):
    """Round a per-share price to the nearest $0.05 (Dec 16, 2026
    revert): SPX options trade in nickel increments. Half a nickel
    rounds up (2.125 -> 2.15). Computed in integer nickels to dodge
    float error, and floored at $0.05 — a $0.00 price would be
    rejected."""
    price = float(price)
    sign = -1.0 if price < 0 else 1.0
    nickels = int(abs(price) * 20.0 + 0.5 + 1e-6)
    return sign * max(0.05, nickels / 20.0)


def place_take_profit(account, legs, basis):
    """Place a GTC credit order to close the position at a 10% gain.

    The order sits at 110% of the debit basis, so the exit triggers the
    moment the market touches it — even between polls, overnight, or
    across a restart. Returns True when a take-profit order is now
    working (already pending or just placed), False when nothing was
    placed (dry-run, or placement failed and the caller should retry
    next poll). Silent when an order is already working, so the
    per-poll check does not spam the log."""
    contracts = max(abs(int(leg["quantity"])) for leg in legs)
    target = round_nickel(basis * 1.10 / (contracts * 100.0))
    close_legs = close_legs_for(legs)
    blocked, _ = has_blocking_pending_order(account, close_legs)
    if blocked:
        return True
    resp = place_order(account, "credit", target, close_legs, duration="day")
    if resp.get("blocked"):
        return True
    if resp.get("dry_run"):
        return False
    order = resp.get("order", resp)
    log("take-profit: placed day credit order id=%s at %.2f (10%% on basis %.2f)"
        % (order.get("id"), target, basis))
    return True


def _conversion_legs_for(cal_legs):
    """Conversion legs for one 4-leg calendar, or None when cal_legs is
    not a 4-leg calendar: sell-to-close the far long legs, buy-to-open
    new longs CONVERSION_WIDTH further OTM at the short expiry. Single
    definition of the conversion shape, shared by place_conversion and
    by the close path's overlap check, so the two can never drift."""
    shorts = [l for l in cal_legs if float(l["quantity"]) < 0]
    longs = [l for l in cal_legs if float(l["quantity"]) > 0]
    if len(shorts) != 2 or len(longs) != 2:
        return None
    short_exp = min(_expiry_from_symbol(l["symbol"]) for l in shorts)
    short_put = next((l for l in shorts
                      if re.search(r"\d{6}P\d{8}", l["symbol"])), None)
    short_call = next((l for l in shorts
                       if re.search(r"\d{6}C\d{8}", l["symbol"])), None)
    long_put = next((l for l in longs
                     if re.search(r"\d{6}P\d{8}", l["symbol"])), None)
    long_call = next((l for l in longs
                      if re.search(r"\d{6}C\d{8}", l["symbol"])), None)
    if (short_exp is None or short_put is None or short_call is None
            or long_put is None or long_call is None):
        return None
    put = _strike_from_symbol(short_put["symbol"])
    call = _strike_from_symbol(short_call["symbol"])
    if put is None or call is None:
        return None
    contracts = max(abs(int(l["quantity"])) for l in cal_legs)
    return [
        ("sell_to_close", long_call["symbol"], contracts),
        ("sell_to_close", long_put["symbol"], contracts),
        ("buy_to_open", option_symbol(short_exp, call + CONVERSION_WIDTH, "C"), contracts),
        ("buy_to_open", option_symbol(short_exp, put - CONVERSION_WIDTH, "P"), contracts),
    ]


def _order_legs_match(order, expected_legs):
    """True when a pending order's legs are exactly expected_legs
    (same side, symbol, and quantity on every leg). Exact-structure
    matching is what keeps manual/other-lane orders safe: an order
    that merely shares one leg symbol never matches."""
    legs = order.get("legs") or []
    if len(legs) != len(expected_legs):
        return False
    return sorted(legs) == sorted(expected_legs)


def _working_conversion_orders(account, cal_legs):
    """Working conversion GTCs for this specific calendar: credit GTC
    orders whose legs exactly match this calendar's conversion shape.
    SPXW-only by construction (the expected legs are SPXW
    symbols), so orphaned XSP orders (incl. the working XSP
    conversion GTC) and manual SPX orders sharing a symbol are
    never returned."""
    expected = _conversion_legs_for(cal_legs)
    if expected is None:
        return []
    return [order for order in get_pending_orders(account)
            if order.get("type") == "credit"
            and order.get("duration") in ("day", "gtc")
            and _order_legs_match(order, expected)]


def _working_close_orders(account, cal_legs):
    """Working orders whose legs exactly match this calendar's close
    legs (a stop/DTE close, or a Mode 1 take-profit). Used to keep
    conversion placement from colliding with a close already working:
    both sell-to-close the far longs, so Tradier would reject the
    second one for exceeding the long position counting open orders."""
    expected = close_legs_for(cal_legs)
    return [order for order in get_pending_orders(account)
            if _order_legs_match(order, expected)]


# Cancel verification: after a DELETE, poll the order status a few
# times before placing a close that would collide with it.
CANCEL_VERIFY_ATTEMPTS = 3
CANCEL_VERIFY_DELAY_SECONDS = 1.0


def _cancel_and_verify(account, order_id):
    """Cancel one working order and verify it is no longer working.
    Returns (ok, status): ok True only when the order is confirmed
    canceled/expired/rejected (or dry-run, where no real cancel is
    sent). status "filled" means the order filled instead — the
    caller must not place a close against the changed position.
    Any cancel error or unverified status returns ok False so the
    caller skips the doomed close and retries next poll."""
    if not ENABLE_TRADING:
        log("DRY RUN: would cancel working order %s" % order_id)
        return True, "dry_run"
    try:
        cancel_order(account, order_id)
    except Exception as exc:  # noqa: BLE001 - retry next poll
        log("cancel of order %s failed (%s)" % (order_id, exc))
        return False, None
    status = None
    for attempt in range(CANCEL_VERIFY_ATTEMPTS):
        if attempt:
            time.sleep(CANCEL_VERIFY_DELAY_SECONDS)
        try:
            status = get_order_status(account, order_id)
        except Exception as exc:  # noqa: BLE001 - unverified = not ok
            log("cancel verify for order %s failed (%s)" % (order_id, exc))
            return False, None
        if status in ("canceled", "cancelled", "expired", "rejected"):
            return True, status
        if status == "filled":
            return False, status
    log("cancel of order %s not verified (status %s)" % (order_id, status))
    return False, status


def place_conversion(account, cal_legs, cal_basis):
    """Place the Mode 2 risk-free conversion GTC for one open calendar.

    The order closes the far long legs (sell to close) and opens new
    long legs $5 further out-of-the-money at the short expiry (buy to
    open call +5 / put -5), turning the calendar into two $5-wide
    vertical credit spreads. It sits at a net credit of the fill debit
    per share + $5.30, so a fill recovers the debit and leaves $5.30
    against a $5 max loss on the tested side. Returns True when a
    conversion order is now working (already pending or just placed),
    False when nothing was placed (dry-run, placement failed, or the
    legs are not a 4-leg calendar — a converted spread's legs are
    handled by the caller, never here). Silent when one is already
    working, so the per-poll check does not spam the log."""
    conversion_legs = _conversion_legs_for(cal_legs)
    if conversion_legs is None:
        return False
    contracts = max(abs(int(l["quantity"])) for l in cal_legs)
    debit_per_share = cal_basis / (contracts * 100.0)
    target = round_nickel(debit_per_share + CONVERSION_BUFFER)
    blocked, _ = has_blocking_pending_order(account, conversion_legs)
    if blocked:
        return True
    # Symmetric overlap (Dec 15, 2026): a working stop/DTE close also
    # sell-to-closes the far longs, so placing the conversion now
    # would be rejected for exceeding the long position counting open
    # orders. Skip placement while a close is working; the per-poll
    # heal places the conversion once the close fills, expires, or is
    # cancelled (e.g. value recovered above the stop).
    try:
        close_orders = _working_close_orders(account, cal_legs)
    except Exception as exc:  # noqa: BLE001 - fall back to old behavior
        # The blocking check above already read pending orders; if this
        # second read fails transiently, proceed with placement (the
        # pre-fix behavior) rather than skipping the heal this poll.
        log("conversion: close-overlap check failed (%s), placing anyway" % exc)
        close_orders = []
    if close_orders:
        log("conversion: close order %s already working for this "
            "calendar, conversion placement skipped this poll"
            % close_orders[0]["id"])
        return False
    resp = place_order(account, "credit", target, conversion_legs, duration="day")
    if resp.get("blocked"):
        return True
    if resp.get("dry_run"):
        return False
    order = resp.get("order", resp)
    log("conversion: placed day credit order id=%s at %.2f "
        "(debit %.2f + %.2f) legs=%s"
        % (order.get("id"), target, debit_per_share, CONVERSION_BUFFER,
           conversion_legs))
    return True


def close_position(account, legs):
    """Build and place the closing order for the given open legs.

    Cancels overlapping working orders first: the take-profit (same leg
    symbols, so the one-pending rule would block the close) and, in
    Mode 2, this calendar's conversion GTC. The conversion's legs only
    partly overlap the close's (it sell-to-closes the far longs and
    buy-to-opens new near longs), so the exact-symbol blocking check
    never saw it — and Tradier rejected every stop/DTE close while a
    conversion was working, for exceeding the long position counting
    open orders (Dec 15, 2026, 697P/707C calendar, two $0.72 debit
    closes rejected). Only orders matching this calendar's exact
    conversion shape are cancelled; manual/other-lane orders sharing a
    symbol are never touched. Each cancel is verified before the
    close is placed; if a cancel fails or cannot be verified, the
    close is skipped and the next poll retries (the per-poll heal
    re-places the conversion if the close never fills and value
    recovers). Returns early when the position is already gone
    (e.g. the take-profit filled just before this poll).

    A position that has lost more than its debit is worth less than
    zero: closing it costs money, so the close is a DEBIT order for the
    absolute value, not a credit order at a negative price — Tradier
    rejects negative prices, which left the Nov 10 SPX position with no
    working order after its stop-loss fired."""
    # Value ONLY the legs passed in: this is one calendar, not the
    # whole book. The old code re-read every open leg here, so with
    # three calendars open it built one 12-leg combined close order
    # and Tradier rejected it 43 times (Nov 11, 10:57 a.m.-1:03 p.m.).
    # A passed leg that is no longer held means this calendar already
    # closed (e.g. its take-profit filled just before this poll).
    symbols = {leg["symbol"] for leg in legs}
    fresh_legs = [p for p in get_positions(account)
                  if p["symbol"] in symbols]
    if not fresh_legs:
        log("closing: position already closed, nothing to do")
        return {"already_closed": True}
    legs = fresh_legs
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false"
                   % ",".join(leg["symbol"] for leg in legs))
    quotes = data["quotes"]["quote"]
    if isinstance(quotes, dict):
        quotes = [quotes]
    mids = {q["symbol"]: (float(q["bid"]) + float(q["ask"])) / 2.0 for q in quotes}
    value = sum(float(leg["quantity"]) * mids.get(leg["symbol"], 0.0) * 100.0
                for leg in legs)
    basis = sum(float(leg["cost_basis"]) for leg in legs)
    contracts = max(abs(int(leg["quantity"])) for leg in legs)
    credit = round_nickel(value / (contracts * 100.0))
    close_legs = close_legs_for(legs)
    # Orders that must be cancelled before this close can be placed:
    # an exact-symbol/tag blocker (take-profit, or a prior close being
    # repriced) plus this calendar's conversion GTC, whose legs only
    # partly overlap and so never matched the blocking check.
    cancel_ids = []
    blocked, blocking_id = has_blocking_pending_order(account, close_legs)
    if blocked:
        cancel_ids.append(blocking_id)
    for order in _working_conversion_orders(account, legs):
        if str(order["id"]) not in {str(i) for i in cancel_ids}:
            cancel_ids.append(order["id"])
    for order_id in cancel_ids:
        ok, status = _cancel_and_verify(account, order_id)
        if status == "filled":
            # The overlapping order filled instead of cancelling: the
            # position changed under us (converted, or already
            # closed). Placing the original close now would trade
            # against legs we no longer hold as a calendar.
            log("closing: working order %s filled before it could be "
                "cancelled, close skipped; next poll re-reads the position"
                % order_id)
            return {"already_closed": True, "filled_order_id": order_id}
        if not ok:
            log("closing: cancel of order %s not verified, close skipped, "
                "will retry next poll" % order_id)
            return {"blocked": True, "blocking_order_id": order_id}
        log("closing: cancelled working order %s to place the close" % order_id)
    if credit < 0:
        order_type, price = "debit", -credit
    else:
        order_type, price = "credit", max(credit, 0.05)
    log("closing: value=%.2f basis=%.2f unrealized=%.2f %s=%.2f"
        % (value, basis, value - basis, order_type, price))
    # exclude_order_id: the cancels above just removed these orders,
    # but a stale feed may still list them — do not let them block
    # their own close.
    return place_order(account, order_type, price, close_legs,
                       exclude_order_id=cancel_ids or None)


def get_order_status(account, order_id):
    """Return the status string of one order ('filled', 'open', ...)."""
    data = api_get("/v1/accounts/%s/orders/%s" % (account, order_id))
    order = data.get("order", data)
    if isinstance(order, list):
        order = order[0] if order else {}
    return order.get("status")


def cancel_order(account, order_id):
    """Cancel one working order. Tradier cancels via DELETE on the order."""
    req = urllib.request.Request(
        BASE + "/v1/accounts/%s/orders/%s" % (account, order_id), method="DELETE"
    )
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _is_calendar_close_shape(symbols):
    """True when 4 symbols form a double-calendar close: one put and
    one call at each of exactly two expiries. This worker's own
    take-profit GTC (matching strikes at both expiries) and its Mode 2
    conversion GTC (new longs $5 further OTM at the short expiry) both
    have this shape; a condor or vertical close has one expiry, and a
    single vertical has two legs, so neither matches."""
    if len(symbols) != 4:
        return False
    by_expiry = {}
    for s in symbols:
        m = re.search(r"(\d{6})([PC])(\d{8})", s)
        if not m:
            return False
        by_expiry.setdefault(m.group(1), set()).add(m.group(2))
    if len(by_expiry) != 2:
        return False
    return all(sides == {"P", "C"} for sides in by_expiry.values())


_STALE_TAKE_PROFIT_CANCEL_TRIED = set()


def cleanup_stale_take_profit_orders(account):
    """Best-effort cancel of take-profit (credit) orders left working
    after their position closed another way (a manual close, or a fill
    the worker missed). Called while flat, so a pending credit order
    for this worker's underlying has no position behind it and is
    stale. Each order id is attempted once per process run: Tradier
    may refuse the cancel (Nov 10: GTC 41563112, HTTP 400 'order not
    available to be canceled'), and retrying a refused cancel every
    poll would spam the log — the entry path ignores credit orders
    anyway, so a refused cancel is logged once and the order is left
    working. Only this worker's own take-profit/conversion orders are
    touched: day duration (GTC before Jan 2, 2027, when Tradier was
    rejecting GTC orders, so legacy GTC is still recognised) and a
    double-calendar close shape (one put + one call at each of two
    expiries). Tradier does not echo order tags in the orders feed
    (verified Dec 1, 2026 — the feed has no "tag" key), so the
    cleanup cannot scope by tag; the shape + SPXW + expiry checks are
    what keep other workers' orders safe. Dec 1: the old version
    cancelled the condor worker's Jan 4 entry (order 12320, a day
    order) because it matched on credit + root + expiry after today
    alone — that entry has one expiry, so the two-expiry shape check
    is what now excludes it. SPXW
    root only (Dec 16, 2026 revert): orphaned XSP GTCs — including
    the working XSP conversion GTC — are never touched."""
    try:
        pending = get_pending_orders(account)
    except Exception as exc:  # noqa: BLE001 - retry next poll
        log("stale-take-profit cleanup: pending orders read failed (%s)" % exc)
        return
    for order in pending:
        if order.get("type") != "credit":
            continue
        symbols = order.get("symbols") or set()
        if not symbols or not all(_is_spxw_symbol(s) for s in symbols):
            continue
        # Day (current) or legacy GTC: the two-expiry shape check
        # below is what scopes this to this worker's own orders.
        if order.get("duration") not in ("day", "gtc"):
            continue
        # Only this worker's own take-profit GTCs: their legs expire
        # after today. A 0DTE vertical has legs expiring today and
        # must never be cancelled here.
        today = datetime.now(TZ).date()
        if not all(_expiry_from_symbol(s) is not None
                   and _expiry_from_symbol(s) > today for s in symbols):
            continue
        # Only a double-calendar close shape: one put + one call at
        # each of two expiries. A manual GTC condor/vertical close
        # (one expiry, or two legs) must never be cancelled here.
        if not _is_calendar_close_shape(symbols):
            continue
        order_id = str(order["id"])
        if order_id in _STALE_TAKE_PROFIT_CANCEL_TRIED:
            continue
        _STALE_TAKE_PROFIT_CANCEL_TRIED.add(order_id)
        try:
            cancel_order(account, order["id"])
            log("stale-take-profit cleanup: cancelled order %s" % order["id"])
        except Exception as exc:  # noqa: BLE001 - entry path ignores it
            log("stale-take-profit cleanup: cancel of order %s refused (%s), "
                "entry path ignores it" % (order["id"], exc))


def held_spx_strikes(account):
    """Strikes currently held in any open SPXW position in the paper
    account, whatever lane opened them. Used to avoid opening a
    calendar on a strike another strategy already holds (including
    the converted SPX pairs). Orphaned XSP strikes do not collide
    with SPX strikes and are ignored. Returns a set of strikes."""
    strikes = set()
    try:
        for p in get_positions(account):
            sym = str(p.get("symbol", ""))
            if not _is_spxw_symbol(sym):
                continue
            strike = _strike_from_symbol(sym)
            if strike is not None:
                strikes.add(float(strike))
    except Exception as exc:  # noqa: BLE001 - a failed read is not "no strikes held"
        log("held-strikes read failed (%s), treating as no strikes held" % exc)
    return strikes


def has_open_calendar(account):
    """True when the paper account holds an unconverted SPX double
    calendar — i.e. this worker already has a position to manage.

    A calendar is a strike held at two different expiries with
    opposite sides: short at one expiry, long at the next. Converted
    spreads (all legs at one expiry, $5-wide verticals, incl. the
    Dec 16/17 converted pairs), other lanes' single-expiry
    positions, and the orphaned XSP calendar are not SPX calendars
    and do not block a new entry: once a calendar
    is converted, the worker may open a new trade. This is the hard
    one-position gate: it re-reads positions fresh from Tradier
    (never trusting a cached or poll-start read), so a stale or empty
    positions feed at poll time cannot let a second calendar open."""
    today = datetime.now(TZ).date()
    try:
        short_exps = {}  # strike -> expiries held short
        long_exps = {}   # strike -> expiries held long
        for p in get_positions(account):
            sym = str(p.get("symbol", ""))
            if not _is_spxw_symbol(sym):
                continue
            exp = _expiry_from_symbol(sym)
            strike = _strike_from_symbol(sym)
            if exp is None or strike is None or exp <= today:
                continue
            book = (short_exps if float(p.get("quantity", 0)) < 0
                    else long_exps)
            book.setdefault(strike, set()).add(exp)
        for strike, sexps in short_exps.items():
            for lexp in long_exps.get(strike, ()):
                if any(sexp != lexp for sexp in sexps):
                    return True
        return False
    except Exception as exc:  # noqa: BLE001 - a failed read is not "flat"
        log("one-position gate: positions read failed (%s), treating as holding" % exc)
        return True


def run_walkup_cycle(account, short_exp, long_exp, put, call):
    """Bid a pair from WALK_START up to MAX_DEBIT in WALK_STEP steps.

    Places a debit limit order, waits 30 seconds, and if it is still
    working, cancels it and re-places one step higher. Returns True when
    the order filled (or partially filled, leaving a position), False
    when the walk reached the ceiling unfilled or was blocked. A cycle
    started inside the entry window is allowed to finish even if the
    window ends mid-cycle. Only the worker's own tagged order is ever
    cancelled, and only after the one-pending check passes."""
    legs = [
        ("sell_to_open", option_symbol(short_exp, put, "P"), CONTRACTS),
        ("sell_to_open", option_symbol(short_exp, call, "C"), CONTRACTS),
        ("buy_to_open", option_symbol(long_exp, put, "P"), CONTRACTS),
        ("buy_to_open", option_symbol(long_exp, call, "C"), CONTRACTS),
    ]
    log("walk-up: cycle starting short %s / long %s %dP/%dC"
        % (short_exp, long_exp, put, call))
    price = WALK_START
    while price <= MAX_DEBIT + 1e-9:
        price = round(price, 2)
        # Hard one-position gate, re-checked before every step: if a
        # calendar opened since the cycle started (a fill the poll-start
        # read missed, or a position from another lane), abort the
        # cycle instead of opening a second calendar.
        if has_open_calendar(account):
            log("walk-up: a calendar is already open, cycle aborted at %.2f" % price)
            return False
        resp = place_order(account, "debit", price, legs)
        if resp.get("blocked"):
            log("walk-up: blocked by an existing pending order, cycle aborted")
            return False
        if resp.get("dry_run"):
            return False
        order = resp.get("order", resp)
        order_id = order.get("id")
        if not order_id:
            log("walk-up: order response without id, cycle aborted: %s" % resp)
            return False
        time.sleep(30)
        try:
            status = get_order_status(account, order_id)
        except Exception as exc:  # noqa: BLE001 - cancel anyway below
            log("walk-up: status check failed (%s), cancelling order %s"
                % (exc, order_id))
            status = None
        if status == "filled":
            log("walk-up: filled at %.2f (order %s)" % (price, order_id))
            return True
        if status in ("open", "pending", "partially_filled", None):
            try:
                cancel_order(account, order_id)
            except Exception as exc:  # noqa: BLE001 - re-check below
                log("walk-up: cancel of order %s failed (%s)" % (order_id, exc))
            if status == "partially_filled":
                log("walk-up: partially filled at %.2f (order %s), stopping cycle"
                    % (price, order_id))
                return True
            # Re-check: it may have filled while the cancel was in flight.
            try:
                if get_order_status(account, order_id) == "filled":
                    log("walk-up: filled at %.2f (order %s)" % (price, order_id))
                    return True
            except Exception:
                pass
            log("walk-up: %.2f unfilled, cancelled, walking up" % price)
        else:
            log("walk-up: order %s ended as %s at %.2f"
                % (order_id, status, price))
        price = round(price + WALK_STEP, 2)
    log("walk-up: reached %.2f unfilled, cycle done" % MAX_DEBIT)
    return False


def walk_up_target(bid, mid, offset, step=None, max_debit=None):
    """Next Mode 2 entry price walking up from the pair bid toward mid.

    Mirrors the Nasdaq worker's walk_up_target with SPX caps: bid is
    the pair's bid (long bids minus short asks), mid is the pair's
    mid debit, offset is the dollars already walked up. Returns
    (target, next_offset): the price to bid this attempt and the
    offset for the next attempt (stepped up by `step`). The target
    is bid + offset, capped at min(mid, max_debit) and floored at
    $0.05 (nickel floor), so it pins at the cap once the offset
    covers the gap and
    follows the mid down if the market drops. The offset is relative
    to the current bid each attempt, so strike drift re-bases the
    walk without resetting it. When mid is at or below zero there is
    nothing sensible to bid: target is None and the caller skips the
    attempt, offset preserved. step <= 0 (WALK_STEP_M2=0 kill-switch)
    returns the raw bid unchanged — pure bid entry, exactly the
    pre-walk-up behavior, non-positive guard included downstream."""
    if step is None:
        step = WALK_STEP_M2
    if max_debit is None:
        max_debit = WALK_MAX_DEBIT
    if step <= 0:
        return bid, offset
    if mid <= 0:
        return None, offset
    cap = min(mid, max_debit)
    target = min(max(bid, 0.05) + offset, cap)
    # SPX nickel pricing: floor to the nickel so the walked price
    # never exceeds the cap by rounding up.
    target = int(target * 20.0 + 1e-6) / 20.0
    return max(target, 0.05), round(offset + step, 2)


# Mode 2 walk-up state: in-memory only. A restart resets the offset
# to the bid (same as the Nasdaq worker); worst case it re-walks for
# an hour. _walk_day stamps the trading day the offset belongs to so
# a new day starts back at the bid.
_walk_offset = 0.0
_walk_day = None


def walk_offset_for_day(today):
    """Current walk offset, reset to 0 when the trading day changes."""
    global _walk_offset, _walk_day
    if _walk_day != today:
        _walk_day = today
        _walk_offset = 0.0
    return _walk_offset


def set_walk_offset(offset):
    global _walk_offset
    _walk_offset = offset


def reset_walk_offset():
    global _walk_offset
    _walk_offset = 0.0


def walk_cooldown_seconds():
    """Cooldown after an unfilled Mode 2 attempt: 60s while walking,
    the old 5 minutes when the walk-up is disabled (step <= 0)."""
    if WALK_STEP_M2 > 0:
        return WALK_COOLDOWN_SECONDS
    return COOLDOWN_SECONDS


def run_bid_entry(account, short_exp, long_exp, put, call, bid_price):
    """Mode 2 entry: one GTC debit order at the walked entry price
    (pair bid plus walk offset, capped at min(mid, WALK_MAX_DEBIT);
    the raw bid when the walk-up is disabled), held up to
    BID_CANCEL_SECONDS (5 minutes) and cancelled if unfilled.

    Places the order, then checks its status every 30 seconds. Returns
    True when it filled (or partially filled — the remainder is
    cancelled immediately, so the calendar's basis is final for the
    conversion price). Returns False when the order was cancelled
    unfilled, rejected, or blocked. A fill the status check misses is
    caught by the re-check after the cancel. Only the worker's own
    tagged order is ever cancelled. A cycle started inside the entry
    window is allowed to finish even if the window ends mid-cycle."""
    legs = [
        ("sell_to_open", option_symbol(short_exp, put, "P"), CONTRACTS),
        ("sell_to_open", option_symbol(short_exp, call, "C"), CONTRACTS),
        ("buy_to_open", option_symbol(long_exp, put, "P"), CONTRACTS),
        ("buy_to_open", option_symbol(long_exp, call, "C"), CONTRACTS),
    ]
    log("bid entry: day debit at %.2f short %s / long %s %dP/%dC"
        % (bid_price, short_exp, long_exp, put, call))
    if bid_price <= 0:
        # Leg spreads can be wide; the pair bid can go non-positive,
        # and a debit order at a non-positive price is invalid. Skip
        # and let the cooldown/next poll retry at a fresh bid.
        log("bid entry: pair bid %.2f is non-positive, skipping entry"
            % bid_price)
        return False
    if has_open_calendar(account):
        log("bid entry: a calendar is already open, aborting")
        return False
    resp = place_order(account, "debit", bid_price, legs, duration="day")
    if resp.get("blocked"):
        log("bid entry: blocked by an existing pending order, aborting")
        return False
    if resp.get("dry_run"):
        return False
    order = resp.get("order", resp)
    order_id = order.get("id")
    if not order_id:
        log("bid entry: order response without id, aborting: %s" % resp)
        return False
    placed_at = datetime.now(TZ)
    while True:
        time.sleep(30)
        try:
            status = get_order_status(account, order_id)
        except Exception as exc:  # noqa: BLE001 - cancel anyway below
            log("bid entry: status check failed (%s), cancelling order %s"
                % (exc, order_id))
            status = None
        if status == "filled":
            log("bid entry: filled at %.2f (order %s)" % (bid_price, order_id))
            return True
        if status == "partially_filled":
            try:
                cancel_order(account, order_id)
            except Exception as exc:  # noqa: BLE001 - position exists anyway
                log("bid entry: cancel of partial order %s failed (%s)"
                    % (order_id, exc))
            log("bid entry: partially filled at %.2f (order %s), remainder cancelled"
                % (bid_price, order_id))
            return True
        if status in ("open", "pending", None):
            if (datetime.now(TZ) - placed_at).total_seconds() >= BID_CANCEL_SECONDS:
                try:
                    cancel_order(account, order_id)
                except Exception as exc:  # noqa: BLE001 - re-check below
                    log("bid entry: cancel of order %s failed (%s)"
                        % (order_id, exc))
                # Re-check: it may have filled while the cancel was in flight.
                try:
                    if get_order_status(account, order_id) == "filled":
                        log("bid entry: filled at %.2f (order %s)"
                            % (bid_price, order_id))
                        return True
                except Exception:
                    pass
                log("bid entry: %.2f unfilled after %d min, cancelled"
                    % (bid_price, BID_CANCEL_SECONDS // 60))
                return False
            continue
        log("bid entry: order %s ended as %s at %.2f"
            % (order_id, status, bid_price))
        return False


def pnl_snapshot(account):
    bal = get_balances(account)
    value, basis, legs = position_value_and_basis(account)
    log("P&L equity=%.2f realized_today=%.2f unrealized=%.2f open_legs=%d"
        % (float(bal["equity"]), float(bal["close_pl"]), value - basis if legs else 0.0,
           len(legs)))


def heartbeat_line(now, legs, value, basis, spot_txt, flat_state):
    """One short status line per poll: flat/open, SPX, and state."""
    if legs:
        unrealized = value - basis
        return ("heartbeat: open %d legs unrealized %.2f on basis %.2f SPX %s"
                % (len(legs), unrealized, basis, spot_txt))
    return "heartbeat: flat SPX %s %s" % (spot_txt, flat_state)


def run_once():
    if not API_KEY:
        log("TRADIER_API_KEY is not set, exiting")
        return 1
    account = resolve_account()
    log("account %s connected (paper host %s, trading %s, contracts %d, mode %d%s)"
        % (account, HOST, "ENABLED" if ENABLE_TRADING else "dry-run", CONTRACTS, MODE,
           (", walk step %.2f cap %.2f cooldown %ds"
            % (WALK_STEP_M2, WALK_MAX_DEBIT, WALK_COOLDOWN_SECONDS))
           if MODE == 2 else ""))
    last_pnl_day = {}
    next_cycle_time = None
    while True:
        try:
            now = datetime.now(TZ)
            today = now.date()
            if now.weekday() >= 5:
                time.sleep(POLL_SECONDS)
                continue
            # Daily P&L lines at 6:00 and 8:00 a.m. PT.
            for hour in (6, 8):
                key = (today, hour)
                # First poll of the hour, not minute < 2: with 5-minute
                # polling the 2-minute window was usually missed (Nov 4
                # printed neither P&L line).
                if now.hour == hour and last_pnl_day.get(hour) != today:
                    pnl_snapshot(account)
                    last_pnl_day[hour] = today
            value, basis, legs = position_value_and_basis(account)
            # Entry gate, read fresh each poll: True only while an
            # unconverted calendar is open. Converted spreads and
            # other lanes' single-expiry positions do not block a new
            # entry, so the worker can open a new trade once a
            # calendar is converted.
            open_cal = has_open_calendar(account)
            # Heartbeat every poll: one short line so the log always shows
            # the worker is alive and what it is doing.
            try:
                spot_txt = "%.2f" % get_underlying_price()
            except Exception:
                spot_txt = "?"
            if open_cal:
                flat_state = ""
            elif entry_start_time() <= now.time() < ENTRY_END:
                if next_cycle_time is not None and now < next_cycle_time:
                    flat_state = ("cooling down until %s"
                                  % next_cycle_time.strftime("%H:%M"))
                else:
                    flat_state = "in window, will evaluate"
            else:
                flat_state = "waiting for window"
            log(heartbeat_line(now, legs, value, basis, spot_txt, flat_state))
            if legs:
                # One calendar at a time: each open calendar gets its
                # own stop / time / 10% exit and its own 4-leg GTC
                # take-profit at 110% of its own basis. The old code
                # ran all of this on the aggregate of every open
                # calendar, which built a single 12-leg combined close
                # that Tradier rejects — and left the 7555/7560
                # calendars (Nov 11) with no working take-profit at
                # all. This loop also heals those: on the first poll
                # after deploy, each calendar lacking a GTC gets one.
                for cal_value, cal_basis, cal_legs in calendar_values(account):
                    # Mode 2: a group that is not a 4-leg calendar is a
                    # converted spread (two $5-wide verticals) or a
                    # stray leg — left alone until expiry, never
                    # re-managed as a calendar.
                    if MODE == 2 and len(cal_legs) != 4:
                        log("mode 2: converted/stray legs %s, leaving alone"
                            % ([l["symbol"] for l in cal_legs],))
                        continue
                    unrealized = cal_value - cal_basis
                    # Loss exit: close at the mid when the calendar has
                    # lost half its debit (value at or under
                    # STOP_LOSS_FRACTION of basis).
                    if cal_basis > 0 and cal_value <= STOP_LOSS_FRACTION * cal_basis:
                        log("stop-loss hit: value %.2f on basis %.2f" % (cal_value, cal_basis))
                        close_position(account, cal_legs)
                        continue
                    # Time exit: close when the short leg has 1 day or
                    # less to expiry.
                    short_exp = short_expiry_from_legs(cal_legs)
                    if short_exp is not None and (short_exp - today).days <= 1:
                        log("short-leg expiry close: short leg expires %s" % short_exp)
                        close_position(account, cal_legs)
                        continue
                    if MODE == 2:
                        # No 10% exit in Mode 2: the conversion GTC is
                        # the exit. Heal it on every poll while the
                        # calendar is open, like the Mode 1 take-profit.
                        if cal_basis > 0:
                            place_conversion(account, cal_legs, cal_basis)
                        continue
                    # 10% gain exit, any time of day: the fallback for
                    # when no take-profit order is working.
                    if cal_basis > 0 and unrealized >= 0.10 * cal_basis:
                        log("10%% exit hit: unrealized %.2f on basis %.2f" % (unrealized, cal_basis))
                        close_position(account, cal_legs)
                        continue
                    # Keep a standing take-profit in place per
                    # calendar, silent when one is already working.
                    if cal_basis > 0:
                        place_take_profit(account, cal_legs, cal_basis)
            # Entry evaluation runs whenever no unconverted calendar
            # is open — flat, or holding only converted spreads /
            # other lanes' single-expiry positions — while the manage
            # loop above still runs over any open legs. One calendar
            # at a time still holds: while a calendar is open, this
            # block is skipped. (Body indented one extra level: it
            # was the else-branch of the manage loop.)
            if not open_cal:
                # Clean up a stale take-profit first: a credit order left
                # working after its position closed another way must not
                # block the next entry (the entry path ignores credit
                # orders, but the stale order should still be cancelled
                # when Tradier allows it).
                cleanup_stale_take_profit_orders(account)
                # Walk-up entry, no day skip: while flat and in the
                # window, evaluate every poll; an unfilled cycle cools
                # down for 5 minutes before the next one.
                if (entry_start_time() <= now.time() < ENTRY_END
                        and (next_cycle_time is None or now >= next_cycle_time)):
                    spot = get_underlying_price()
                    if MODE == 2:
                        pair, cheapest = find_best_pair_mode2(spot, get_expirations())
                    else:
                        pair, cheapest = find_best_pair(spot, get_expirations())
                    if pair is None:
                        if cheapest is not None:
                            if MODE == 2:
                                log("no pair %squalifying "
                                    "(SPX %.2f, best pair %.2f short %s / long %s "
                                    "%dP/%dC, put IV short %s vs long %s, "
                                    "call IV short %s vs long %s), "
                                    "will retry next poll"
                                    % (CEILING_TEXT, spot, cheapest[4], cheapest[0],
                                       cheapest[1], cheapest[2], cheapest[3],
                                       fmt_iv(cheapest[6]), fmt_iv(cheapest[7]),
                                       fmt_iv(cheapest[8]), fmt_iv(cheapest[9])))
                            else:
                                log("no pair %s"
                                    "(SPX %.2f, best pair %.2f short %s / long %s "
                                    "%dP/%dC), will retry next poll"
                                    % (CEILING_TEXT, spot, cheapest[4], cheapest[0],
                                       cheapest[1], cheapest[2], cheapest[3]))
                        else:
                            log("no pair %s"
                                "(SPX %.2f, no candidate pair had full chain data), "
                                "will retry next poll"
                                % (CEILING_TEXT, spot))
                    else:
                        if MODE == 2:
                            (short_exp, long_exp, put, call, debit, bid,
                             _, _, _, _) = pair
                        else:
                            short_exp, long_exp, put, call, debit = pair
                        # Leg-collision avoidance: if either of this
                        # calendar's strikes is already held in an open
                        # SPX position (any lane), skip this pair and
                        # retry next poll. The strikes move with SPX,
                        # so a later poll will offer clear strikes.
                        held = held_spx_strikes(account)
                        if float(put) in held or float(call) in held:
                            log("entry: skipping pair %dP/%dC, strike%s held "
                                "(SPX %.2f), will retry next poll"
                                % (put, call,
                                   "s" if (float(put) in held
                                           and float(call) in held) else "",
                                   spot))
                            time.sleep(POLL_SECONDS)
                            continue
                        # Hard one-position gate, checked fresh right
                        # before the cycle: the poll-start positions read
                        # may be stale, so never start a walk-up on its
                        # word alone.
                        if has_open_calendar(account):
                            log("entry: a calendar is already open, skipping entry "
                                "(SPX %.2f)" % spot)
                            time.sleep(POLL_SECONDS)
                            continue
                        if MODE == 2:
                            # Walk-up (Option B): target is bid + offset
                            # capped at min(mid, WALK_MAX_DEBIT). The
                            # offset survives strike drift and skips
                            # (collision/non-qualifying polls never
                            # touch it); it advances on an unfilled
                            # attempt and resets on a fill or new day.
                            offset = walk_offset_for_day(today)
                            if WALK_STEP_M2 > 0 and bid <= 0:
                                # Non-positive bid guard, unchanged:
                                # skip the attempt, offset preserved,
                                # retry next poll at a fresh bid.
                                log("entry mode 2: pair bid %.2f is "
                                    "non-positive (mid %.2f, walk offset "
                                    "%.2f kept), skipping entry"
                                    % (bid, debit, offset))
                                time.sleep(POLL_SECONDS)
                                continue
                            target, next_offset = walk_up_target(bid, debit, offset)
                            if target is None:
                                log("entry mode 2: pair mid %.2f is "
                                    "non-positive (bid %.2f, walk offset "
                                    "%.2f kept), skipping entry"
                                    % (debit, bid, offset))
                                time.sleep(POLL_SECONDS)
                                continue
                            log("entry mode 2: SPX %.2f short %s (7DTE) / long %s "
                                "%dP/%dC mid debit %.2f bid %.2f walk target %.2f "
                                "offset %.2f x %d"
                                % (spot, short_exp, long_exp, put, call, debit, bid,
                                   target, offset, CONTRACTS))
                            filled = run_bid_entry(account, short_exp, long_exp,
                                                   put, call, target)
                            if filled:
                                reset_walk_offset()
                                # Place the conversion immediately: a GTC
                                # credit order at debit + $5.30. If the
                                # fill has not shown in positions yet,
                                # the per-poll check above places it on
                                # the next poll.
                                for _, fill_basis, fill_legs in calendar_values(account):
                                    if fill_legs and fill_basis > 0 and len(fill_legs) == 4:
                                        place_conversion(account, fill_legs, fill_basis)
                            else:
                                set_walk_offset(next_offset)
                                next_cycle_time = (datetime.now(TZ)
                                                   + timedelta(seconds=walk_cooldown_seconds()))
                        else:
                            log("entry: SPX %.2f short %s / long %s %dP/%dC modeled debit %.2f x %d"
                                % (spot, short_exp, long_exp, put, call, debit, CONTRACTS))
                            filled = run_walkup_cycle(account, short_exp, long_exp, put, call)
                            if filled:
                                # Place the take-profit immediately: a GTC
                                # credit order at 110% of the debit actually
                                # paid. If the fill has not shown in
                                # positions yet, the per-poll check above
                                # places it on the next poll.
                                for _, fill_basis, fill_legs in calendar_values(account):
                                    if fill_legs and fill_basis > 0:
                                        place_take_profit(account, fill_legs, fill_basis)
                            else:
                                next_cycle_time = datetime.now(TZ) + timedelta(minutes=5)
        except Exception as exc:  # noqa: BLE001 - keep the worker alive
            log("error: %s" % exc)
        time.sleep(POLL_SECONDS)
    return 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        if not API_KEY:
            print("TRADIER_API_KEY is not set", file=sys.stderr)
            sys.exit(1)
        account = resolve_account()
        pnl_snapshot(account)
        sys.exit(0)
    sys.exit(run_once())
