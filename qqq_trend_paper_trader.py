#!/usr/bin/env python3
"""QQQ 0DTE trend PAPER worker for Railway.

Built Jan 1, 2027 at user instruction: QQQ 0DTE trend worker,
1 contract, $0.40 minimum premium, exit at 50% profit. Paper host
only (sandbox.tradier.com, hardcoded — cannot touch the live
account). Dry-run first: ENABLE_TRADING must be "1" to place
orders; unset/any other value = dry-run (logs intended orders,
places nothing, cancels nothing).

Rules (SPX trend clone, scaled to QQQ):
- EMA 9/21 on BOTH 15-min and 5-min QQQ bars must agree:
  bullish -> Bull Put, bearish -> Bear Call.
- 0DTE only: expiry must be today (QQQ lists daily expiries
  Mon-Fri; on a day with no QQQ expiry the worker skips).
- Chain check Jan 1, 2027 (Tradier sandbox): QQQ strikes are $1
  apart near the money ($5 outside ~+/-6%). Spread is $2 wide:
  $0.40 on $2 = 20% of width, same ratio as SPX $1.00 on $5;
  $1-wide would need 40% of width (short leg far too close).
  Max loss at $0.40 credit = $1.60/share ($160/contract).
- Short leg starts ~0.5% OTM (snapped to the nearest $1 strike);
  if mid credit < $0.40, walk toward the money in $1 steps, max
  4 steps, never ITM; still below $0.40 -> skip. Credit above
  $1.00 (50% of width) rejected as too close to the money.
- 1 contract/order, cap 4 round trips/day, one position at a
  time, entry window 7:00 a.m.-12:00 p.m. PT weekdays, mid
  pricing, penny rounding (QQQ is penny-pilot).
- Leg-collision avoidance vs held QQQ strikes in the paper
  account (shift away from the money in $1 steps, max 3).
- Exits: standing day-duration take-profit at 50% of credit
  (day, not GTC — Tradier rejected GTC orders Dec 31, 2026),
  plus guarded poll fallback, 5-min trend-flip exit, hard exit
  12:55 p.m. PT. No stop loss, no stretch order (1-contract cap).
- No adoption: manages only trades it opened this process run;
  a restart orphans an open spread (same as SPX 0DTE live).
- QQQ options are American-style: short ITM leg can be assigned
  early; hard exit 12:55 p.m. PT keeps the window short.
- Order tag muse-qqq-trend-paper.

Railway: Procfile line qqq-trend-paper-worker, paper key as
TRADIER_API_KEY (reference another paper service's variable),
ENABLE_TRADING unset for dry-run, =1 to enable paper trading.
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
SYMBOL = "QQQ"
API_KEY = os.environ.get("TRADIER_API_KEY", "")
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "0") == "1"
ENTRY_CONTRACTS = int(os.environ.get("ENTRY_CONTRACTS", "1"))
SPREAD_WIDTH = float(os.environ.get("SPREAD_WIDTH", "2"))
OTM_PCT = float(os.environ.get("OTM_PCT", "0.005"))
WALK_STEP = float(os.environ.get("WALK_STEP", "1"))
ENTRY_START = dtime(7, 0)
ENTRY_END = dtime(12, 0)
HARD_EXIT = dtime(12, 55)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
PROFIT_TARGET_FRACTION = float(os.environ.get("PROFIT_TARGET_FRACTION", "0.50"))
MIN_CREDIT = float(os.environ.get("MIN_CREDIT", "0.40"))
MAX_CREDIT = float(os.environ.get("MAX_CREDIT", "1.00"))
MAX_SHIFT_STEPS = int(os.environ.get("MAX_SHIFT_STEPS", "3"))
MAX_CREDIT_STEPS = int(os.environ.get("MAX_CREDIT_STEPS", "4"))
EMA_FAST = int(os.environ.get("EMA_FAST", "9"))
EMA_SLOW = int(os.environ.get("EMA_SLOW", "21"))
ORDER_TAG = os.environ.get("ORDER_TAG", "muse-qqq-trend-paper")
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


def get_price():
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % SYMBOL)
    quotes_obj = data.get("quotes")
    if not isinstance(quotes_obj, dict):
        raise ValueError("QQQ quote unavailable")
    quote = quotes_obj.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("QQQ quote unavailable")
    return float(quote["last"])


def option_symbol(expiry, strike, kind):
    return "%s%s%s%08d" % (SYMBOL, expiry.strftime("%y%m%d"), kind,
                           int(round(float(strike) * 1000)))


def get_expirations():
    try:
        data = api_get("/v1/markets/options/expirations?symbol=%s"
                       "&includeAllRoots=true" % SYMBOL)
        dates = data["expirations"]["date"]
        if isinstance(dates, str):
            dates = [dates]
        return sorted(date.fromisoformat(d) for d in dates)
    except Exception as exc:  # noqa: BLE001 - fail closed below
        log("QQQ expirations failed (%s)" % exc)
    return []


def pick_expiry(today):
    """0DTE only: today's expiry, or None (no QQQ expiry today)."""
    return today if today in get_expirations() else None


def get_chain(expiry):
    """{(strike, kind): option dict}, or {}."""
    data = api_get("/v1/markets/options/chains?symbol=%s&expiration=%s"
                   "&greeks=false" % (SYMBOL, expiry.isoformat()))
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
    """Regular-session closes, last 4 calendar days (EMA seeding)."""
    today = datetime.now(TZ).date()
    start = today - timedelta(days=4)
    end = today + timedelta(days=1)
    try:
        data = api_get("/v1/markets/timesales?symbol=%s&interval=%s"
                       "&start=%s&end=%s&session_filter=all"
                       % (SYMBOL, interval, start.isoformat(), end.isoformat()))
    except Exception as exc:  # noqa: BLE001
        log("QQQ timesales failed (%s), no trend this poll" % exc)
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


def trend_direction():
    """'bull'/'bear' only when 15m and 5m EMA 9/21 agree."""
    dir15, f15, s15 = _ema_direction(get_bars("15min"))
    if dir15 is None:
        return None, f15, s15
    dir5, _f5, _s5 = _ema_direction(get_bars("5min"))
    if dir5 is None or dir5 != dir15:
        return None, f15, s15
    return dir15, f15, s15


def trend_direction_5m():
    return _ema_direction(get_bars("5min"))[0]


def held_strikes(account):
    strikes = set()
    for p in get_positions(account):
        sym = str(p.get("symbol", ""))
        if not sym.startswith(SYMBOL):
            continue
        m = re.search(r"[PC](\d{8})$", sym)
        if m:
            strikes.add(float(m.group(1)) / 1000.0)
    return strikes


def round_cent(price):
    return round(price + 1e-9, 2)


def _credit_for(chain, short_strike, long_strike, kind):
    short_opt = chain.get((float(short_strike), kind))
    long_opt = chain.get((float(long_strike), kind))
    if short_opt is None or long_opt is None:
        return None, "missing %s leg at %g/%g" % (kind, short_strike, long_strike)
    for opt, label in ((short_opt, "short"), (long_opt, "long")):
        try:
            if float(opt["bid"]) <= 0 or float(opt["ask"]) <= 0:
                return None, "%s %s leg has no two-sided quote" % (label, kind)
        except (KeyError, TypeError, ValueError):
            return None, "%s %s leg quote unreadable" % (label, kind)
    return round(chain_mid(short_opt) - chain_mid(long_opt), 2), None


def select_spread(underlying, direction, chain, expiry, held):
    """Returns ((short,long,kind,limit,legs,mid_credit),None) or
    (None, reason). Bull -> Bull Put, bear -> Bear Call. Short leg
    starts ~OTM_PCT out of the money, walks $1 steps toward the
    money until mid credit >= MIN_CREDIT (max MAX_CREDIT_STEPS,
    never ITM)."""
    kind = "put" if direction == "bull" else "call"
    if kind == "put":
        short_strike = float(round(underlying * (1 - OTM_PCT)))
        toward, away = WALK_STEP, -WALK_STEP
    else:
        short_strike = float(round(underlying * (1 + OTM_PCT)))
        toward, away = -WALK_STEP, WALK_STEP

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
        log("QQQ spread shifted %d step(s) to %g/%g to avoid held strikes"
            % (shifts, short_strike, long_for(short_strike)))

    credit, steps = None, 0
    while True:
        if (kind == "put" and short_strike >= underlying) or \
                (kind == "call" and short_strike <= underlying):
            return None, ("walk stopped at the money (%g vs %.2f), "
                          "credit below $%.2f — skipping"
                          % (short_strike, underlying, MIN_CREDIT))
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
                          "— skipping"
                          % ("%.2f" % credit if credit is not None else "n/a",
                             MIN_CREDIT, steps))
        short_strike += toward
        steps += 1
    if steps:
        log("QQQ spread walked %d step(s) toward the money to %g/%g "
            "for $%.2f credit"
            % (steps, short_strike, long_for(short_strike), credit))
    long_strike = long_for(short_strike)
    legs = [
        ("sell_to_open", option_symbol(expiry, short_strike,
                                       "P" if kind == "put" else "C"),
         ENTRY_CONTRACTS),
        ("buy_to_open", option_symbol(expiry, long_strike,
                                      "P" if kind == "put" else "C"),
         ENTRY_CONTRACTS),
    ]
    return (short_strike, long_strike, kind, round_cent(credit),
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


def place_order(account, order_type, price, legs, duration="day"):
    """legs: [(side, option_symbol, qty)]. Dry-run places nothing."""
    price = round_cent(price)
    leg_syms = {s for _side, s, _q in legs}
    for o in get_pending_orders(account):
        if o.get("tag") == ORDER_TAG and o["symbols"] & leg_syms \
                and o["type"] == order_type:
            log("SKIPPED QQQ %s order at %.2f: pending order %s on same legs"
                % (order_type, price, o["id"]))
            return {"blocked": True, "blocking_order_id": o["id"]}
    if not ENABLE_TRADING:
        log("DRY RUN: would place QQQ %s order at %.2f: %s tag=%s"
            % (order_type, price, legs, ORDER_TAG))
        return {"dry_run": True}
    fields = {"class": "multileg", "symbol": SYMBOL, "type": order_type,
              "duration": duration, "price": "%.2f" % price, "tag": ORDER_TAG}
    for i, (side, sym, qty) in enumerate(legs):
        fields["option_symbol[%d]" % i] = sym
        fields["side[%d]" % i] = side
        fields["quantity[%d]" % i] = str(qty)
    resp = api_post_order(account, fields)
    order = resp.get("order", resp)
    log("PLACED QQQ %s order id=%s price=%.2f legs=%s"
        % (order_type, order.get("id"), price, legs))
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


class State:
    def __init__(self):
        self.working_entry = None  # dict: id, direction, legs, credit, expiry
        self.primary_filled = False
        self.working_tp = None
        self.flat_polls = 0
        self.cap_date = None
        self.round_trips = 0

    def cap_ok(self, today):
        if self.cap_date != today:
            self.cap_date, self.round_trips = today, 0
        return self.round_trips < MAX_ROUND_TRIPS_PER_DAY

    def reset_trade(self):
        self.working_entry = None
        self.primary_filled = False
        self.working_tp = None
        self.flat_polls = 0


def hard_exit_due(now):
    return now.time() >= HARD_EXIT


def spread_position(account, entry):
    """Open legs matching entry's option symbols, or []."""
    if not entry:
        return []
    want = {s for _side, s, _q in entry["legs"]}
    return [p for p in get_positions(account) if p.get("symbol") in want]


def position_credit_and_buyback(legs):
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
    if state.working_tp is not None:
        if cancel_confirmed(account, state.working_tp):
            state.working_tp = None
    price = max(0.01, round_cent(buyback)) if buyback else 0.01
    log("QQQ closing (%s) at debit %.2f" % (reason, price))
    return place_order(account, "debit", price, close_legs_for(legs))


def poll(account, state, now):
    today = now.date()
    entry = state.working_entry
    legs = spread_position(account, entry) if entry else []

    # Fill detection: tracked entry gone from pending + position open.
    if entry and not state.primary_filled and legs \
            and not order_pending(account, entry["id"]):
        state.primary_filled = True
        log("QQQ primary entry filled (%s %g/%g)"
            % (entry["kind"], entry["short_strike"], entry["long_strike"]))

    if legs:
        state.flat_polls = 0
        credit, buyback = position_credit_and_buyback(legs)
        # Standing 50% take-profit, day duration.
        if state.working_tp is None and credit > 0:
            resp = place_order(account, "debit",
                               PROFIT_TARGET_FRACTION * credit,
                               close_legs_for(legs), duration="day")
            if not resp.get("blocked") and not resp.get("dry_run"):
                state.working_tp = resp.get("order", resp).get("id")
                log("QQQ 50%% take-profit working at %.2f (credit %.2f)"
                    % (PROFIT_TARGET_FRACTION * credit, credit))
        # Exits: hard, flip, profit-target fallback (TP not working).
        if hard_exit_due(now):
            close_position(account, state, legs, "hard exit 12:55 PT", buyback)
            return
        dir5 = trend_direction_5m()
        if dir5 and entry and dir5 != entry["direction"]:
            log("QQQ 5-min trend flip: position %s, EMA now %s — closing"
                % (entry["direction"], dir5))
            close_position(account, state, legs, "5-min trend flip", buyback)
            return
        if credit > 0 and buyback is not None \
                and buyback <= PROFIT_TARGET_FRACTION * credit \
                and (state.working_tp is None
                     or not order_pending(account, state.working_tp)):
            close_position(account, state, legs, "50% profit target", buyback)
        return

    # Flat. If a trade was tracked, confirm flat twice, then count it.
    if entry and state.primary_filled:
        state.flat_polls += 1
        if state.flat_polls < 2:
            return
        state.round_trips += 1
        log("QQQ round-trip %d/%d completed today"
            % (state.round_trips, MAX_ROUND_TRIPS_PER_DAY))
        if state.working_tp is not None:
            cancel_confirmed(account, state.working_tp)
        state.reset_trade()
        return

    # Working (unfilled) entry: cancel on flip / window end.
    direction, ema_fast, ema_slow = (None, None, None)
    if entry and not state.primary_filled:
        if now.time() >= ENTRY_END or hard_exit_due(now):
            if cancel_confirmed(account, entry["id"]):
                state.reset_trade()
            return
        direction, ema_fast, ema_slow = trend_direction()
        if direction != entry["direction"]:
            log("QQQ trend changed while entry working — cancelling")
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
        direction, ema_fast, ema_slow = trend_direction()
    if direction is None:
        return
    expiry = pick_expiry(today)
    if expiry is None:
        log("QQQ: no 0DTE expiry today (%s), skipping" % today.isoformat())
        return
    # No entry on top of a working credit order of ours.
    for o in get_pending_orders(account):
        if o.get("tag") == ORDER_TAG and o["type"] == "credit":
            log("QQQ: pending credit order %s working, skipping entry"
                % o["id"])
            return
    underlying = get_price()
    chain = get_chain(expiry)
    selected, reason = select_spread(underlying, direction, chain,
                                     expiry, held_strikes(account))
    if selected is None:
        log("QQQ %s entry skipped: %s" % (direction, reason))
        return
    short_strike, long_strike, kind, limit, legs_, mid_credit = selected
    log("entry: QQQ %.2f %s EMA %d %.2f / EMA %d %.2f, %s %g/%g exp %s "
        "limit %.2f x %d"
        % (underlying, direction, EMA_FAST, ema_fast or 0,
           EMA_SLOW, ema_slow or 0,
           "bull put" if kind == "put" else "bear call",
           short_strike, long_strike, expiry.isoformat(), limit,
           ENTRY_CONTRACTS))
    resp = place_order(account, "credit", limit, legs_)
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
    log("account %s connected (PAPER host %s, trading %s, QQQ 0DTE trend, "
        "contracts %d/order, spread $%g, short %.1f%% OTM, min credit %.2f, "
        "50%% day take-profit, EMA %d/%d 15-min+5-min, flip exit, "
        "hard exit %s PT, max %d round-trip(s)/day, tag %s)"
        % (account, HOST, "ENABLED" if ENABLE_TRADING else "dry-run",
           ENTRY_CONTRACTS, SPREAD_WIDTH, OTM_PCT * 100, MIN_CREDIT,
           EMA_FAST, EMA_SLOW, HARD_EXIT.strftime("%H:%M"),
           MAX_ROUND_TRIPS_PER_DAY, ORDER_TAG))
    state = State()
    while True:
        now = datetime.now(TZ)
        try:
            poll(account, state, now)
        except Exception as exc:  # noqa: BLE001 - keep polling
            log("QQQ poll failed: %s" % exc)
        log("heartbeat: QQQ %s rt %d/%d"
            % ("open" if state.primary_filled else
               "working" if state.working_entry else "flat",
               state.round_trips, MAX_ROUND_TRIPS_PER_DAY))
        time.sleep(POLL_SECONDS)


def main():
    return run_once()


if __name__ == "__main__":
    sys.exit(main())
