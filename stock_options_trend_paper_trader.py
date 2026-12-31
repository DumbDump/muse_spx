#!/usr/bin/env python3
"""Stock options trend PAPER worker for Railway.

Built Dec 28, 2026 at user instruction: copy of the SPX live trend
worker rules, adapted to stock options (AAPL, AMZN, MSFT) on the
PAPER Tradier host (sandbox.tradier.com, hardcoded — cannot touch
the live account). Dry-run first: ENABLE_TRADING must be "1" to
place orders; unset/any other value = dry-run (logs intended
orders, places nothing, cancels nothing).

Per symbol (one position per symbol, independent state):
- EMA 9/21 on BOTH 15-min and 5-min bars of that symbol must agree:
  bullish -> Bull Put, bearish -> Bear Call.
- Nearest expiry 2-5 DTE (raised from 0-2 Dec 31, 2026: 0-2 DTE
  credits stayed below the $1.00 minimum at delta <= 0.35);
  $5-wide vertical; entry window
  7:00 a.m.-12:00 p.m. PT weekdays; cap 4 round trips/day/symbol;
  3 contracts/order; mid pricing; min credit $1.00, reject credit
  > $2.50; nickel rounding; working entry cancelled if mid credit
  falls below $0.70 or trend flips or window ends.
- Short strike by DELTA: |delta| <= 0.30, closest to 0.30, OTM
  side, from Tradier chain greeks (greeks=true). No greeks -> skip
  entry and log. If credit < $1.00, walk toward the money max
  4 x $2.50 steps, never exceeding 20 delta and never using a held
  strike; still below $1.00 -> skip (no resting floor order).
- Leg-collision avoidance vs held strikes of that symbol (shift
  away from the money in $2.50 steps, max 3).
- Exits: 50% GTC take-profit (+ guarded poll fallback), 5-min
  trend-flip exit, hard exit 12:55 p.m. PT daily (never overnight;
  on a 0DTE expiry that is the expiry-day hard exit), no stop loss.
- $4.90 stretch order only after the primary fills; if both fill
  (6 contracts), one breakeven GTC close at average entry credit.
- No adoption: manages only trades it opened this process run.
- Order tag muse-stock-options-trend-paper.

Symbols via SYMBOLS env (default "AAPL,AMZN,MSFT").
Railway: Procfile line stock-options-trend-paper-worker, paper key
referenced as TRADIER_API_KEY (same paper key as other paper
workers), ENABLE_TRADING unset for dry-run.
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
HOST = "sandbox.tradier.com"
BASE = "https://%s" % HOST
SYMBOLS = [s.strip().upper() for s in
           os.environ.get("SYMBOLS", "AAPL,AMZN,MSFT").split(",") if s.strip()]
MIN_DTE = int(os.environ.get("MIN_DTE", "2"))
MAX_DTE = int(os.environ.get("MAX_DTE", "5"))
API_KEY = os.environ.get("TRADIER_API_KEY", "")
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "0") == "1"
ENTRY_CONTRACTS = int(os.environ.get("ENTRY_CONTRACTS", "3"))
STRETCH_CREDIT = float(os.environ.get("STRETCH_CREDIT", "4.90"))
SPREAD_WIDTH = float(os.environ.get("SPREAD_WIDTH", "5"))
MAX_DELTA = float(os.environ.get("MAX_DELTA", "0.30"))
WALK_STEP = float(os.environ.get("WALK_STEP", "2.50"))
ENTRY_START = dtime(7, 0)
ENTRY_END = dtime(12, 0)
HARD_EXIT = dtime(12, 55)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
PROFIT_TARGET_FRACTION = float(os.environ.get("PROFIT_TARGET_FRACTION", "0.50"))
MIN_CREDIT = float(os.environ.get("MIN_CREDIT", "1.00"))
MAX_CREDIT = float(os.environ.get("MAX_CREDIT", "2.50"))
CANCEL_CREDIT = float(os.environ.get("CANCEL_CREDIT", "0.70"))
MIN_LEG_VOLUME = int(os.environ.get("MIN_LEG_VOLUME", "10"))
MAX_SHIFT_STEPS = int(os.environ.get("MAX_SHIFT_STEPS", "3"))
MAX_CREDIT_STEPS = int(os.environ.get("MAX_CREDIT_STEPS", "4"))
EMA_FAST = int(os.environ.get("EMA_FAST", "9"))
EMA_SLOW = int(os.environ.get("EMA_SLOW", "21"))
ORDER_TAG = os.environ.get("ORDER_TAG", "muse-stock-options-trend-paper")
MAX_ROUND_TRIPS_PER_DAY = max(1, int(os.environ.get("MAX_ROUND_TRIPS_PER_DAY", "4")))


def log(msg):
    print("[%s] %s" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), msg),
          flush=True)


def api_get(path):
    req = urllib.request.Request(BASE + path)
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post_order(account, fields):
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/v1/accounts/%s/orders" % account, data=body, method="POST")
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


def get_positions(account):
    data = api_get("/v1/accounts/%s/positions" % account)
    positions = data.get("positions")
    if not isinstance(positions, dict):
        return []
    pos = positions.get("position")
    if pos is None:
        return []
    return [pos] if isinstance(pos, dict) else pos


def get_price(symbol):
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbol)
    quotes_obj = data.get("quotes")
    if not isinstance(quotes_obj, dict):
        raise ValueError("%s quote unavailable" % symbol)
    quote = quotes_obj.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("%s quote unavailable" % symbol)
    return float(quote["last"])


def option_symbol(symbol, expiry, strike, kind):
    return "%s%s%s%08d" % (symbol, expiry.strftime("%y%m%d"), kind,
                           int(round(float(strike) * 1000)))


def get_expirations(symbol):
    try:
        data = api_get("/v1/markets/options/expirations?symbol=%s"
                       "&includeAllRoots=true" % symbol)
        dates = data["expirations"]["date"]
        if isinstance(dates, str):
            dates = [dates]
        out = sorted(date.fromisoformat(d) for d in dates)
        if out:
            return out
    except Exception as exc:  # noqa: BLE001 - fail closed below
        log("%s expirations failed (%s)" % (symbol, exc))
    return []


def pick_expiry(symbol, today):
    for d in get_expirations(symbol):
        if MIN_DTE <= (d - today).days <= MAX_DTE:
            return d
    return None


def get_chain(symbol, expiry):
    """{(strike, kind): option dict} with greeks, or {}."""
    data = api_get("/v1/markets/options/chains?symbol=%s&expiration=%s"
                   "&greeks=true" % (symbol, expiry.isoformat()))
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


def get_bars(symbol, interval):
    """Regular-session closes, last 4 calendar days (EMA seeding)."""
    today = datetime.now(TZ).date()
    start = today - timedelta(days=4)
    end = today + timedelta(days=1)
    try:
        data = api_get("/v1/markets/timesales?symbol=%s&interval=%s"
                       "&start=%s&end=%s&session_filter=all"
                       % (symbol, interval, start.isoformat(), end.isoformat()))
    except Exception as exc:  # noqa: BLE001
        log("%s timesales failed (%s), no trend this poll" % (symbol, exc))
        return []
    rows = data.get("series", {}).get("data")
    if rows is None:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    closes = []
    for row in rows:
        try:
            hhmm = row.get("time", "")[11:16]
            if not ("09:30" <= hhmm <= "16:00"):
                continue
            closes.append(float(row["close"]))
        except (KeyError, TypeError, ValueError):
            continue
    return closes


def ema(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _ema_direction(closes):
    if len(closes) < EMA_SLOW:
        return None, None, None
    fast, slow = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    if not fast or not slow:
        return None, None, None
    f, s = fast[-1], slow[-1]
    if f > s:
        return "bull", f, s
    if f < s:
        return "bear", f, s
    return None, f, s


def trend_direction(symbol):
    """'bull'/'bear' only when 15m and 5m EMA 9/21 agree."""
    dir15, f15, s15 = _ema_direction(get_bars(symbol, "15min"))
    if dir15 is None:
        return None, f15, s15
    dir5, _f5, _s5 = _ema_direction(get_bars(symbol, "5min"))
    if dir5 is None or dir5 != dir15:
        return None, f15, s15
    return dir15, f15, s15


def trend_direction_5m(symbol):
    return _ema_direction(get_bars(symbol, "5min"))[0]


def held_strikes(account, symbol):
    strikes = set()
    for p in get_positions(account):
        sym = str(p.get("symbol", ""))
        if not sym.startswith(symbol):
            continue
        m = re.search(r"[PC](\d{8})$", sym)
        if m:
            strikes.add(float(m.group(1)) / 1000.0)
    return strikes


def round_nickel(price):
    return round(round(price / 0.05) * 0.05, 2)


def _credit_for(chain, short_strike, long_strike, kind):
    short_opt = chain.get((float(short_strike), kind))
    long_opt = chain.get((float(long_strike), kind))
    if short_opt is None or long_opt is None:
        return None, "missing %s leg at %g/%g" % (kind, short_strike, long_strike)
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


def _opt_delta(opt):
    if not isinstance(opt, dict):
        return None
    greeks = opt.get("greeks")
    if not isinstance(greeks, dict):
        return None
    try:
        return abs(float(greeks["delta"]))
    except (KeyError, TypeError, ValueError):
        return None


def select_spread(symbol, underlying, direction, chain, expiry, held):
    """Returns ((short,long,kind,limit,legs,mid_credit),None) or
    (None, reason). Bull -> Bull Put, bear -> Bear Call."""
    kind = "put" if direction == "bull" else "call"
    strikes = sorted(s for (s, k) in chain if k == kind)
    if not strikes:
        return None, "no %s strikes in chain" % kind
    deltas = {}
    for s_ in strikes:
        d = _opt_delta(chain.get((s_, kind)))
        if d is not None:
            deltas[s_] = d
    if not deltas:
        log("%s: no greeks in %s chain for %s — skipping entry "
            "(delta selection impossible)" % (symbol, kind, expiry))
        return None, "no greeks in chain, delta selection impossible"
    otm = [s_ for s_ in strikes if s_ in deltas and deltas[s_] <= MAX_DELTA
           and (s_ < underlying if kind == "put" else s_ > underlying)]
    if not otm:
        return None, "no OTM %s strike with delta <= %.2f" % (kind, MAX_DELTA)
    short_strike = max(otm, key=lambda s_: deltas[s_])
    toward = WALK_STEP if kind == "put" else -WALK_STEP
    away = -toward

    def long_for(short):
        return short - SPREAD_WIDTH if kind == "put" else short + SPREAD_WIDTH

    def is_held(short):
        return float(short) in held or float(long_for(short)) in held

    shifts = 0
    while is_held(short_strike):
        if shifts >= MAX_SHIFT_STEPS:
            return None, "strikes near %g held after %d shifts, skipping" % (
                short_strike, shifts)
        short_strike += away
        shifts += 1
    if shifts:
        log("%s spread shifted %d step(s) to %g/%g to avoid held strikes"
            % (symbol, shifts, short_strike, long_for(short_strike)))

    credit, steps = None, 0
    while True:
        d = deltas.get(float(short_strike))
        if d is None:
            return None, "no delta for short strike %g, skipping" % short_strike
        if (kind == "put" and short_strike >= underlying) or \
                (kind == "call" and short_strike <= underlying):
            return None, ("walk stopped at the money (%g vs %.2f), "
                          "credit below $%.2f — skipping"
                          % (short_strike, underlying, MIN_CREDIT))
        if d > MAX_DELTA:
            return None, ("walk stopped: %g delta %.3f exceeds %.2f cap, "
                          "credit below $%.2f — skipping"
                          % (short_strike, d, MAX_DELTA, MIN_CREDIT))
        if is_held(short_strike):
            credit = None
        else:
            credit, reason = _credit_for(chain, short_strike,
                                         long_for(short_strike), kind)
            if credit is None:
                return None, reason
            if credit > MAX_CREDIT:
                return None, "credit %.2f above %.2f" % (credit, MAX_CREDIT)
            if credit >= MIN_CREDIT:
                break
        if steps >= MAX_CREDIT_STEPS:
            return None, ("credit %s below $%.2f after %d walk step(s) "
                          "(delta cap %.2f) — skipping"
                          % ("%.2f" % credit if credit is not None else "n/a",
                             MIN_CREDIT, steps, MAX_DELTA))
        short_strike += toward
        steps += 1
    if steps:
        log("%s spread walked %d step(s) toward the money to %g/%g "
            "for $%.2f credit (delta %.3f)"
            % (symbol, steps, short_strike, long_for(short_strike), credit,
               deltas[float(short_strike)]))
    long_strike = long_for(short_strike)
    legs = [
        ("sell_to_open", option_symbol(symbol, expiry, short_strike,
                                       "P" if kind == "put" else "C"),
         ENTRY_CONTRACTS),
        ("buy_to_open", option_symbol(symbol, expiry, long_strike,
                                      "P" if kind == "put" else "C"),
         ENTRY_CONTRACTS),
    ]
    return (short_strike, long_strike, kind, round_nickel(credit),
            legs, credit), None


def get_pending_orders(account):
    data = api_get("/v1/accounts/%s/orders?includeTags=true" % account)
    orders_obj = data.get("orders")
    if not isinstance(orders_obj, dict):
        return []
    orders = orders_obj.get("order")
    if orders is None:
        return []
    if isinstance(orders, dict):
        orders = [orders]
    out = []
    for o in orders:
        if o.get("status") not in ("pending", "open", "partially_filled"):
            continue
        symbols = set()
        legs = o.get("leg")
        if isinstance(legs, dict):
            legs = [legs]
        for leg in legs or []:
            if leg.get("option_symbol"):
                symbols.add(leg["option_symbol"])
        if o.get("option_symbol"):
            symbols.add(o["option_symbol"])
        out.append({"id": o.get("id"), "type": o.get("type"), "tag": o.get("tag"),
                    "symbols": symbols, "raw": o})
    return out


def place_order(account, symbol, order_type, price, legs, duration="day"):
    """legs: [(side, option_symbol, qty)]. Dry-run places nothing."""
    price = round_nickel(price)
    leg_syms = {s for _side, s, _q in legs}
    for o in get_pending_orders(account):
        if o.get("tag") == ORDER_TAG and o["symbols"] & leg_syms and o["type"] == order_type:
            log("SKIPPED %s %s order at %.2f: pending order %s on same legs"
                % (symbol, order_type, price, o["id"]))
            return {"blocked": True, "blocking_order_id": o["id"]}
    if not ENABLE_TRADING:
        log("DRY RUN: would place %s %s order at %.2f: %s tag=%s"
            % (symbol, order_type, price, legs, ORDER_TAG))
        return {"dry_run": True}
    fields = {"class": "multileg", "symbol": symbol, "type": order_type,
              "duration": duration, "price": "%.2f" % price, "tag": ORDER_TAG}
    for i, (side, sym, qty) in enumerate(legs):
        fields["option_symbol[%d]" % i] = sym
        fields["side[%d]" % i] = side
        fields["quantity[%d]" % i] = str(qty)
    resp = api_post_order(account, fields)
    order = resp.get("order", resp)
    log("PLACED %s %s order id=%s price=%.2f legs=%s"
        % (symbol, order_type, order.get("id"), price, legs))
    return resp


def cancel_confirmed(account, order_id):
    if not ENABLE_TRADING:
        log("DRY RUN: would cancel order %s" % order_id)
        return True
    try:
        req = urllib.request.Request(
            BASE + "/v1/accounts/%s/orders/%s" % (account, order_id),
            method="DELETE")
        req.add_header("Accept", "application/json")
        req.add_header("Authorization", "Bearer %s" % API_KEY)
        with urllib.request.urlopen(req, timeout=30) as resp:
            json.loads(resp.read().decode("utf-8"))
        return True
    except Exception as exc:  # noqa: BLE001
        log("cancel of order %s refused (%s), checking if still pending"
            % (order_id, exc))
    try:
        return all(str(o["id"]) != str(order_id)
                   for o in get_pending_orders(account))
    except Exception:  # noqa: BLE001
        return False


def order_pending(account, order_id):
    return any(str(o["id"]) == str(order_id)
               for o in get_pending_orders(account))


class SymbolState:
    def __init__(self, symbol):
        self.symbol = symbol
        self.working_entry = None    # dict: id, direction, legs, credit, expiry
        self.stretch_entry = None
        self.primary_filled = False
        self.stretch_filled = False
        self.working_gtc = None
        self.breakeven_active = False
        self.flat_polls = 0
        self.cap_date = None
        self.round_trips = 0

    def cap_ok(self, today):
        if self.cap_date != today:
            self.cap_date, self.round_trips = today, 0
        return self.round_trips < MAX_ROUND_TRIPS_PER_DAY

    def reset_trade(self):
        self.working_entry = self.stretch_entry = None
        self.primary_filled = self.stretch_filled = False
        self.working_gtc = None
        self.breakeven_active = False
        self.flat_polls = 0


def hard_exit_due(now):
    return now.time() >= HARD_EXIT


def spread_position(account, entry):
    """Open legs matching entry's option symbols, or []."""
    if not entry:
        return []
    want = {s for _side, s, _q in entry["legs"]}
    return [p for p in get_positions(account) if p.get("symbol") in want]


def position_credit_and_buyback(account, entry, legs):
    """(credit/share received, buyback/share at mids) from cost basis
    and live quotes; (0, None) when unreadable."""
    try:
        basis = sum(float(p.get("cost_basis") or 0) for p in legs)
        contracts = max(abs(int(float(p["quantity"]))) for p in legs)
        credit = -basis / (100.0 * contracts) if contracts else 0
    except (KeyError, TypeError, ValueError):
        return 0, None
    symbols = ",".join(p["symbol"] for p in legs)
    try:
        data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbols)
        quotes = data["quotes"]["quote"]
        if isinstance(quotes, dict):
            quotes = [quotes]
        mids = {q["symbol"]: (float(q["bid"]) + float(q["ask"])) / 2.0
                for q in quotes}
        buyback = sum((mids[p["symbol"]] if int(float(p["quantity"])) < 0
                       else -mids[p["symbol"]]) for p in legs)
        return credit, round(buyback, 2)
    except Exception:  # noqa: BLE001
        return credit, None


def close_legs_for(legs):
    return [("buy_to_close" if float(p["quantity"]) < 0 else "sell_to_close",
             p["symbol"], abs(int(float(p["quantity"])))) for p in legs]


def close_position(account, state, legs, reason, buyback):
    if state.working_gtc is not None:
        if cancel_confirmed(account, state.working_gtc):
            state.working_gtc = None
    price = max(0.05, round_nickel(buyback)) if buyback else 0.05
    log("%s closing (%s) at debit %.2f" % (state.symbol, reason, price))
    return place_order(account, state.symbol, "debit", price, close_legs_for(legs))


def poll_symbol(account, state, now):
    symbol = state.symbol
    today = now.date()
    entry = state.working_entry
    legs = spread_position(account, entry) if entry else []

    # Fill detection: tracked entry gone from pending + position open.
    if entry and not state.primary_filled and legs \
            and not order_pending(account, entry["id"]):
        state.primary_filled = True
        log("%s primary entry filled (%s %g/%g)"
            % (symbol, entry["kind"], entry["short_strike"], entry["long_strike"]))
    if state.stretch_entry and not state.stretch_filled and legs \
            and not order_pending(account, state.stretch_entry["id"]):
        state.stretch_filled = True
        log("%s stretch entry filled" % symbol)

    if legs:
        state.flat_polls = 0
        credit, buyback = position_credit_and_buyback(account, entry, legs)
        contracts = max(abs(int(float(p["quantity"]))) for p in legs)
        # Stretch only after primary fills.
        if state.primary_filled and state.stretch_entry is None \
                and not state.stretch_filled and now.time() < ENTRY_END:
            resp = place_order(account, symbol, "credit", STRETCH_CREDIT,
                               entry["legs"])
            if not resp.get("blocked") and not resp.get("dry_run"):
                state.stretch_entry = {"id": resp.get("order", resp).get("id")}
        # Both filled -> breakeven GTC for all contracts.
        if state.primary_filled and state.stretch_filled \
                and contracts >= 2 * ENTRY_CONTRACTS \
                and not state.breakeven_active and credit > 0:
            if state.working_gtc is None or cancel_confirmed(account, state.working_gtc):
                resp = place_order(account, symbol, "debit", credit,
                                   close_legs_for(legs), duration="day")
                if not resp.get("blocked") and not resp.get("dry_run"):
                    state.working_gtc = resp.get("order", resp).get("id")
                    state.breakeven_active = True
                    log("%s breakeven GTC at %.2f (both entries filled)"
                        % (symbol, credit))
        # Standing 50% take-profit GTC.
        if state.working_gtc is None and not state.breakeven_active and credit > 0:
            resp = place_order(account, symbol, "debit",
                               PROFIT_TARGET_FRACTION * credit,
                               close_legs_for(legs), duration="day")
            if not resp.get("blocked") and not resp.get("dry_run"):
                state.working_gtc = resp.get("order", resp).get("id")
        # Exits: hard, flip, profit-target fallback (GTC not working).
        if hard_exit_due(now):
            close_position(account, state, legs, "hard exit 12:55 PT", buyback)
            return
        dir5 = trend_direction_5m(symbol)
        if dir5 and entry and dir5 != entry["direction"]:
            log("%s 5-min trend flip: position %s, EMA now %s — closing"
                % (symbol, entry["direction"], dir5))
            if state.stretch_entry and not state.stretch_filled:
                cancel_confirmed(account, state.stretch_entry["id"])
            close_position(account, state, legs, "5-min trend flip", buyback)
            return
        if credit > 0 and buyback is not None \
                and buyback <= PROFIT_TARGET_FRACTION * credit \
                and (state.working_gtc is None
                     or not order_pending(account, state.working_gtc)):
            close_position(account, state, legs, "50% profit target", buyback)
        return

    # Flat. If a trade was tracked, confirm flat twice, then count it.
    if entry and (state.primary_filled or state.stretch_filled):
        state.flat_polls += 1
        if state.flat_polls < 2:
            return
        state.round_trips += 1
        log("%s round-trip %d/%d completed today"
            % (symbol, state.round_trips, MAX_ROUND_TRIPS_PER_DAY))
        if state.working_gtc is not None:
            cancel_confirmed(account, state.working_gtc)
        state.reset_trade()
        return

    # Working (unfilled) entry: cancel on flip / window end / thin credit.
    direction, ema_fast, ema_slow = (None, None, None)
    if entry and not state.primary_filled:
        if now.time() >= ENTRY_END or hard_exit_due(now):
            if cancel_confirmed(account, entry["id"]):
                state.reset_trade()
            return
        direction, ema_fast, ema_slow = trend_direction(symbol)
        if direction != entry["direction"]:
            log("%s trend changed while entry working — cancelling" % symbol)
            if cancel_confirmed(account, entry["id"]):
                state.reset_trade()
            return
        return  # entry still working, trend intact

    # New entry.
    if now.weekday() >= 5 or not (ENTRY_START <= now.time() < ENTRY_END):
        return
    if not state.cap_ok(today):
        return
    if direction is None:
        direction, ema_fast, ema_slow = trend_direction(symbol)
    if direction is None:
        return
    expiry = pick_expiry(symbol, today)
    if expiry is None:
        log("%s: no expiry within %d-%d DTE, skipping"
            % (symbol, MIN_DTE, MAX_DTE))
        return
    # No entry on top of a working credit order for this symbol.
    for o in get_pending_orders(account):
        if o.get("tag") == ORDER_TAG and o["type"] == "credit" and any(
                s.startswith(symbol) for s in o["symbols"]):
            log("%s: pending credit order %s working, skipping entry"
                % (symbol, o["id"]))
            return
    underlying = get_price(symbol)
    chain = get_chain(symbol, expiry)
    selected, reason = select_spread(symbol, underlying, direction, chain,
                                     expiry, held_strikes(account, symbol))
    if selected is None:
        log("%s %s entry skipped: %s" % (symbol, direction, reason))
        return
    short_strike, long_strike, kind, limit, legs_, mid_credit = selected
    if mid_credit < CANCEL_CREDIT:
        log("%s mid credit %.2f below $%.2f — no entry"
            % (symbol, mid_credit, CANCEL_CREDIT))
        return
    log("entry: %s %.2f %s EMA %d %.2f / EMA %d %.2f, %s %g/%g %s exp %s "
        "primary limit %.2f x %d (stretch %.2f after primary fills)"
        % (symbol, underlying, direction, EMA_FAST, ema_fast or 0,
           EMA_SLOW, ema_slow or 0, kind, short_strike, long_strike,
           "bull put" if kind == "put" else "bear call",
           expiry.isoformat(), limit, ENTRY_CONTRACTS, STRETCH_CREDIT))
    resp = place_order(account, symbol, "credit", limit, legs_)
    if resp.get("blocked") or resp.get("dry_run"):
        return
    state.working_entry = {
        "id": resp.get("order", resp).get("id"), "direction": direction,
        "short_strike": short_strike, "long_strike": long_strike,
        "kind": kind, "expiry": expiry, "legs": legs_, "credit": limit,
    }


def run_once():
    if not API_KEY:
        log("TRADIER_API_KEY is not set, exiting")
        return 1
    account = resolve_account()
    log("account %s connected (PAPER host %s, trading %s, symbols %s, "
        "contracts %d/order, stretch %.2f, spread $%g, expiry %d-%d DTE, "
        "short delta<=%.2f, "
        "min credit %.2f, EMA %d/%d 15-min+5-min, hard exit %s PT, "
        "max %d round-trip(s)/day/symbol, tag %s)"
        % (account, HOST, "ENABLED" if ENABLE_TRADING else "dry-run",
           ",".join(SYMBOLS), ENTRY_CONTRACTS, STRETCH_CREDIT, SPREAD_WIDTH,
           MIN_DTE, MAX_DTE,
           MAX_DELTA, MIN_CREDIT, EMA_FAST, EMA_SLOW,
           HARD_EXIT.strftime("%H:%M"), MAX_ROUND_TRIPS_PER_DAY, ORDER_TAG))
    states = {s: SymbolState(s) for s in SYMBOLS}
    while True:
        now = datetime.now(TZ)
        for symbol in SYMBOLS:
            try:
                poll_symbol(account, states[symbol], now)
            except Exception as exc:  # noqa: BLE001 - one symbol must not kill others
                log("%s poll failed: %s" % (symbol, exc))
        log("heartbeat: %s" % " | ".join(
            "%s %s rt %d/%d" % (s, "open" if states[s].primary_filled else
                                "working" if states[s].working_entry else "flat",
                                states[s].round_trips, MAX_ROUND_TRIPS_PER_DAY)
            for s in SYMBOLS))
        time.sleep(POLL_SECONDS)


def main():
    return run_once()


if __name__ == "__main__":
    sys.exit(main())
