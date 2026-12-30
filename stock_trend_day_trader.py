#!/usr/bin/env python3
"""Stock trend day-trading PAPER worker for Railway.

Paper only: host hardcoded to sandbox.tradier.com, refuses any other
host, so it cannot touch the live account. ENABLE_TRADING must be
"1" to place orders; otherwise dry-run (default): intended orders
are logged and fills simulated at the quoted price so exits, caps
and heartbeat behave as they would live, but nothing is placed.

Per-stock config, five parameters each: symbol, quantity,
gain_to_exit ($/share), direction (long/short/both),
timeframe_minutes (default 5, minimum 1). Override with STOCK_CONFIG
env, either JSON list of objects or comma list
"SYM:QTY:GAIN:DIR[:TF],..." e.g. "NOK:120:0.20:both:5,AMC:250:0.10:long".
Defaults are liquid sub-$10 names sized ~$1,000/stock, gain ~2-3%.

- Trend: EMA 9/21 on bars of the stock's timeframe. Tradier
  timesales only serves 1/5/15-min, so 1-min closes are fetched
  (last 4 calendar days, regular session) and aggregated into
  timeframe buckets aligned to the 09:30 ET open. Bullish EMA9>EMA21
  -> long entry if direction allows; bearish -> short if allowed.
- Entry window 6:35 a.m.-12:30 p.m. PT weekdays. One position per
  stock. Max round trips/day per stock: MAX_ROUND_TRIPS_PER_DAY
  env, default 4 (resets midnight PT and on restart).
- Orders: market day equity orders (buy / sell_short to enter,
  sell / buy_to_cover to exit), tagged muse-stock-trend. Entry
  price tracked from the quote at entry (paper fills are near it).
- Exits: gain/share >= gain_to_exit, trend flip against the
  position, hard exit 12:55 p.m. PT (flat overnight, day trade
  only). NO stop loss unless STOP_PER_SHARE env is set (>0):
  exit when loss/share reaches it. Default off.
- Flip cooldown: after a trend-flip exit, no re-entry in that
  symbol for FLIP_COOLDOWN_MINUTES (env, default 60, 0 disables).
  Gain/hard/stop exits do not trigger the cooldown.
- ADOPTION (differs from option workers' no-adoption): on startup,
  existing positions in configured symbols are adopted (quantity
  sign = direction, entry = cost_basis/|qty|) so gain/flip/hard
  exits still apply after a restart. Positions in other symbols
  are never touched. Note: adoption cannot tell this worker's
  shares from manual shares of the same symbol.
- Heartbeat log line each poll with per-stock state.

Railway setup (later push step): service from this file,
TRADIER_API_KEY = paper key, ENABLE_TRADING unset/0 for dry-run.
Procfile line needed: stock-trend-day-worker: python stock_trend_day_trader.py
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
HOST = "sandbox.tradier.com"
BASE = "https://%s" % HOST
API_KEY = os.environ.get("TRADIER_API_KEY", "")
ORDER_TAG = os.environ.get("ORDER_TAG", "muse-stock-trend")
ENTRY_START = dtime(6, 35)
ENTRY_END = dtime(12, 30)
HARD_EXIT = dtime(12, 55)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
EMA_FAST = int(os.environ.get("EMA_FAST", "9"))
EMA_SLOW = int(os.environ.get("EMA_SLOW", "21"))
MAX_ROUND_TRIPS_PER_DAY = max(1, int(os.environ.get("MAX_ROUND_TRIPS_PER_DAY", "4")))
STOP_PER_SHARE = float(os.environ.get("STOP_PER_SHARE", "0") or 0)
FLIP_COOLDOWN_MINUTES = max(0, int(os.environ.get("FLIP_COOLDOWN_MINUTES", "60")))

DEFAULT_CONFIG = [
    ("NOK", 120, 0.20, "both", 5), ("CIFR", 150, 0.20, "both", 5),
    ("USAR", 160, 0.15, "both", 5), ("ONDS", 200, 0.15, "both", 5),
    ("MARA", 200, 0.12, "both", 5), ("AMC", 250, 0.10, "both", 5),
    ("STLA", 300, 0.08, "both", 5), ("SMR", 330, 0.08, "both", 5),
    ("GRAB", 360, 0.07, "both", 5), ("NIO", 375, 0.07, "both", 5),
]


def trading_enabled():
    return os.environ.get("ENABLE_TRADING", "0") == "1"


def log(msg):
    print("[%s] %s" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), msg), flush=True)


def parse_config(raw=None):
    """Return list of dicts. raw: STOCK_CONFIG env value or None for
    defaults. Timeframe defaults 5, clamped to minimum 1."""
    rows = []
    if raw is None:
        raw = os.environ.get("STOCK_CONFIG", "").strip()
    if not raw:
        rows = [dict(symbol=s, quantity=q, gain_to_exit=g, direction=d,
                     timeframe_minutes=tf) for s, q, g, d, tf in DEFAULT_CONFIG]
    elif raw.startswith("["):
        for item in json.loads(raw):
            rows.append(dict(
                symbol=str(item["symbol"]).upper(),
                quantity=int(item["quantity"]),
                gain_to_exit=float(item["gain_to_exit"]),
                direction=str(item.get("direction", "both")).lower(),
                timeframe_minutes=int(item.get("timeframe_minutes", 5))))
    else:
        for part in raw.split(","):
            bits = part.strip().split(":")
            if len(bits) < 4:
                raise ValueError("bad STOCK_CONFIG entry %r" % part)
            rows.append(dict(
                symbol=bits[0].upper(), quantity=int(bits[1]),
                gain_to_exit=float(bits[2]), direction=bits[3].lower(),
                timeframe_minutes=int(bits[4]) if len(bits) > 4 else 5))
    for r in rows:
        if r["direction"] not in ("long", "short", "both"):
            raise ValueError("bad direction %r for %s" % (r["direction"], r["symbol"]))
        if r["quantity"] <= 0 or r["gain_to_exit"] <= 0:
            raise ValueError("quantity/gain must be > 0 for %s" % r["symbol"])
        r["timeframe_minutes"] = max(1, r["timeframe_minutes"])
    return rows


def api_get(path):
    req = urllib.request.Request(BASE + path)
    req.add_header("Accept", "application/json")
    req.add_header("Authorization", "Bearer %s" % API_KEY)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def api_post_order(account, fields):
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(BASE + "/v1/accounts/%s/orders" % account,
                                 data=body, method="POST")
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


def get_quote(symbol):
    data = api_get("/v1/markets/quotes?symbols=%s&greeks=false" % symbol)
    quotes = data.get("quotes")
    if not isinstance(quotes, dict):
        raise ValueError("%s quote unavailable" % symbol)
    quote = quotes.get("quote")
    if isinstance(quote, list):
        quote = quote[0] if quote else None
    if not isinstance(quote, dict) or quote.get("last") is None:
        raise ValueError("%s quote unavailable" % symbol)
    return float(quote["last"])


def get_1min_closes(symbol):
    """1-min closes, regular session, last 4 calendar days (EMA seed
    valid from the open). Returns [(et_hhmm, close), ...]."""
    today = datetime.now(TZ).date()
    start, end = today - timedelta(days=4), today + timedelta(days=1)
    try:
        data = api_get("/v1/markets/timesales?symbol=%s&interval=1min"
                       "&start=%s&end=%s&session_filter=all"
                       % (symbol, start.isoformat(), end.isoformat()))
    except Exception as exc:  # noqa: BLE001 - no bars, no trend
        log("%s timesales failed (%s), no trend this poll" % (symbol, exc))
        return []
    rows = (data.get("series") or {}).get("data")
    if rows is None:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for row in rows:
        try:
            hhmm = row.get("time", "")[11:16]
            if "09:30" <= hhmm <= "16:00":
                out.append((row["time"][:10], hhmm, float(row["close"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def aggregate_closes(bars, timeframe_minutes):
    """Bucket 1-min closes into timeframe bars aligned to 09:30 ET;
    bucket close = last 1-min close in the bucket."""
    if timeframe_minutes <= 1:
        return [c for _, _, c in bars]
    out, cur_key = [], None
    for day, hhmm, close in bars:
        mins = int(hhmm[:2]) * 60 + int(hhmm[3:5]) - (9 * 60 + 30)
        key = (day, mins // timeframe_minutes)
        if key != cur_key:
            out.append(close)
            cur_key = key
        else:
            out[-1] = close
    return out


def ema(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    out = [sum(values[:period]) / period]
    for v in values[period:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def trend_from_closes(closes):
    """'bull'/'bear'/None from EMA 9/21 on the given closes."""
    if len(closes) < EMA_SLOW:
        return None
    fast, slow = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    if not fast or not slow or fast[-1] == slow[-1]:
        return None
    return "bull" if fast[-1] > slow[-1] else "bear"


class StockState:
    def __init__(self, cfg):
        self.cfg = cfg
        self.symbol = cfg["symbol"]
        self.position = None  # dict(side 'long'/'short', qty, entry)
        self.round_trips = 0
        self.day = None
        self.cooldown_until = None  # datetime; set on trend-flip exit


def place_market_order(account, symbol, side, quantity):
    """Market day equity order. Dry-run: log only, place nothing."""
    if not trading_enabled():
        log("DRY-RUN would place %s %d %s (market, tag %s)"
            % (side, quantity, symbol, ORDER_TAG))
        return {"dry_run": True}
    result = api_post_order(account, {
        "class": "equity", "symbol": symbol, "side": side,
        "quantity": quantity, "type": "market", "duration": "day",
        "tag": ORDER_TAG})
    log("placed %s %d %s -> %s" % (side, quantity, symbol, result))
    return result


def adopt_positions(account, states):
    """Adopt existing positions in configured symbols so exits apply
    after restart. Entry from cost basis per share."""
    by_symbol = {s.symbol: s for s in states}
    for p in get_positions(account):
        sym = str(p.get("symbol", "")).upper()
        if sym not in by_symbol:
            continue
        qty = float(p.get("quantity", 0))
        if qty == 0:
            continue
        entry = abs(float(p.get("cost_basis", 0))) / abs(qty)
        by_symbol[sym].position = {
            "side": "long" if qty > 0 else "short",
            "qty": int(abs(qty)), "entry": entry, "adopted": True}
        log("adopted %s %s %d @ %.4f (cost basis)"
            % (sym, by_symbol[sym].position["side"], abs(qty), entry))


def gain_per_share(position, price):
    if position["side"] == "long":
        return price - position["entry"]
    return position["entry"] - price


def poll_stock(account, state, now):
    """One poll for one stock. Returns heartbeat fragment."""
    cfg, sym = state.cfg, state.symbol
    if state.day != now.date():
        state.day, state.round_trips = now.date(), 0
        state.cooldown_until = None
    try:
        price = get_quote(sym)
    except Exception as exc:  # noqa: BLE001
        return "%s quote-fail" % sym
    trend = trend_from_closes(aggregate_closes(
        get_1min_closes(sym), cfg["timeframe_minutes"]))
    pos = state.position
    if pos:
        gain = gain_per_share(pos, price)
        flip = (pos["side"] == "long" and trend == "bear") or \
               (pos["side"] == "short" and trend == "bull")
        reason = None
        flipped = False
        if gain >= cfg["gain_to_exit"] - 1e-9:
            reason = "gain %.4f >= %.4f" % (gain, cfg["gain_to_exit"])
        elif STOP_PER_SHARE > 0 and gain <= -STOP_PER_SHARE:
            reason = "stop %.4f <= -%.4f" % (gain, STOP_PER_SHARE)
        elif flip:
            reason = "trend flip (%s vs %s)" % (trend, pos["side"])
            flipped = True
        elif now.time() >= HARD_EXIT:
            reason = "hard exit %s PT" % HARD_EXIT.strftime("%H:%M")
        if reason:
            side = "sell" if pos["side"] == "long" else "buy_to_cover"
            place_market_order(account, sym, side, pos["qty"])
            log("%s exit %s %d @ %.4f entry %.4f gain/share %.4f (%s)"
                % (sym, pos["side"], pos["qty"], price, pos["entry"], gain, reason))
            state.position = None
            state.round_trips += 1
            if flipped and FLIP_COOLDOWN_MINUTES > 0:
                state.cooldown_until = now + timedelta(
                    minutes=FLIP_COOLDOWN_MINUTES)
                log("%s flip cooldown until %s PT (%d min, no re-entry)"
                    % (sym, state.cooldown_until.strftime("%H:%M"),
                       FLIP_COOLDOWN_MINUTES))
            return "%s flat (exited, %d/%d)" % (sym, state.round_trips,
                                                MAX_ROUND_TRIPS_PER_DAY)
        return "%s %s %d @%.2f gain %.4f" % (sym, pos["side"], pos["qty"],
                                             price, gain)
    # Flat: maybe enter.
    if now.weekday() >= 5 or not (ENTRY_START <= now.time() <= ENTRY_END):
        return "%s flat (outside window)" % sym
    if state.round_trips >= MAX_ROUND_TRIPS_PER_DAY:
        return "%s flat (cap %d)" % (sym, MAX_ROUND_TRIPS_PER_DAY)
    if state.cooldown_until is not None and now < state.cooldown_until:
        return "%s flat (flip cooldown until %s)" % (
            sym, state.cooldown_until.strftime("%H:%M"))
    want = None
    if trend == "bull" and cfg["direction"] in ("long", "both"):
        want = "long"
    elif trend == "bear" and cfg["direction"] in ("short", "both"):
        want = "short"
    if not want:
        return "%s flat (%s)" % (sym, trend or "no-trend")
    side = "buy" if want == "long" else "sell_short"
    place_market_order(account, sym, side, cfg["quantity"])
    state.position = {"side": want, "qty": cfg["quantity"], "entry": price}
    log("%s entry %s %d @ %.4f trend %s tf %dmin gain-target %.4f"
        % (sym, want, cfg["quantity"], price, trend,
           cfg["timeframe_minutes"], cfg["gain_to_exit"]))
    return "%s %s %d @%.2f" % (sym, want, cfg["quantity"], price)


def main():
    if not API_KEY:
        log("TRADIER_API_KEY is not set, exiting")
        return 1
    states = [StockState(c) for c in parse_config()]
    account = resolve_account()
    log("account %s connected (PAPER host %s, trading %s, tag %s, "
        "cap %d/day/stock, stop %s, flip cooldown %s, stocks %s)"
        % (account, HOST, "ENABLED" if trading_enabled() else "dry-run",
           ORDER_TAG, MAX_ROUND_TRIPS_PER_DAY,
           ("%.4f/share" % STOP_PER_SHARE) if STOP_PER_SHARE > 0 else "off",
           ("%d min" % FLIP_COOLDOWN_MINUTES) if FLIP_COOLDOWN_MINUTES > 0 else "off",
           ",".join("%s:%d:%.2f:%s:%dm" % (s.symbol, s.cfg["quantity"],
                    s.cfg["gain_to_exit"], s.cfg["direction"],
                    s.cfg["timeframe_minutes"]) for s in states)))
    try:
        adopt_positions(account, states)
    except Exception as exc:  # noqa: BLE001 - start flat rather than die
        log("adoption failed (%s), starting flat" % exc)
    while True:
        now = datetime.now(TZ)
        try:
            frags = [poll_stock(account, s, now) for s in states]
            log("heartbeat: " + " | ".join(frags))
        except Exception as exc:  # noqa: BLE001 - keep polling
            log("poll failed (%s)" % exc)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
