#!/usr/bin/env python3
"""TD7352 live worker: SPX 0DTE trend vertical-spread trader on Schwab.

Schwab Trader API port of spx_trend_live_trader.py (Tradier live trend
worker), sized down per user instruction Dec 31, 2026: 1 contract per
entry, cap 1 completed round trip per day, no stretch order.

Rules (same as the Tradier live trend worker unless noted):
- SPX 0DTE vertical credit spreads; bullish -> bull put, bearish ->
  bear call. Trend = EMA 9/21 on BOTH 15m and 5m SPX bars agreeing.
- $5-wide, short leg ~0.5% OTM snapped to $5 strikes, walk toward the
  money up to 4 steps to reach $1.00 minimum credit (never ITM short),
  reject mid over $2.50, leg-collision shift up to 3 steps.
- Entry window 7:00 a.m.-12:00 p.m. PT weekdays, 1 contract, limit at
  mid floored at $1.00, nickel pricing. Working entry cancelled on
  trend flip, window end, or mid credit below $0.70.
- Exits: 50% take-profit DAY order placed on fill (day, not GTC:
  Tradier blocked GTC Dec 31; Schwab day TP is re-placed only while
  this process tracks the position), trend-flip close at mid, hard
  exit 12:55 p.m. PT. No stop-loss.
- NO ADOPTION: only manages positions this process opened. A restart
  orphans an open spread to its working TP only.
- DAILY CAP: 1 completed round trip/day (in-memory; restart resets).

Safety: live orders ONLY when ENABLE_TRADING=1, else dry-run logs.
Credentials from env only: SCHWAB_APP_KEY, SCHWAB_APP_SECRET,
SCHWAB_REFRESH_TOKEN. Schwab refresh tokens expire after 7 days; when
token refresh fails the worker logs the error and places nothing --
update SCHWAB_REFRESH_TOKEN in Railway and redeploy. The token
response may rotate the refresh token; the worker keeps the newest
one in memory but cannot persist it to Railway env.

Railway: service td7352-live-worker, Procfile entry
  td7352-live-worker: python td7352_live_trader.py
Env: SCHWAB_APP_KEY, SCHWAB_APP_SECRET, SCHWAB_REFRESH_TOKEN,
ENABLE_TRADING (0 dry-run first, then 1). Optional:
SCHWAB_ACCOUNT_LAST4 (default 7352), SCHWAB_ACCOUNT_HASH (skip lookup).
"""

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Los_Angeles")
BASE = "https://api.schwabapi.com"

APP_KEY = os.environ.get("SCHWAB_APP_KEY", "")
APP_SECRET = os.environ.get("SCHWAB_APP_SECRET", "")
REFRESH_TOKEN = os.environ.get("SCHWAB_REFRESH_TOKEN", "")
ACCOUNT_LAST4 = os.environ.get("SCHWAB_ACCOUNT_LAST4", "7352")
ACCOUNT_HASH = os.environ.get("SCHWAB_ACCOUNT_HASH", "")
ENABLE_TRADING = os.environ.get("ENABLE_TRADING", "0") == "1"

CONTRACTS = 1
MAX_ROUND_TRIPS_PER_DAY = 1
SPREAD_WIDTH = 5
OTM_PCT = 0.005
MIN_CREDIT = 1.00
MAX_CREDIT = 2.50
CANCEL_CREDIT = 0.70
MAX_CREDIT_STEPS = 4
MAX_SHIFT_STEPS = 3
EMA_FAST, EMA_SLOW = 9, 21
ENTRY_START, ENTRY_END, HARD_EXIT = dtime(7, 0), dtime(12, 0), dtime(12, 55)
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
SPX_SYMBOL = os.environ.get("SPX_SYMBOL", "$SPX.X")


def log(msg):
    print("[%s] %s" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), msg),
          flush=True)


# ---------------- Schwab API ----------------

class Schwab:
    def __init__(self):
        self.access_token = None
        self.token_expiry = 0
        self.refresh_token = REFRESH_TOKEN
        self.account_hash = ACCOUNT_HASH or None

    def _refresh(self):
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
        }).encode()
        req = urllib.request.Request(BASE + "/v1/oauth/token", data=body,
                                     method="POST")
        cred = base64.b64encode(
            ("%s:%s" % (APP_KEY, APP_SECRET)).encode()).decode()
        req.add_header("Authorization", "Basic " + cred)
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
        self.access_token = data["access_token"]
        self.token_expiry = time.time() + int(data.get("expires_in", 1800)) - 60
        if data.get("refresh_token"):
            self.refresh_token = data["refresh_token"]
        log("Schwab access token refreshed")

    def _token(self):
        if not self.access_token or time.time() >= self.token_expiry:
            self._refresh()
        return self.access_token

    def request(self, method, path, params=None, payload=None):
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token())
        req.add_header("Accept", "application/json")
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
                return resp.status, resp.headers, \
                    json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if e.code == 401:  # stale access token: refresh once, retry
                self.access_token = None
                return self.request(method, path, params, payload)
            raise RuntimeError("Schwab %s %s -> %s %s"
                               % (method, path, e.code, body[:300]))

    def resolve_account(self):
        if self.account_hash:
            return self.account_hash
        _, _, rows = self.request("GET", "/trader/v1/accounts/accountNumbers")
        for row in rows:
            if str(row.get("accountNumber", "")).endswith(ACCOUNT_LAST4):
                self.account_hash = row["hashValue"]
                log("Schwab account ****%s resolved" % ACCOUNT_LAST4)
                return self.account_hash
        raise RuntimeError("no Schwab account ending %s" % ACCOUNT_LAST4)

    def positions(self):
        _, _, data = self.request(
            "GET", "/trader/v1/accounts/%s" % self.resolve_account(),
            {"fields": "positions"})
        acct = data.get("securitiesAccount", data)
        return acct.get("positions", []) or []

    def working_orders(self):
        now = datetime.now(TZ)
        _, _, rows = self.request(
            "GET", "/trader/v1/accounts/%s/orders" % self.resolve_account(),
            {"fromEnteredTime": (now - timedelta(days=2)).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"),
             "toEnteredTime": (now + timedelta(days=1)).strftime(
                 "%Y-%m-%dT%H:%M:%S.000Z"),
             "status": "WORKING"})
        return rows if isinstance(rows, list) else []

    def order_status(self, order_id):
        _, _, data = self.request(
            "GET", "/trader/v1/accounts/%s/orders/%s"
            % (self.resolve_account(), order_id))
        return data

    def place_order(self, payload):
        status, headers, _ = self.request(
            "POST", "/trader/v1/accounts/%s/orders" % self.resolve_account(),
            payload=payload)
        loc = headers.get("Location", "")
        return loc.rstrip("/").split("/")[-1] if loc else None

    def cancel_order(self, order_id):
        try:
            self.request("DELETE", "/trader/v1/accounts/%s/orders/%s"
                         % (self.resolve_account(), order_id))
            return True
        except Exception as e:
            log("cancel %s failed: %s" % (order_id, e))
            return False

    def spx_price(self):
        _, _, data = self.request("GET", "/marketdata/v1/quotes",
                                  {"symbols": SPX_SYMBOL})
        q = data.get(SPX_SYMBOL, {})
        quote = q.get("quote", q)
        return float(quote.get("lastPrice") or quote.get("mark"))

    def bars(self, frequency):
        _, _, data = self.request("GET", "/marketdata/v1/pricehistory", {
            "symbol": SPX_SYMBOL, "periodType": "day", "period": 5,
            "frequencyType": "minute", "frequency": frequency,
            "needExtendedHoursData": "false"})
        return [float(c["close"]) for c in data.get("candles", [])]

    def chain(self, expiry_iso):
        _, _, data = self.request("GET", "/marketdata/v1/chains", {
            "symbol": SPX_SYMBOL, "contractType": "ALL",
            "fromDate": expiry_iso, "toDate": expiry_iso,
            "strikeCount": 60})
        return parse_chain(data, expiry_iso)


def parse_chain(data, expiry_iso):
    """Schwab chain -> {(kind, strike): {symbol,bid,ask,mid}} for expiry."""
    out = {}
    for kind, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for exp_key, strikes in (data.get(key) or {}).items():
            if not exp_key.startswith(expiry_iso):
                continue
            for strike_s, opts in strikes.items():
                if not opts:
                    continue
                o = opts[0]
                bid, ask = float(o.get("bid") or 0), float(o.get("ask") or 0)
                out[(kind, float(strike_s))] = {
                    "symbol": o["symbol"], "bid": bid, "ask": ask,
                    "mid": (bid + ask) / 2 if bid and ask else 0.0}
    return out


# ---------------- Pure rule helpers (mock-tested) ----------------

def round_nickel(price):
    return round(round(price * 20) / 20 + 1e-9, 2)


def ema(values, period):
    if not values:
        return None
    k = 2 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def trend_from_closes(closes):
    if len(closes) < EMA_SLOW:
        return None
    fast, slow = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    return "bull" if fast > slow else "bear" if fast < slow else None


def snap_strike(price):
    return round(price / 5) * 5


def spread_credit(chain, kind, short_strike):
    long_strike = short_strike - SPREAD_WIDTH if kind == "P" \
        else short_strike + SPREAD_WIDTH
    short = chain.get((kind, float(short_strike)))
    lng = chain.get((kind, float(long_strike)))
    if not short or not lng or not short["mid"] or not lng["mid"]:
        return None, None, None
    return short["mid"] - lng["mid"], short, lng


def select_spread(spx, direction, chain, held_strikes):
    """Return dict(kind, short, long, credit, limit, legs) or (None, reason)."""
    kind = "P" if direction == "bull" else "C"
    step = -5 if kind == "P" else 5  # further OTM
    short = snap_strike(spx * (1 - OTM_PCT)) if kind == "P" \
        else snap_strike(spx * (1 + OTM_PCT))
    for _ in range(MAX_SHIFT_STEPS + 1):
        long_strike = short - SPREAD_WIDTH if kind == "P" else short + SPREAD_WIDTH
        if short not in held_strikes and long_strike not in held_strikes:
            break
        short += step
    else:
        return None, "leg collision: nearby strikes held"
    credit, s_leg, l_leg = spread_credit(chain, kind, short)
    steps = 0
    while credit is not None and credit < MIN_CREDIT and steps < MAX_CREDIT_STEPS:
        nxt = short - step  # toward the money
        if (kind == "P" and nxt >= spx) or (kind == "C" and nxt <= spx):
            break
        c2, s2, l2 = spread_credit(chain, kind, nxt)
        if c2 is None:
            break
        short, credit, s_leg, l_leg = nxt, c2, s2, l2
        steps += 1
    if credit is None:
        return None, "no chain quotes for spread"
    if credit > MAX_CREDIT:
        return None, "mid credit $%.2f above $%.2f cap" % (credit, MAX_CREDIT)
    if credit < CANCEL_CREDIT:
        return None, "spread credit $%.2f below $%.2f floor" % (credit, CANCEL_CREDIT)
    long_strike = short - SPREAD_WIDTH if kind == "P" else short + SPREAD_WIDTH
    return {"kind": kind, "short_strike": short, "long_strike": long_strike,
            "credit": credit, "limit": round_nickel(max(credit, MIN_CREDIT)),
            "short_symbol": s_leg["symbol"], "long_symbol": l_leg["symbol"]}, None


def build_order_payload(short_symbol, long_symbol, price, opening=True):
    return {
        "orderType": "LIMIT", "session": "NORMAL",
        "price": "%.2f" % round_nickel(price), "duration": "DAY",
        "orderStrategyType": "SINGLE", "complexOrderStrategyType": "VERTICAL",
        "orderLegCollection": [
            {"instruction": "SELL_TO_OPEN" if opening else "BUY_TO_CLOSE",
             "quantity": CONTRACTS,
             "instrument": {"symbol": short_symbol, "assetType": "OPTION"}},
            {"instruction": "BUY_TO_OPEN" if opening else "SELL_TO_CLOSE",
             "quantity": CONTRACTS,
             "instrument": {"symbol": long_symbol, "assetType": "OPTION"}}]}


def held_spx_strikes(positions):
    held = set()
    for p in positions:
        inst = p.get("instrument", {})
        sym = inst.get("symbol", "")
        if inst.get("assetType") == "OPTION" and sym[:3] in ("SPX",):
            try:
                held.add(int(sym[-8:]) / 1000)
            except ValueError:
                pass
    return held


def order_filled(order):
    return (order.get("status") == "FILLED"
            or float(order.get("filledQuantity") or 0) >= CONTRACTS)


def fill_price(order, fallback):
    for act in order.get("orderActivityCollection", []) or []:
        for leg in act.get("executionLegs", []) or []:
            if leg.get("price"):
                return float(leg["price"])
    return fallback


# ---------------- Worker loop ----------------

class Worker:
    def __init__(self, client):
        self.c = client
        self.entry = None       # tracked spread dict or None
        self.round_trips = 0
        self.day = None

    def trend(self):
        t15 = trend_from_closes(self.c.bars(15))
        t5 = trend_from_closes(self.c.bars(5))
        return t15 if t15 and t15 == t5 else None

    def place(self, payload, label):
        if not ENABLE_TRADING:
            log("DRY-RUN would place %s: %s" % (label, json.dumps(payload)))
            return "dry-run"
        oid = self.c.place_order(payload)
        log("placed %s order %s" % (label, oid))
        return oid

    def close_entry(self, reason, debit):
        e = self.entry
        if e.get("tp_order_id") and e["tp_order_id"] != "dry-run":
            self.c.cancel_order(e["tp_order_id"])
        payload = build_order_payload(e["short_symbol"], e["long_symbol"],
                                      max(debit, 0.05), opening=False)
        self.place(payload, "close (%s)" % reason)
        log("closing %s %s/%s reason=%s debit~$%.2f credit $%.2f"
            % ("Bull Put" if e["kind"] == "P" else "Bear Call",
               e["short_strike"], e["long_strike"], reason, debit, e["credit"]))
        self.entry = None
        self.round_trips += 1

    def poll(self):
        now = datetime.now(TZ)
        if self.day != now.date():
            self.day, self.round_trips = now.date(), 0
        if now.weekday() >= 5:
            return
        spx = self.c.spx_price()
        trend = self.trend()
        log("heartbeat SPX %.2f trend=%s entry=%s round_trips=%d/%d %s"
            % (spx, trend, bool(self.entry), self.round_trips,
               MAX_ROUND_TRIPS_PER_DAY, "LIVE" if ENABLE_TRADING else "DRY-RUN"))
        expiry = now.date().isoformat()
        chain = self.c.chain(expiry)

        if self.entry and not self.entry.get("filled"):
            e = self.entry
            if ENABLE_TRADING:
                order = self.c.order_status(e["order_id"])
                if order_filled(order):
                    e["filled"] = True
                    e["credit"] = fill_price(order, e["limit"])
                    tp = round_nickel(e["credit"] * 0.5)
                    e["tp_order_id"] = self.place(build_order_payload(
                        e["short_symbol"], e["long_symbol"], tp,
                        opening=False), "50%% TP")
                    log("entry filled credit $%.2f, TP debit $%.2f"
                        % (e["credit"], tp))
                    return
                if order.get("status") in ("CANCELED", "REJECTED", "EXPIRED"):
                    log("entry order %s %s" % (e["order_id"], order.get("status")))
                    self.entry = None
                    return
            credit, _, _ = spread_credit(chain, e["kind"], e["short_strike"])
            want = "bull" if e["kind"] == "P" else "bear"
            if trend != want or now.time() >= ENTRY_END or \
                    (credit is not None and credit < CANCEL_CREDIT):
                if ENABLE_TRADING:
                    self.c.cancel_order(e["order_id"])
                log("cancelling working entry (trend=%s credit=%s)"
                    % (trend, credit))
                self.entry = None
            return

        if self.entry and self.entry.get("filled"):
            e = self.entry
            if ENABLE_TRADING and e.get("tp_order_id"):
                if order_filled(self.c.order_status(e["tp_order_id"])):
                    log("TP filled, round trip complete")
                    self.entry = None
                    self.round_trips += 1
                    return
            credit, _, _ = spread_credit(chain, e["kind"], e["short_strike"])
            debit = credit if credit is not None else e["credit"]
            want = "bull" if e["kind"] == "P" else "bear"
            if now.time() >= HARD_EXIT:
                self.close_entry("hard exit", debit)
            elif trend and trend != want:
                self.close_entry("trend flip", debit)
            return

        # Flat: maybe enter.
        if not (ENTRY_START <= now.time() < ENTRY_END):
            return
        if self.round_trips >= MAX_ROUND_TRIPS_PER_DAY:
            log("daily cap %d reached, no entry" % MAX_ROUND_TRIPS_PER_DAY)
            return
        if not trend:
            log("skipping entry: 15m/5m trend disagreement")
            return
        held = held_spx_strikes(self.c.positions())
        spread, reason = select_spread(spx, trend, chain, held)
        if not spread:
            log("skipping entry: %s" % reason)
            return
        own = {spread["short_symbol"], spread["long_symbol"]}
        for o in self.c.working_orders():
            syms = {l.get("instrument", {}).get("symbol")
                    for l in o.get("orderLegCollection", [])}
            if syms & own:
                log("skipping entry: colliding working order %s" % o.get("orderId"))
                return
        payload = build_order_payload(spread["short_symbol"],
                                      spread["long_symbol"], spread["limit"])
        oid = self.place(payload, "entry")
        self.entry = dict(spread, order_id=oid, filled=False, credit=spread["limit"])
        log("entry %s %s/%s x%d limit $%.2f mid $%.2f"
            % ("Bull Put" if spread["kind"] == "P" else "Bear Call",
               spread["short_strike"], spread["long_strike"], CONTRACTS,
               spread["limit"], spread["credit"]))


def main():
    log("TD7352 live worker starting: Schwab SPX 0DTE trend, %d contract, "
        "cap %d/day, trading %s, account ****%s"
        % (CONTRACTS, MAX_ROUND_TRIPS_PER_DAY,
           "ENABLED" if ENABLE_TRADING else "DRY-RUN", ACCOUNT_LAST4))
    if not (APP_KEY and APP_SECRET and REFRESH_TOKEN):
        log("ERROR: SCHWAB_APP_KEY/SCHWAB_APP_SECRET/SCHWAB_REFRESH_TOKEN "
            "not set; idling, placing nothing")
        while True:
            time.sleep(3600)
    worker = Worker(Schwab())
    while True:
        try:
            worker.poll()
        except Exception as e:
            log("ERROR poll: %s" % e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
