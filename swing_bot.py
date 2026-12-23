"""SBC Swing Bot – live IIFL market data; PAPER or LIVE limit orders.

    python swing_bot.py run          # the service loop (deploy/sbc-swing.service)
    python swing_bot.py status       # print mode / lots / P&L

Every second during market hours:
  1. Reads SBC's quote + top-5 order book from IIFL.
  2. Builds 1-minute candles from the quotes -> RSI14 (1m), "high volume".
  3. Signals (swing_rules.py):
     WALL     a bid level >= sw_wall_qty that stayed + traded -> 300/700/1500 (+1–1.5%)
     WALLHIT  a bid wall where >= wh_traded_qty shares actually EXECUTED at that
              level -> one buy of sc_qty x wh_mult (or wh_qty) at that price,
              ignoring RSI / VWAP / floor / day-fall / re-buy gap (only pause, buy
              time, capital, cash and the LIVE limits apply)
     SCALP    bid-heavy top-5 + RSI rising + above VWAP -> sc_qty, at most 1/sec
     Each lot sells at its own limit target; when RSI14 >= rsi_exit every lot in
     profit is sold at the best bid; a sell wall books half of the in-profit lots.
     The bot never sells a lot below its buy price and never closes lots at day end.

MODES
  PAPER  simulated, queue-aware fills – nothing is sent to IIFL.
  LIVE   real LIMIT orders (DELIVERY) through broker.place_order. LIVE needs ALL of:
         LIVE_TRADING=true and IIFL_TRADING_IP_AUTHORIZED=true in .env, and "Go LIVE"
         switched on in the page. LIVE limits: live_max_qty_per_order,
         live_max_capital, live_max_orders_per_min. Fills come from IIFL's order book;
         each lot's target rests at IIFL as a real sell limit (re-placed each morning,
         DAY orders expire). Every minute the bot compares IIFL's SBC quantity with its
         own LIVE lots and pauses new buys if IIFL shows fewer shares.
"""

import argparse
import hashlib
import json
import logging
import math
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import db
import swing_rules as sr
from lab_backtest import leg_charges

IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("iifl.swing_bot")
MODE = "PAPER"          # kept for older imports; the real value comes from current_mode()
ACTIVE = ("SENDING", "OPEN", "PARTIAL", "UNKNOWN", "CANCELLING")
KINDS = ("WALL", "WALLHIT", "SCALP")
RV_SELL, RV_COVER = "RVSELL", "RVCOVER"     # down-move trades: sell held shares, buy them back lower
RV_KINDS = (RV_SELL, RV_COVER)

BOT_DEFAULTS = {
    **sr.DEFAULTS,
    "instrument_id": "6792",
    "symbol": "SBC",
    "exchange": "NSEEQ",
    "capital": 2_000_000.0,
    "brokerage_per_order": 20.0,
    "count_charges": 0,            # 0 = profit shown without charges (user's choice, 2 Dec 2026)
    "tick": 0.01,
    "poll_sec": 1.0,
    "last_buy_time": "15:20",
    "max_quote_age_sec": 60,
    # ---- bid wall actually traded (7 Dec 2026)
    "wh_enabled": 1,
    "wh_traded_qty": 200_000,      # shares that must EXECUTE at the bid wall's price
    "wh_mult": 5,                  # buy sc_qty x this, once per wall
    "wh_qty": 0,                   # fixed qty instead of the multiplier (0 = use multiplier)
    # ---- LIVE limits (start small)
    "live_max_qty_per_order": 50,
    "live_max_capital": 50_000.0,
    "live_max_orders_per_min": 30,        # BUY orders per minute
    "live_max_sell_orders_per_min": 60,   # SELL orders (targets / exits) per minute – separate budget
    "live_max_orders_per_sec": 5,         # all LIVE orders, any side (well under SEBI's 10/sec)
    "live_sync_sec": 2.0,
    "live_recon_sec": 60,
    "market_protection_pct": 0.0,
    "resting_targets": 0,          # 0 = no pending target orders at IIFL: the bot sells at MARKET when
                                   #     the bid reaches a lot's target; 1 = target rests as a sell LIMIT  # sent as marketProtectionPercent on MARKET orders if > 0 (IIFL/SEBI)
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS swing_lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL, qty INTEGER NOT NULL, open_qty INTEGER NOT NULL,
    entry REAL NOT NULL, target REAL NOT NULL, rsi REAL, strength TEXT,
    opened_at TEXT NOT NULL, closed_at TEXT,
    sold_value REAL NOT NULL DEFAULT 0, charges REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS swing_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL, ts TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
    limit_px REAL NOT NULL, reason TEXT, status TEXT NOT NULL, lot_id INTEGER,
    done_at TEXT, fill_px REAL
);
CREATE TABLE IF NOT EXISTS swing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, kind TEXT NOT NULL, msg TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS swing_state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS swing_reverse (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL, qty INTEGER NOT NULL, open_qty INTEGER NOT NULL,
    sell_px REAL NOT NULL, target REAL NOT NULL, stop REAL NOT NULL,
    opened_at TEXT NOT NULL, closed_at TEXT, cover_value REAL NOT NULL DEFAULT 0,
    charges REAL NOT NULL DEFAULT 0, exit_reason TEXT, src TEXT NOT NULL DEFAULT 'BOOK'
);
"""


def ensure_schema():
    c = db.conn()
    c.executescript(SCHEMA)
    added = {
        "swing_lots": [("kind", "TEXT NOT NULL DEFAULT 'WALL'"), ("exit_reason", "TEXT"), ("exit_intent", "TEXT")],
        "swing_orders": [("kind", "TEXT NOT NULL DEFAULT 'WALL'"), ("broker_order_id", "TEXT"), ("tag", "TEXT"),
                         ("filled_qty", "INTEGER NOT NULL DEFAULT 0"), ("avg_px", "REAL"), ("message", "TEXT"),
                         ("rv_id", "INTEGER")],
        "swing_reverse": [("src", "TEXT NOT NULL DEFAULT 'BOOK'")],
    }
    for table, cols in added.items():
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, decl in cols:
            if name not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    c.commit()


# ------------------------------------------------------------------ settings / state
def get_state(key, default=None):
    r = db.row("SELECT value FROM swing_state WHERE key=?", (key,))
    if not r:
        return default
    try:
        return json.loads(r["value"])
    except (TypeError, ValueError):
        return default


def set_state(key, value):
    with db.tx() as c:
        c.execute("INSERT INTO swing_state(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value)))


def params():
    p = dict(BOT_DEFAULTS)
    p.update({k: v for k, v in (get_state("params") or {}).items() if k in BOT_DEFAULTS})
    return p


def validate_params(raw):
    """Only known keys, cast to the default's type, sane ranges."""
    out = {}
    for k, v in (raw or {}).items():
        if k not in BOT_DEFAULTS or v in (None, "") or k in ("instrument_id", "symbol", "exchange"):
            continue
        d = BOT_DEFAULTS[k]
        if isinstance(d, str):
            if len(str(v)) != 5 or str(v)[2] != ":":
                raise ValueError(f"{k}: use HH:MM")
            out[k] = str(v)
            continue
        val = int(float(v)) if isinstance(d, int) else float(v)
        if val < 0:
            raise ValueError(f"{k} cannot be negative")
        out[k] = val
    p = {**BOT_DEFAULTS, **out}
    if not 100 <= p["sw_qty_base"] <= p["sw_qty_mid"] <= p["sw_qty_strong"] <= 1500:
        raise ValueError("Order sizes must be 100 ≤ base ≤ mid ≤ strong ≤ 1500")
    if p["sw_underwater_cap"] > p["capital"]:
        raise ValueError("Underwater cap cannot be above capital")
    if p["poll_sec"] < 1:
        raise ValueError("Poll every 1 second or slower")
    if not 1 <= p["sc_qty"] <= 1500:
        raise ValueError("Scalp qty must be 1–1500")
    if p["sc_order_gap_sec"] < 1:
        raise ValueError("At most one scalp order per second")
    if p["wh_qty"] > 5000 or p["sc_qty"] * p["wh_mult"] > 5000:
        raise ValueError("Wall-traded buy must be 5,000 shares or less")
    if not 1 <= p["live_max_qty_per_order"] <= 5000:
        raise ValueError("Live max qty per order must be 1–5,000")
    if p["live_max_capital"] > p["capital"]:
        raise ValueError("Live capital cannot be above capital")
    if not 1 <= p["live_max_orders_per_min"] <= 120:
        raise ValueError("Live buy orders per minute must be 1–120")
    if not 1 <= p["live_max_sell_orders_per_min"] <= 240:
        raise ValueError("Live sell orders per minute must be 1–240")
    if not 1 <= p["qty_min"] <= p["qty_max"] <= 5000:
        raise ValueError("Quantities must be 1 ≤ min ≤ max ≤ 5,000")
    if p["max_qty_per_min"] < p["qty_min"]:
        raise ValueError("Max shares per minute must be at least the min quantity")
    if not 1 <= p["live_max_orders_per_sec"] <= 9:
        raise ValueError("Live orders per second must be 1–9 (SEBI's threshold is 10)")
    if not 1 <= p["rv_qty_min"] <= p["rv_qty_max"] <= 5000:
        raise ValueError("Down-move quantities must be 1 ≤ min ≤ max ≤ 5,000")
    if not 0 < p["rv_max_lent_pct"] <= 50:
        raise ValueError("Down-move: at most 50% of held shares may be sold first")
    if p["rv_target_pct"] <= 0 or not 0 < p["rv_stop_pct"] <= 5:
        raise ValueError("Down-move target must be > 0 and stop between 0 and 5%")
    if not 1 <= p["rv_max_open"] <= 50 or p["rv_imbalance_x"] < 1:
        raise ValueError("Down-move: 1–50 open trades, ask/bid ratio ≥ 1")
    if not 1 <= p["ch_qty"] <= 5000 or not 1 <= p["ch_max_levels"] <= 30 or not 0 < p["ch_max_float_pct"] <= 50:
        raise ValueError("Churn: 1–5,000 shares, 1–30 levels, at most 50% of held shares")
    if min(p["ch_bounce_pct"], p["ch_step_pct"], p["ch_target_pct"]) <= 0 or not 0 < p["ch_stop_pct"] <= 10:
        raise ValueError("Churn: bounce/step/target must be > 0 and stop 0–10%")
    if p["rv_cover_time"] < p["rv_last_sell_time"] or p["rv_cover_time"] > "15:25":
        raise ValueError("Down-move buy-back time must be after the last sell time and by 15:25")
    return out


def live_gate():
    """Reasons LIVE is not active (empty list = LIVE)."""
    import config
    why = []
    if not get_state("live_mode", False):
        why.append("Go LIVE is off on this page")
    if not config.LIVE_TRADING:
        why.append("LIVE_TRADING is false in .env")
    if not config.IIFL_TRADING_IP_AUTHORIZED:
        why.append("IIFL_TRADING_IP_AUTHORIZED is false in .env")
    return why


def current_mode():
    return "LIVE" if not live_gate() else "PAPER"


def event(kind, msg, ts=None):
    ts = ts or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with db.tx() as c:
        c.execute("INSERT INTO swing_events(ts, kind, msg) VALUES(?,?,?)", (ts, kind, msg))
    log.info("event=%s %s", kind, msg)


def open_lots(mode=None):
    mode = mode or current_mode()
    return db.rows("SELECT * FROM swing_lots WHERE open_qty > 0 AND mode=? ORDER BY id", (mode,))


def open_legs(mode=None):
    """Open down-move trades (shares sold first, not yet bought back)."""
    mode = mode or current_mode()
    return db.rows("SELECT * FROM swing_reverse WHERE open_qty > 0 AND mode=? ORDER BY id", (mode,))


def lent_qty(mode):
    """Held shares that are sold-first right now: open trades + unfilled sell-first orders."""
    legs = sum(l["open_qty"] for l in open_legs(mode))
    pending = sum(o["qty"] - (o["filled_qty"] or 0) for o in active_orders(mode, side="SELL", kind=RV_SELL))
    return legs + pending


def active_orders(mode, **where):
    sql = f"SELECT * FROM swing_orders WHERE mode=? AND status IN ({','.join('?' * len(ACTIVE))})"
    args = [mode, *ACTIVE]
    for k, v in where.items():
        sql += f" AND {k}=?"
        args.append(v)
    return db.rows(sql + " ORDER BY id", tuple(args))


def _meta(o):
    try:
        m = json.loads(o["reason"] or "{}")
        return m if isinstance(m, dict) else {}
    except (TypeError, ValueError):
        return {}


def _leg_stats(legs, price):
    done = [l for l in legs if l["open_qty"] == 0]
    gross = sum((l["qty"] - l["open_qty"]) * l["sell_px"] - l["cover_value"] for l in legs)
    charges = sum(l["charges"] for l in done)
    op = [l for l in legs if l["open_qty"] > 0]
    return {"closed": len(done), "open": len(op), "out_qty": sum(l["open_qty"] for l in op),
            "wins": sum(1 for l in done if l["qty"] * l["sell_px"] > l["cover_value"]),
            "gross": round(gross, 2), "net": round(gross - charges, 2),
            "unrealized": round(sum(l["open_qty"] * (l["sell_px"] - price) for l in op), 2) if price else None}


def summary(price=None, mode=None):
    p = params()
    mode = mode or current_mode()
    lots = open_lots(mode)
    every = db.rows("SELECT * FROM swing_lots WHERE mode=?", (mode,))
    closed = [l for l in every if l["open_qty"] == 0]
    realized = sum(l["sold_value"] - (l["qty"] - l["open_qty"]) * l["entry"] for l in every)
    est_charges = sum(l["charges"] for l in every)
    charges = est_charges if p.get("count_charges") else 0.0
    invested = sum(l["open_qty"] * l["entry"] for l in lots)
    mtm = sum(l["open_qty"] * (price - l["entry"]) for l in lots) if price else 0.0
    legs = db.rows("SELECT * FROM swing_reverse WHERE mode=?", (mode,))
    shadow = db.rows("SELECT * FROM swing_reverse WHERE mode='SHADOW'") if mode == "LIVE" else []
    rv_open = [l for l in legs if l["open_qty"] > 0]
    rv_real = sum((l["qty"] - l["open_qty"]) * l["sell_px"] - l["cover_value"] for l in legs)
    rv_charges = sum(l["charges"] for l in legs)
    realized += rv_real
    est_charges += rv_charges
    charges = est_charges if p.get("count_charges") else 0.0
    return {
        "mode": mode, "capital": p["capital"], "invested": round(invested, 2),
        "cash": round(p["capital"] - invested + realized - charges, 2),
        "realized_gross": round(realized, 2), "charges": round(charges, 2),
        "est_charges": round(est_charges, 2), "count_charges": bool(p.get("count_charges")),
        "realized_net": round(realized - charges, 2), "unrealized": round(mtm, 2),
        "underwater": round(sr.underwater_value([(l["open_qty"], l["entry"]) for l in lots], price or 0), 2) if price else None,
        "underwater_cap": p["sw_underwater_cap"], "open_lots": len(lots),
        "open_qty": sum(l["open_qty"] for l in lots), "closed_lots": len(closed),
        "live_cap": p["live_max_capital"] if mode == "LIVE" else None,
        "by_kind": {k: {"closed": sum(1 for l in closed if l["kind"] == k),
                        "gross": round(sum(l["sold_value"] - (l["qty"] - l["open_qty"]) * l["entry"]
                                           for l in every if l["kind"] == k), 2),
                        "open": sum(1 for l in lots if l["kind"] == k)} for k in KINDS},
        "sell_first": {src: _leg_stats([l for l in legs if (l["src"] or "BOOK") == src], price) for src in ("BOOK", "CHURN")},
        "shadow": {src: _leg_stats([l for l in shadow if (l["src"] or "BOOK") == src], price) for src in ("BOOK", "CHURN")},
        "churn": {"enabled": bool(p.get("ch_enabled")), "live": bool(p.get("ch_live"))},
        "reverse": {"enabled": bool(p.get("rv_enabled")), "live": bool(p.get("rv_live")),
                    "closed": sum(1 for l in legs if l["open_qty"] == 0), "open": len(rv_open),
                    "lent_qty": sum(l["open_qty"] for l in rv_open), "gross": round(rv_real, 2),
                    "unrealized": round(sum(l["open_qty"] * (l["sell_px"] - price) for l in rv_open), 2) if price else None,
                    "wins": sum(1 for l in legs if l["open_qty"] == 0 and l["qty"] * l["sell_px"] > l["cover_value"])},
    }


# ------------------------------------------------------------------ indicators from live quotes
def rsi_last(closes, period=14):
    if len(closes) <= period:
        return None
    from svie_backtest import rsi_series
    return rsi_series(closes[-(period * 10):], period)[-1]


class Minutes:
    """1-minute candles built from polled LTP + cumulative day volume."""

    def __init__(self):
        self.closes, self.vols = [], []
        self.cur, self.cur_open_vol = None, None
        self.last_cum = None

    def seed(self, candles):
        for k in candles[-400:]:
            self.closes.append(k["close"])
            self.vols.append(k["volume"])

    def update(self, now, ltp, cum_vol):
        m = now.strftime("%H:%M")
        if self.cur and m != self.cur["m"]:
            self.closes.append(self.cur["c"])
            self.vols.append(max(0, (self.last_cum or 0) - (self.cur_open_vol or 0)))
            self.closes, self.vols = self.closes[-600:], self.vols[-600:]
            self.cur = None
        if self.cur is None:
            self.cur = {"m": m, "c": ltp}
            self.cur_open_vol = cum_vol if cum_vol is not None else self.last_cum
        self.cur["c"] = ltp
        if cum_vol is not None:
            self.last_cum = cum_vol

    def rsi(self):
        return rsi_last(self.closes)

    def rsi_prev(self):
        return rsi_last(self.closes[:-1])

    def vol_ratio(self):
        if len(self.vols) < 21:
            return 0.0
        avg = sum(self.vols[-21:-1]) / 20
        return self.vols[-1] / avg if avg > 0 else 0.0

    def vol_high(self, x):
        if len(self.vols) < 21:
            return False
        avg = sum(self.vols[-21:-1]) / 20
        return avg > 0 and self.vols[-1] >= x * avg


def _tick_up(x, tick):
    return math.ceil(round(x / tick, 6)) * tick


def _tick_down(x, tick):
    return math.floor(round(x / tick, 6)) * tick


# ------------------------------------------------------------------ the bot
class SwingBot:
    def __init__(self, now_fn=None, broker_api=None):
        ensure_schema()
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        self._broker = broker_api
        self.minutes = Minutes()
        self.walls = {"BID": {}, "ASK": {}}
        self.prev_close = None
        self.day = None
        self.last_quote = None
        self.cum_vol = None
        self.last_block = None
        self.last_scalp = None
        self.scalp_note = None
        self._bids, self._asks = [], []
        self._ltp, self._vwap, self._ratio = None, None, 0.0
        self._scalp_orders = 0
        self.last_rv = None
        self.rv_note = None
        self.ch_low, self.ch_note = None, None
        self.mode = current_mode()
        self._last_sync = None
        self._last_recon = None
        self._seq = 0

    @property
    def broker(self):
        if self._broker is None:
            import broker
            self._broker = broker
        return self._broker

    # ---- daily warm-up: recent 1-minute candles for RSI / volume, yesterday's close
    def warmup(self, history_fn=None):
        import candles
        p = params()
        today = self.now_fn().date()
        fetch = history_fn or (lambda d0, d1: candles.iifl_fetch(p["instrument_id"], p["exchange"], d0, d1))
        rows = []
        try:
            # up to YESTERDAY: IIFL's toDate is exclusive and a future date returns nothing
            rows = fetch(today - timedelta(days=7), today - timedelta(days=1))
        except Exception as e:  # noqa: BLE001
            event("WARN", f"warm-up candles failed: {e} – RSI starts after 15 minutes")
        prior = [r for r in rows if r["ts"][:10] < today.isoformat()]
        self.minutes = Minutes()
        self.minutes.seed(rows)
        self.walls = {"BID": {}, "ASK": {}}          # nothing carries over from yesterday
        self.last_scalp, self.last_block, self._scalp_orders = None, None, 0
        self.last_rv, self.rv_note = None, None
        self.ch_low, self.ch_note = None, None
        self.prev_close = prior[-1]["close"] if prior else None
        self.day = today
        # IIFL DAY orders from earlier days no longer exist at the exchange
        with db.tx() as c:
            n = c.execute(f"UPDATE swing_orders SET status='EXPIRED', done_at=? WHERE mode='LIVE' AND "
                          f"status IN ({','.join('?' * len(ACTIVE))}) AND substr(ts,1,10) < ?",
                          (self.now_fn().strftime("%Y-%m-%d %H:%M:%S"), *ACTIVE, today.isoformat())).rowcount
        self.mode = current_mode()
        event("START", f"{self.mode} mode · warm-up {len(rows)} candles · yesterday close {self.prev_close}"
                       + (f" · {n} LIVE order(s) from earlier days marked expired – targets get re-placed" if n else ""))

    # ---- one quote
    def on_quote(self, body, depth_body=None):
        import svie_data
        p = params()
        now = self.now_fn()
        ts = now.strftime("%Y-%m-%d %H:%M:%S")
        mode = current_mode()
        if mode != self.mode:
            event("MODE", f"Mode changed {self.mode} → {mode}", ts)
            self.mode = mode
        q = svie_data.parse_quote(body)
        ltp = q["ltp"]
        if not ltp:
            return
        bids = json.loads(q["bids_json"])
        asks = json.loads(q["asks_json"])
        if depth_body is not None:
            db_, da_ = svie_data.find_depth(depth_body)
            if db_ or da_:
                bids, asks = db_, da_
        if not self.prev_close:                      # quote's "close" = yesterday's close
            item = (body.get("result") or [{}])[0] if isinstance(body.get("result"), list) else {}
            if item.get("close"):
                self.prev_close = float(item["close"])
        best_bid = (bids[0][0] if bids else None) or q["best_bid"]
        best_ask = (asks[0][0] if asks else None) or q["best_ask"]
        self._bids, self._asks = bids, asks
        self._ltp = ltp
        bq = sum(l[1] or 0 for l in bids[:5])
        aq = sum(l[1] or 0 for l in asks[:5])
        self._ratio = bq / aq if aq else 0.0
        stale = self._tick_age(body, now)
        if stale is not None and stale > p["max_quote_age_sec"]:
            set_state("heartbeat", {**(get_state("heartbeat") or {}), "ts": ts, "ltp": ltp, "mode": mode,
                                    "block": f"IIFL quote is {int(stale)}s old – not trading on it"})
            return
        prev_vol = self.cum_vol
        self.cum_vol = q["volume"]
        self.minutes.update(now, ltp, q["volume"])
        self.last_quote = now
        rsi, rsi_p = self.minutes.rsi(), self.minutes.rsi_prev()

        if mode == "LIVE":
            self._live_sync(now, ts, p)
            self._live_recon(now, ts, p)
        else:
            self._paper_fills(ts, ltp, best_bid, best_ask)
        self._expire_orders(now, ts)
        buy_wall, sell_wall, hits = self._track_walls(now, ts, bids, asks, ltp, p, prev_vol)

        vwap = None
        try:
            item = (body.get("result") or [{}])[0]
            vwap = float(item.get("averageTradedPrice") or 0) or None
        except (AttributeError, TypeError, ValueError, IndexError):
            pass
        self._vwap = vwap
        info = {"ts": ts, "ltp": ltp, "bid": best_bid, "ask": best_ask, "rsi": rsi, "volume": q["volume"],
                "bids": bids[:5], "asks": asks[:5], "prev_close": self.prev_close, "vwap": vwap, "mode": mode,
                "walls": {s: [{"price": k, "qty": v["qty"], "age": int((now - v["first"]).total_seconds()),
                               "traded": self._traded_since(v["vol0"]), "executed": int(v.get("exec", 0))}
                              for k, v in self.walls[s].items()] for s in self.walls},
                "depth_levels": len(bids) + len(asks), "block": None,
                "total_bid_qty": q["total_buy_qty"], "total_ask_qty": q["total_sell_qty"],
                "market": "open", "session_expired": False}

        if sell_wall:
            self._book_on_sell_wall(ts, best_ask or ltp, p)
        if p.get("rsi_exit") and rsi is not None and rsi >= p["rsi_exit"] and best_bid:
            self._rsi_exit(ts, best_bid, rsi, p)
        for price, executed in hits:
            why = self._try_wallhit(now, ts, price, executed, p)
            if why:
                self.last_block = f"wall-traded buy: {why} ({now:%H:%M:%S})"
        if buy_wall and best_bid:
            why = self._try_buy(now, ts, best_bid, rsi, rsi_p, p)
            self.last_block = f"{why} ({now:%H:%M:%S})" if why else None
        elif best_bid:
            ok, detail = sr.scalp_signal(p, bids, asks, ltp, vwap, rsi, rsi_p)
            self.scalp_note = detail
            if ok:
                why = self._try_scalp(now, ts, best_bid, rsi, p, detail)
                if why:
                    self.last_block = f"scalp: {why} ({now:%H:%M:%S})"
        if best_bid:
            self._rv_manage(now, ts, p)
            self._rv_try_sell(now, ts, p, bids, asks, ltp, vwap, rsi, rsi_p, best_bid, best_ask)
            self._churn_try_sell(now, ts, p, ltp, best_bid, best_ask)
        if mode == "LIVE":
            self._live_exits(ts, p)
        info["block"] = self.last_block
        info["reverse"] = self.rv_note
        info["churn"] = self.ch_note
        info["scalp"] = self.scalp_note
        info["sells"] = getattr(self, "sell_note", None)
        set_state("heartbeat", info)

    @staticmethod
    def _tick_age(body, now):
        """Seconds since IIFL's tickTimestamp ('30-Nov-2026 10:15:24'), None if absent."""
        try:
            item = (body.get("result") or [{}])[0]
            t = datetime.strptime(item["tickTimestamp"], "%d-%b-%Y %H:%M:%S").replace(tzinfo=IST)
            return (now - t).total_seconds()
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return None

    def _traded_since(self, vol0):
        """Shares traded since a wall appeared. Unknown volume -> 0 (cannot confirm)."""
        if self.cum_vol is None or vol0 is None:
            return 0
        return max(0, self.cum_vol - vol0)

    # ---- walls
    def _track_walls(self, now, ts, bids, asks, ltp, p, prev_vol):
        """Returns (buy_wall_fired, sell_wall_fired, wall_hits).
        A tracked wall keeps being followed after its size drops below sw_wall_qty, so we can
        measure how much of a BID wall really EXECUTED: each time its quantity falls while day
        volume rises, min(drop, volume rise) counts as executed; if the level vanishes with the
        price at or below it, its last quantity (capped by the volume rise) counts too."""
        fired = {"BID": False, "ASK": False}
        hits = []
        dv = max(0, self.cum_vol - prev_vol) if (prev_vol is not None and self.cum_vol is not None) else 0
        for side, levels in (("BID", bids), ("ASK", asks)):
            at = {lv[0]: lv[1] for lv in levels or [] if lv and lv[0]}
            book = self.walls[side]
            for price in list(book):
                w = book[price]
                qty_now = at.get(price)
                if qty_now is None:
                    if side == "BID" and ltp <= price + 1e-6:
                        w["exec"] += min(w["qty"], dv)
                        self._maybe_hit(w, price, p, hits)
                    book.pop(price)
                    self._log_pulled(w, side, price, p, ts)
                    continue
                if side == "BID" and qty_now < w["qty"] and dv > 0:
                    w["exec"] += min(w["qty"] - qty_now, dv)
                w["qty"] = qty_now
                if qty_now < p["sw_wall_qty"]:
                    self._log_pulled(w, side, price, p, ts)
                if side == "BID":
                    self._maybe_hit(w, price, p, hits)
            for price, qty in sr.find_walls(levels, p["sw_wall_qty"]):
                w = book.setdefault(price, {"first": now, "qty": qty, "peak": qty, "vol0": self.cum_vol,
                                            "confirmed": False, "last_fire": None, "exec": 0, "hit": False})
                w["peak"] = max(w["peak"], qty)
                age = (now - w["first"]).total_seconds()
                traded = self._traded_since(w["vol0"])
                holds = ltp >= price if side == "BID" else ltp <= price
                if age >= p["sw_wall_hold_sec"] and traded >= p["sw_wall_confirm_qty"] and holds:
                    if not w["confirmed"]:
                        w["confirmed"] = True
                        event("WALL", f"{side} wall {qty:,} @ {price} confirmed ({int(age)}s, {traded:,} traded)", ts)
                    gap = 60.0 / max(1, p["sw_orders_per_min"])
                    if w["last_fire"] is None or (now - w["last_fire"]).total_seconds() >= gap:
                        w["last_fire"] = now
                        fired[side] = True
        return fired["BID"], fired["ASK"], hits

    def _log_pulled(self, w, side, price, p, ts):
        """A wall that shrank / vanished without real trading = pulled (logged once)."""
        if w.get("pulled") or w["confirmed"]:
            return
        traded = self._traded_since(w["vol0"])
        if traded < p["sw_wall_confirm_qty"] and w["exec"] < p["sw_wall_confirm_qty"]:
            w["pulled"] = True
            event("WALL_PULLED", f"{side} wall {w['peak']:,} @ {price} shrank/vanished with only {traded:,} "
                                 f"traded – ignored", ts)

    @staticmethod
    def _maybe_hit(w, price, p, hits):
        if p.get("wh_enabled") and not w["hit"] and w["exec"] >= p["wh_traded_qty"]:
            w["hit"] = True
            hits.append((price, int(w["exec"])))

    # ---- order placement (PAPER or LIVE)
    def _tag(self, ts, side, kind):
        self._seq += 1
        return "SBC" + hashlib.sha1(f"{ts}|{side}|{kind}|{self._seq}|{time.time_ns()}".encode()).hexdigest()[:12].upper()

    def _walk(self, levels, qty):
        """Average price for `qty` taken from the book (best first); None if the book is empty."""
        left, cost = qty, 0.0
        for lv in levels or []:
            if not lv or not lv[0]:
                continue
            take = min(left, int(lv[1] or 0))
            cost += take * lv[0]
            left -= take
            if left <= 0:
                break
        if left > 0:
            last = next((lv[0] for lv in reversed(levels or []) if lv and lv[0]), None)
            if last is None:
                return None
            cost += left * last
        return round(cost / qty, 4)

    def _place(self, ts, side, qty, limit, kind, meta, lot_id=None, p=None, market=False):
        """Create one order: a LIMIT at `limit`, or a MARKET order (`limit` = reference price).
        Returns (order_id, None) or (None, reason)."""
        p = p or params()
        mode = self.mode
        qty = int(qty)
        rv = kind in RV_KINDS              # buy-backs restore held shares: no new-buy limits apply
        if side == "BUY" and not rv:
            since = (self.now_fn() - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
            bought = db.scalar("SELECT COALESCE(SUM(qty),0) FROM swing_orders WHERE mode=? AND side='BUY' "
                               "AND kind != 'RVCOVER' AND ts >= ? AND status NOT IN ('REJECTED')", (mode, since)) or 0
            qty = min(qty, int(p["max_qty_per_min"]) - int(bought))
            if qty < 1:
                return None, f"max {int(p['max_qty_per_min']):,} shares/min reached"
        meta = {**meta, "market": bool(market)}
        if mode == "LIVE":
            if get_state("halted", False):
                return None, "LIVE orders halted (Cancel all) – press Resume"
            if side == "BUY" and not rv:
                qty = min(qty, int(p["live_max_qty_per_order"]))
                used = sum(l["open_qty"] * l["entry"] for l in open_lots("LIVE")) + \
                    sum((o["qty"] - (o["filled_qty"] or 0)) * o["limit_px"] for o in active_orders("LIVE", side="BUY")
                        if o["kind"] != RV_COVER)
                qty = min(qty, int((p["live_max_capital"] - used) // max(limit, 0.01)))
                if qty < 1:
                    return None, f"live capital limit ₹{p['live_max_capital']:,.0f} reached"
            now = self.now_fn()
            sec = now.strftime("%Y-%m-%d %H:%M:%S")
            if db.scalar("SELECT COUNT(*) FROM swing_orders WHERE mode='LIVE' AND ts >= ?", (sec,)) \
                    >= p["live_max_orders_per_sec"]:
                return None, f"live limit {p['live_max_orders_per_sec']} orders/sec"
            since = (now - timedelta(seconds=60)).strftime("%Y-%m-%d %H:%M:%S")
            cap = p["live_max_orders_per_min"] if side == "BUY" else p["live_max_sell_orders_per_min"]
            if not rv and db.scalar("SELECT COUNT(*) FROM swing_orders WHERE mode='LIVE' AND side=? AND ts >= ?",
                                    (side, since)) >= cap:
                return None, f"live {side.lower()} limit {cap}/min"
        tag = self._tag(ts, side, kind) if mode == "LIVE" else None
        with db.tx() as c:
            c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, lot_id, kind, tag, rv_id) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (mode, ts, side, qty, round(limit, 2), json.dumps(meta), "SENDING" if mode == "LIVE" else "OPEN",
                       lot_id, kind, tag, meta.get("rv_id")))
            oid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        if mode != "LIVE":
            if market:                                   # paper market order: fills now, walking the book
                o = db.row("SELECT * FROM swing_orders WHERE id=?", (oid,))
                px = self._walk(self._asks if side == "BUY" else self._bids, qty) or limit
                if rv:
                    self._rv_fill(o, qty, px, ts, p)
                    with db.tx() as c:
                        c.execute("UPDATE swing_orders SET status='FILLED', done_at=?, fill_px=?, filled_qty=? "
                                  "WHERE id=?", (ts, px, qty, oid))
                elif side == "BUY":
                    self._fill_buy(o, ts, p, px=px)
                else:
                    self._fill_sell(o, px, ts, p)
            return oid, None
        payload = self.broker.build_order(instrument_id=p["instrument_id"], exchange=p["exchange"], side=side,
                                          quantity=qty, product="DELIVERY", tag=tag)
        if market:
            if p.get("market_protection_pct"):
                payload[0]["marketProtectionPercent"] = float(p["market_protection_pct"])
        else:
            payload[0]["orderType"] = "LIMIT"
            payload[0]["price"] = f"{limit:.2f}"
        res = self.broker.place_order(payload)
        out = res.get("outcome")
        msg = (res.get("message") or "")[:300]
        with db.tx() as c:
            if out == "ACCEPTED":
                c.execute("UPDATE swing_orders SET status='OPEN', broker_order_id=?, message=? WHERE id=?",
                          (res.get("broker_order_id"), msg, oid))
            elif out == "UNKNOWN":
                c.execute("UPDATE swing_orders SET status='UNKNOWN', message=? WHERE id=?", (msg, oid))
            else:
                c.execute("UPDATE swing_orders SET status='REJECTED', done_at=?, message=? WHERE id=?", (ts, msg, oid))
        if out not in ("ACCEPTED", "UNKNOWN"):
            event("REJECT", f"LIVE {kind} {side} {qty} {'MARKET' if market else '@ %.2f' % limit} not placed: "
                            f"{msg or out}", ts)
            return None, f"IIFL {str(out).lower()}: {msg[:80]}"
        event("ORDER", f"LIVE {kind} {side} {qty} " + (f"MARKET (≈₹{limit:.2f})" if market else f"@ {limit:.2f}")
                       + " sent to IIFL"
                       + (" (no reply – checking order book)" if out == "UNKNOWN" else ""), ts)
        return oid, None

    # ---- buy signals
    def _common_block(self, now, best_bid, rsi, qty, p, gap_pct=None):
        if now.strftime("%H:%M") > p["last_buy_time"]:
            return "after last buy time"
        lots = open_lots(self.mode)
        last = db.row("SELECT entry FROM swing_lots WHERE mode=? ORDER BY id DESC LIMIT 1", (self.mode,))
        s = summary(best_bid, self.mode)
        pp = p if gap_pct is None else {**p, "sw_rebuy_gap_pct": gap_pct}
        return sr.buy_block_reason(pp, price=best_bid, rsi=rsi, prev_close=self.prev_close,
                                   lots=[(l["open_qty"], l["entry"]) for l in lots],
                                   last_buy=last["entry"] if last and lots else None,
                                   cash=s["cash"], capital=p["capital"], qty=qty,
                                   killed=bool(get_state("paused", False)))

    def _buy(self, now, ts, kind, best_bid, rsi, rsi_p, p, meta, fixed_qty, gap_pct=None, wall_price=None):
        """One buy for any signal. Instant (MARKET) or limit at the bid; size picked by
        signal strength (smart qty) or fixed. Returns None or the reason it was skipped."""
        best_ask = self._asks[0][0] if self._asks else None
        instant = bool(p.get("instant_orders")) and best_ask is not None
        if instant and best_bid and (best_ask - best_bid) / best_bid * 100 > p["max_spread_pct"]:
            return f"spread {best_bid}/{best_ask} wider than {p['max_spread_pct']}%"
        ref = best_ask if instant else (wall_price or best_bid)
        strength = None
        if p.get("smart_qty"):
            strength = sr.signal_strength(p, ratio=self._ratio, rsi=rsi, rsi_prev=rsi_p,
                                          vol_x=self.minutes.vol_ratio(), ltp=self._ltp, vwap=self._vwap, kind=kind)
            qty, note = sr.smart_qty(p, strength, self._asks if instant else None, ref)
            if qty < 1:
                return note
        else:
            qty, note = int(fixed_qty), "fixed qty"
        if kind == "WALLHIT":       # ignores RSI / VWAP / floor / day-fall / gap
            if get_state("paused", False):
                return "paused"
            if now.strftime("%H:%M") > p["last_buy_time"]:
                return "after last buy time"
            s = summary(ref, self.mode)
            if s["invested"] + qty * ref > p["capital"]:
                return "capital fully used"
            if qty * ref * 1.003 > s["cash"]:
                return "not enough cash"
        else:
            why = self._common_block(now, best_bid, rsi, qty, p, gap_pct=gap_pct)
            if why:
                return why
        oid, why = self._place(ts, "BUY", qty, ref, kind,
                               {**meta, "rsi": rsi, "strength": strength, **self._queue(ref, "ASK" if instant else "BID")},
                               p=p, market=instant)
        if oid and self.mode != "LIVE" and (kind != "SCALP" or self._scalp_orders < 3 or self._scalp_orders % 50 == 0):
            event("ORDER", f"PAPER {kind} BUY {qty} {'MARKET ≈' if instant else '@ '}{ref} ({note})", ts)
        return why

    def _try_buy(self, now, ts, best_bid, rsi, rsi_p, p):
        if active_orders(self.mode, side="BUY", kind="WALL"):
            return "a wall buy order is already open"
        fixed = sr.order_qty(p, rsi is not None and rsi_p is not None and rsi > rsi_p,
                             self.minutes.vol_high(p["sw_vol_high_x"]))
        return self._buy(now, ts, "WALL", best_bid, rsi, rsi_p, p, {}, fixed)

    def _try_wallhit(self, now, ts, price, executed, p):
        """A bid wall really traded: one buy, ignoring RSI / VWAP / floor / day-fall / re-buy
        gap. Only pause, buy time, capital, cash, per-minute and LIVE limits apply."""
        fixed = int(p["wh_qty"]) if p.get("wh_qty") else int(p["sc_qty"] * p["wh_mult"])
        best_bid = self._bids[0][0] if self._bids else price
        why = self._buy(now, ts, "WALLHIT", best_bid, self.minutes.rsi(), self.minutes.rsi_prev(), p,
                        {"executed": executed}, fixed, wall_price=price)
        event("WALL_TRADED", f"Bid wall @ {price}: {executed:,} shares executed → {self.mode} buy"
                             + (f" – not placed: {why}" if why else ""), ts)
        return why

    def _try_scalp(self, now, ts, best_bid, rsi, p, detail):
        if self.last_scalp and (now - self.last_scalp).total_seconds() < p["sc_order_gap_sec"]:
            return None                                    # pacing, not a block
        if len(active_orders(self.mode, side="BUY", kind="SCALP")) >= p["sc_max_open_orders"]:
            return None
        why = self._buy(now, ts, "SCALP", best_bid, rsi, self.minutes.rsi_prev(), p, {"kind": "SCALP"},
                        int(p["sc_qty"]), gap_pct=p["sc_rebuy_gap_pct"])
        if why is None:
            self.last_scalp = now
            self._scalp_orders += 1
        return why

    # ---- exits
    def _exiting_live(self):
        """LIVE lots already being sold by an RSI / sell-wall order (or about to be)."""
        busy = {o["lot_id"] for o in active_orders("LIVE", side="SELL") if _meta(o).get("why") in ("RSI_EXIT", "SELL_WALL")}
        return busy | {l["id"] for l in open_lots("LIVE") if l["exit_intent"]}

    def _book_on_sell_wall(self, ts, best_ask, p):
        if self.mode == "LIVE":
            busy = self._exiting_live()
            lots = [(l["id"], l["open_qty"], l["entry"]) for l in open_lots("LIVE") if l["id"] not in busy]
        else:
            pending = {o["lot_id"] for o in active_orders("PAPER", side="SELL")}
            lots = [(l["id"], l["open_qty"], l["entry"]) for l in open_lots("PAPER") if l["id"] not in pending]
        for lot_id, qty in sr.lots_to_book_on_sell_wall(p, lots, best_ask):
            self._exit(ts, lot_id, qty, best_ask, "SELL_WALL", "ASK", p)

    def _rsi_exit(self, ts, best_bid, rsi, p):
        """RSI14 >= rsi_exit: sell every lot that is in profit at the best bid. Lots below
        cost are never sold."""
        pending = {o["lot_id"] for o in active_orders(self.mode, side="SELL")} if self.mode != "LIVE" \
            else self._exiting_live()
        n = 0
        for l in open_lots(self.mode):
            if l["id"] in pending or best_bid < l["entry"] * (1 + p["sw_min_profit_pct"] / 100):
                continue
            self._exit(ts, l["id"], l["open_qty"], best_bid, "RSI_EXIT", "BID", p)
            n += 1
        if n:
            event("ORDER", f"{self.mode} RSI {rsi:.0f} ≥ {p['rsi_exit']:.0f}: selling {n} in-profit lot(s) @ {best_bid}", ts)

    def _exit(self, ts, lot_id, qty, price, why, side_book, p):
        if self.mode == "LIVE":
            # cancel the resting target first; _live_exits places this sell once it is gone
            with db.tx() as c:
                c.execute("UPDATE swing_lots SET exit_intent=? WHERE id=?",
                          (json.dumps({"why": why, "price": price, "qty": int(qty), "ts": ts}), lot_id))
            for o in active_orders("LIVE", side="SELL", lot_id=lot_id):
                self._cancel_live(o, ts)
            return
        lot = db.row("SELECT * FROM swing_lots WHERE id=?", (lot_id,)) or {}
        instant = bool(p.get("instant_orders")) and bool(self._bids)
        if instant:
            got = self._walk(self._bids, qty)
            if got is None or got < lot.get("entry", 0):
                return                                    # would sell below cost: keep the lot
            price = self._bids[0][0]
        self._place(ts, "SELL", qty, price, lot.get("kind", "WALL"), {"why": why, **self._queue(price, side_book)},
                    lot_id=lot_id, p=p, market=instant)
        if why == "SELL_WALL":
            event("ORDER", f"PAPER SELL {qty} of lot #{lot_id} @ {price} (sell wall)", ts)

    # ---- PAPER fills
    def _queue(self, price, side):
        """Shares already waiting at our price when we join (we are behind them)
        and the day volume at that moment – used to decide paper fills honestly."""
        levels = self._bids if side == "BID" else self._asks
        ahead = next((l[1] for l in levels if l and abs(l[0] - price) < 1e-6), 0) or 0
        return {"queue": int(ahead), "vol0": self.cum_vol}

    def _limit_filled(self, o, ltp, best_bid, best_ask):
        """A paper limit order fills only when it really would have:
          BUY : price traded BELOW the limit, the ask came down to it, or – trading
                exactly at the limit – enough volume printed to clear the queue ahead.
          SELL: mirror image."""
        lim, eps = o["limit_px"], 1e-6
        meta = _meta(o)
        cleared = self._traded_since(meta.get("vol0")) >= (meta.get("queue") or 0) + o["qty"]
        if o["side"] == "BUY":
            return ltp < lim - eps or (best_ask is not None and best_ask <= lim + eps) or \
                (abs(ltp - lim) < eps and cleared)
        return ltp > lim + eps or (best_bid is not None and best_bid >= lim - eps) or \
            (abs(ltp - lim) < eps and cleared)

    def _paper_fills(self, ts, ltp, best_bid, best_ask):
        p = params()
        for o in active_orders("PAPER"):
            if o["kind"] in RV_KINDS or not self._limit_filled(o, ltp, best_bid, best_ask):
                continue
            if o["side"] == "BUY":
                self._fill_buy(o, ts, p)
            else:
                self._fill_sell(o, o["limit_px"], ts, p)
        # standing targets. Queue at the target is unknown, so only a trade ABOVE it or a
        # bid AT it counts as a fill.
        for l in open_lots("PAPER"):
            if ltp > l["target"] + 1e-6 or (best_bid and best_bid >= l["target"] - 1e-6):
                if not active_orders("PAPER", lot_id=l["id"]):
                    self._sell_lot(l, l["open_qty"], l["target"], ts, p, "TARGET")

    def _target_for(self, kind, px, rsi, p):
        if kind in ("SCALP", "WALLHIT"):
            return _tick_up(px * (1 + p["sc_target_pct"] / 100), p["tick"])
        return sr.target_price(p, px, rsi, p["tick"])

    def _fill_buy(self, o, ts, p, qty=None, px=None):
        """Book `qty` shares of buy order `o` at `px` (default: whole order at its limit).
        The first fill opens a lot; later partial fills of the same order add to it."""
        qty = int(qty if qty is not None else o["qty"])
        px = px if px is not None else o["limit_px"]
        rsi = _meta(o).get("rsi")
        kind = o.get("kind") or "WALL"
        ch = leg_charges(qty * px, "BUY", "DELIVERY", p["brokerage_per_order"])
        lot = db.row("SELECT * FROM swing_lots WHERE id=?", (o["lot_id"],)) if o.get("lot_id") else None
        with db.tx() as c:
            if lot:
                new_qty = lot["qty"] + qty
                entry = (lot["entry"] * lot["qty"] + px * qty) / new_qty
                tgt = self._target_for(kind, entry, rsi, p)
                c.execute("UPDATE swing_lots SET qty=?, open_qty=open_qty+?, entry=?, target=?, charges=charges+? "
                          "WHERE id=?", (new_qty, qty, entry, tgt, ch, lot["id"]))
                lot_id = lot["id"]
            else:
                tgt = self._target_for(kind, px, rsi, p)
                c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, rsi, opened_at, charges, kind) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (o["mode"], qty, qty, px, tgt, rsi, ts, ch, kind))
                lot_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            if o["mode"] == "PAPER":
                c.execute("UPDATE swing_orders SET status='FILLED', done_at=?, fill_px=?, lot_id=?, filled_qty=? "
                          "WHERE id=?", (ts, px, lot_id, qty, o["id"]))
            else:
                c.execute("UPDATE swing_orders SET lot_id=? WHERE id=?", (lot_id, o["id"]))
        event("FILL", f"{o['mode']} {kind} BOUGHT {qty} @ {px:.2f} → lot #{lot_id}, target {tgt:.2f}", ts)
        return lot_id

    def _fill_sell(self, o, px, ts, p):
        lot = db.row("SELECT * FROM swing_lots WHERE id=?", (o["lot_id"],))
        if lot and lot["open_qty"] > 0 and px >= lot["entry"]:
            self._sell_lot(lot, min(o["qty"], lot["open_qty"]), px, ts, p, _meta(o).get("why") or "SELL_WALL")
        with db.tx() as c:
            c.execute("UPDATE swing_orders SET status='FILLED', done_at=?, fill_px=?, filled_qty=? WHERE id=?",
                      (ts, px, o["qty"], o["id"]))

    def _sell_lot(self, lot, qty, px, ts, p, reason, force=False):
        if px < lot["entry"] and not force:   # rule: never book a loss (a LIVE fill is a fact: force)
            return
        qty = min(int(qty), lot["open_qty"])
        if qty <= 0:
            return
        ch = leg_charges(qty * px, "SELL", "DELIVERY", p["brokerage_per_order"])
        left = lot["open_qty"] - qty
        with db.tx() as c:
            c.execute("UPDATE swing_lots SET open_qty=?, sold_value=sold_value+?, charges=charges+?, closed_at=?, "
                      "exit_reason=? WHERE id=?", (left, qty * px, ch, ts if left == 0 else None, reason, lot["id"]))
        event("FILL", f"{lot['mode']} {lot['kind']} SOLD {qty} of lot #{lot['id']} @ {px:.2f} ({reason}) "
                      f"profit ₹{qty * (px - lot['entry']):,.0f}", ts)

    # ---- sell-first trades (down-move + churn): sell held shares, buy them back lower.
    #      In LIVE with the real-orders switch off, the same trades run as SHADOW legs:
    #      opened and closed at real bid/ask prices, never sent, scored on the dashboard.
    def _leg_mode(self, src, p):
        if self.mode == "LIVE" and not p.get("ch_live" if src == "CHURN" else "rv_live"):
            return "SHADOW"
        return self.mode

    def _levels(self, src, px, p):
        t, s = (p["ch_target_pct"], p["ch_stop_pct"]) if src == "CHURN" else (p["rv_target_pct"], p["rv_stop_pct"])
        return _tick_down(px * (1 - t / 100), p["tick"]), _tick_up(px * (1 + s / 100), p["tick"])

    def _sell_room(self, now, p, best_bid, best_ask, lm):
        """Common checks for any new sell-first. Returns a block reason or None."""
        hhmm = now.strftime("%H:%M")
        if hhmm < "09:20" or hhmm > p["rv_last_sell_time"]:
            return "outside sell-first hours"
        if get_state("paused", False):
            return "paused"
        if lm != "SHADOW" and get_state("halted", False):
            return "halted"
        if best_ask and (best_ask - best_bid) / best_bid * 100 > p["max_spread_pct"]:
            return f"spread {best_bid}/{best_ask} wider than {p['max_spread_pct']}%"
        return None

    def _free_held(self, lm):
        """Held shares not already out (lent) or being sold for a lot target."""
        held = sum(l["open_qty"] for l in open_lots(self.mode))
        busy = sum(o["qty"] - (o["filled_qty"] or 0) for o in active_orders(self.mode, side="SELL")
                   if o["kind"] not in RV_KINDS)
        out = lent_qty(self.mode) + (lent_qty("SHADOW") if lm == "SHADOW" else 0)
        return held, held - out - busy

    def _open_sell_first(self, ts, p, src, qty, best_bid, detail, lm):
        if lm == "SHADOW":
            px = self._walk(self._bids, qty) or best_bid
            tgt, stop = self._levels(src, px, p)
            with db.tx() as c:
                c.execute("INSERT INTO swing_reverse(mode, qty, open_qty, sell_px, target, stop, opened_at, charges, src) "
                          "VALUES('SHADOW',?,?,?,?,?,?,?,?)",
                          (qty, qty, px, tgt, stop, ts, leg_charges(qty * px, "SELL", "DELIVERY",
                                                                     p["brokerage_per_order"]), src))
            event("RV_SHADOW", f"{src} would SELL {qty} held shares @ {px:.2f} ({detail}); buy back at {tgt:.2f} "
                               f"or stop {stop:.2f} – log only, nothing sent", ts)
            return True, None
        oid, err = self._place(ts, "SELL", qty, best_bid, RV_SELL, {"why": "RV_SELL", "detail": detail, "src": src},
                               p=p, market=True)
        return bool(oid), err

    def _rv_try_sell(self, now, ts, p, bids, asks, ltp, vwap, rsi, rsi_p, best_bid, best_ask):
        ok, detail, ratio = sr.reverse_signal(p, bids, asks, ltp, vwap, rsi, rsi_p)
        if not p.get("rv_enabled"):
            self.rv_note = None
            return
        self.rv_note = detail
        if not ok:
            return
        if self.last_rv and (now - self.last_rv).total_seconds() < p["rv_gap_sec"]:
            return                                          # pacing, not a block
        lm = self._leg_mode("BOOK", p)
        n_open = sum(1 for l in open_legs(lm) if (l.get("src") or "BOOK") == "BOOK") + \
            sum(1 for o in active_orders(self.mode, kind=RV_SELL) if _meta(o).get("src", "BOOK") == "BOOK")
        why = self._sell_room(now, p, best_bid, best_ask, lm)
        if not why and n_open >= p["rv_max_open"]:
            why = f"{int(p['rv_max_open'])} down-move trades already open"
        if why:
            self.rv_note = f"{detail} – {why}"
            return
        held, free = self._free_held(lm)
        out = lent_qty(lm) if lm == "SHADOW" else lent_qty(self.mode)
        room = min(int(held * p["rv_max_lent_pct"] / 100) - out, free)
        qty, note = sr.reverse_qty(p, ratio, bids, best_bid, max(0, room))
        if qty < 1:
            self.rv_note = f"{detail} – {note}"
            return
        self.last_rv = now
        done, err = self._open_sell_first(ts, p, "BOOK", qty, best_bid, f"{detail}, {note}", lm)
        self.rv_note = f"{detail} – " + (("log only: " if lm == "SHADOW" else "sold ") + str(qty) if done else err)

    def _churn_try_sell(self, now, ts, p, ltp, best_bid, best_ask):
        if not p.get("ch_enabled"):
            self.ch_note = None
            return
        self.ch_low = ltp if not self.ch_low else min(self.ch_low, ltp)
        lm = self._leg_mode("CHURN", p)
        mine = [l for l in open_legs(lm) if l.get("src") == "CHURN"]
        pending = [o for o in active_orders(self.mode, kind=RV_SELL) if _meta(o).get("src") == "CHURN"]
        top = max([l["sell_px"] for l in mine] + [o["limit_px"] for o in pending], default=None)
        ok, detail = sr.churn_signal(p, ltp, self.ch_low, top, self._ratio)
        self.ch_note = detail
        if not ok or pending:
            return
        why = self._sell_room(now, p, best_bid, best_ask, lm)
        if not why and len(mine) >= p["ch_max_levels"]:
            why = f"{int(p['ch_max_levels'])} churn sells already open"
        held, free = self._free_held(lm)
        out = sum(l["open_qty"] for l in mine)
        room = min(int(held * p["ch_max_float_pct"] / 100) - out, free)
        floor_px = best_bid * (1 - p["max_spread_pct"] / 100)
        offered = sum(int(q or 0) for px, q, *_ in (self._bids or []) if px and px >= floor_px - 1e-9)
        qty = min(int(p["ch_qty"]), room, offered)
        if not why and qty < min(10, int(p["ch_qty"])):
            why = f"only {max(qty, 0)} shares free/bid"
        if why:
            self.ch_note = f"{detail} – {why}"
            return
        done, err = self._open_sell_first(ts, p, "CHURN", qty, best_bid, detail, lm)
        self.ch_note = f"{detail} – " + (("log only: " if lm == "SHADOW" else "sold ") + str(qty) if done else err)

    def _leg_closed(self, leg, px):
        if (leg.get("src") or "BOOK") == "CHURN":
            self.ch_low = px                     # measure the next bounce from the buy-back price

    def _rv_manage(self, now, ts, p):
        """Buy back each open sell-first trade at its target, its stop, or at rv_cover_time."""
        ask = self._asks[0][0] if self._asks else None
        hhmm = now.strftime("%H:%M")
        if self.mode == "LIVE":                  # log-only legs: closed at the real ask, nothing sent
            for leg in open_legs("SHADOW"):
                cost = self._walk(self._asks, leg["open_qty"]) if self._asks else None
                why = "EOD" if leg["opened_at"][:10] < ts[:10] else sr.reverse_exit(p, leg, ask, cost, hhmm)
                if not why:
                    continue
                px = cost or ask or self._ltp
                ch = leg_charges(leg["open_qty"] * px, "BUY", "DELIVERY", p["brokerage_per_order"])
                with db.tx() as c:
                    c.execute("UPDATE swing_reverse SET open_qty=0, cover_value=cover_value+?, charges=charges+?, "
                              "closed_at=?, exit_reason=? WHERE id=?", (leg["open_qty"] * px, ch, ts, why, leg["id"]))
                event("RV_SHADOW", f"{leg.get('src') or 'BOOK'} would BUY BACK {leg['open_qty']} @ {px:.2f} ({why}) "
                                   f"→ ₹{leg['open_qty'] * (leg['sell_px'] - px):,.0f} before charges – log only", ts)
                self._leg_closed(leg, px)
        legs = open_legs(self.mode)
        if not legs:
            return
        working = {o["rv_id"] for o in active_orders(self.mode, kind=RV_COVER)}
        for leg in legs:
            if leg["id"] in working:
                continue
            cost = self._walk(self._asks, leg["open_qty"]) if self._asks else None
            why = "EOD" if leg["opened_at"][:10] < ts[:10] else sr.reverse_exit(p, leg, ask, cost, hhmm)
            if not why:
                continue
            oid, err = self._place(ts, "BUY", leg["open_qty"], ask or leg["sell_px"], RV_COVER,
                                   {"why": "RV_" + why, "rv_id": leg["id"]}, p=p, market=True)
            if err:
                event("WARN", f"buy-back of sell-first #{leg['id']} not placed: {err}", ts)
                break

    def _rv_fill(self, o, qty, px, ts, p):
        """Book a fill of a sell-first order (opens/extends a trade) or a buy-back (closes it)."""
        qty = int(qty)
        if qty <= 0:
            return
        if o["kind"] == RV_SELL:
            src = _meta(o).get("src") or "BOOK"
            ch = leg_charges(qty * px, "SELL", "DELIVERY", p["brokerage_per_order"])
            leg = db.row("SELECT * FROM swing_reverse WHERE id=?", (o["rv_id"],)) if o.get("rv_id") else None
            with db.tx() as c:
                if leg:
                    n = leg["qty"] + qty
                    avg = (leg["sell_px"] * leg["qty"] + px * qty) / n
                    tgt, stop = self._levels(src, avg, p)
                    c.execute("UPDATE swing_reverse SET qty=?, open_qty=open_qty+?, sell_px=?, target=?, stop=?, "
                              "charges=charges+? WHERE id=?", (n, qty, avg, tgt, stop, ch, leg["id"]))
                    rid = leg["id"]
                else:
                    tgt, stop = self._levels(src, px, p)
                    c.execute("INSERT INTO swing_reverse(mode, qty, open_qty, sell_px, target, stop, opened_at, charges, src) "
                              "VALUES(?,?,?,?,?,?,?,?,?)", (o["mode"], qty, qty, px, tgt, stop, ts, ch, src))
                    rid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
                c.execute("UPDATE swing_orders SET rv_id=? WHERE id=?", (rid, o["id"]))
            leg = db.row("SELECT * FROM swing_reverse WHERE id=?", (rid,))
            event("FILL", f"{o['mode']} {src} SELL-FIRST {qty} held shares @ {px:.2f} → #{rid}, buy back at "
                          f"{leg['target']:.2f} (stop {leg['stop']:.2f})", ts)
            return
        leg = db.row("SELECT * FROM swing_reverse WHERE id=?", (o["rv_id"],))
        if not leg:
            event("ERROR", f"buy-back order #{o['id']} has no sell-first trade", ts)
            return
        qty = min(qty, leg["open_qty"])
        ch = leg_charges(qty * px, "BUY", "DELIVERY", p["brokerage_per_order"])
        left = leg["open_qty"] - qty
        why = (_meta(o).get("why") or "RV_").replace("RV_", "")
        with db.tx() as c:
            c.execute("UPDATE swing_reverse SET open_qty=?, cover_value=cover_value+?, charges=charges+?, "
                      "closed_at=?, exit_reason=? WHERE id=?",
                      (left, qty * px, ch, ts if left == 0 else None, why, leg["id"]))
        event("FILL", f"{o['mode']} BOUGHT BACK {qty} @ {px:.2f} for {leg.get('src') or 'BOOK'} sell-first "
                      f"#{leg['id']} ({why}) profit ₹{qty * (leg['sell_px'] - px):,.0f} before charges", ts)
        if left == 0:
            self._leg_closed(leg, px)

    # ---- LIVE: order-book sync, exits, reconciliation
    def _live_sync(self, now, ts, p, force=False):
        if not force and self._last_sync and (now - self._last_sync).total_seconds() < p["live_sync_sec"]:
            return
        self._last_sync = now
        orders = [o for o in active_orders("LIVE") if o["status"] != "SENDING"]
        if not orders:
            return
        try:
            book = self.broker.order_book()
        except Exception as e:  # noqa: BLE001
            log.warning("event=SWING_ORDERBOOK_FAILED error=%s", e)
            return
        by_id = {r["broker_order_id"]: r for r in book if r.get("broker_order_id")}
        by_tag = {r["tag"]: r for r in book if r.get("tag")}
        for o in orders:
            r = by_id.get(o["broker_order_id"] or "") or (by_tag.get(o["tag"]) if o["tag"] else None)
            if r is None:
                age = (now.replace(tzinfo=None) - datetime.strptime(o["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds()
                if o["status"] == "UNKNOWN" and age > 180:
                    with db.tx() as c:
                        c.execute("UPDATE swing_orders SET status='REJECTED', done_at=?, message=? WHERE id=?",
                                  (ts, "not found in IIFL order book after 180 s – treated as not placed", o["id"]))
                    event("REJECT", f"LIVE order #{o['id']} not found at IIFL – treated as not placed", ts)
                continue
            if not o["broker_order_id"] and r.get("broker_order_id"):
                with db.tx() as c:
                    c.execute("UPDATE swing_orders SET broker_order_id=? WHERE id=?", (r["broker_order_id"], o["id"]))
            status = r["status"]
            filled = int(r.get("filled_qty") or 0)
            if status == "COMPLETE" and filled <= 0:
                filled = int(o["qty"])
            delta = filled - int(o["filled_qty"] or 0)
            if delta > 0:
                avg = r.get("avg_price") or None
                prev_val = (o["avg_px"] or 0) * (o["filled_qty"] or 0)
                px = round((avg * filled - prev_val) / delta, 4) if avg else o["limit_px"]
                if o["kind"] in RV_KINDS:
                    self._rv_fill(o, delta, px, ts, p)
                elif o["side"] == "BUY":
                    self._fill_buy(o, ts, p, qty=delta, px=px)
                else:
                    lot = db.row("SELECT * FROM swing_lots WHERE id=?", (o["lot_id"],))
                    if lot:
                        self._sell_lot(lot, delta, px, ts, p, _meta(o).get("why") or "TARGET", force=True)
                with db.tx() as c:
                    c.execute("UPDATE swing_orders SET filled_qty=?, avg_px=? WHERE id=?",
                              (filled, avg or o["limit_px"], o["id"]))
            new = {"COMPLETE": "FILLED", "CANCELLED": "CANCELLED", "REJECTED": "REJECTED"}.get(status)
            if new is None and status == "PARTIAL" and o["status"] not in ("CANCELLING", "PARTIAL"):
                new = "PARTIAL"
            if new and new != o["status"]:
                done = ts if new in ("FILLED", "CANCELLED", "REJECTED") else None
                with db.tx() as c:
                    c.execute("UPDATE swing_orders SET status=?, done_at=COALESCE(?, done_at), fill_px=?, "
                              "message=COALESCE(?, message) WHERE id=?",
                              (new, done, r.get("avg_price"), r.get("reject_reason") or None, o["id"]))
                if new == "REJECTED":
                    event("REJECT", f"IIFL rejected LIVE {o['side']} {o['qty']} @ {o['limit_px']}: "
                                    f"{r.get('reject_reason') or r.get('raw_status')}", ts)

    def _cancel_live(self, o, ts):
        if o["status"] in ("CANCELLING", "SENDING") or not o["broker_order_id"]:
            return
        try:
            self.broker.cancel_order(o["broker_order_id"])
            with db.tx() as c:
                c.execute("UPDATE swing_orders SET status='CANCELLING' WHERE id=?", (o["id"],))
        except Exception as e:  # noqa: BLE001
            event("ERROR", f"cancel of IIFL order {o['broker_order_id']} failed: {str(e)[:150]}", ts)

    def _live_exits(self, ts, p):
        """Every open LIVE lot keeps exactly one resting SELL limit at IIFL: its exit
        intent (RSI / sell wall) if set, else its target. Nothing is placed while an
        order for the lot (its buy, or a sell) is still working."""
        if not p.get("resting_targets"):
            # clear any target limits still pending at IIFL (e.g. from before this setting)
            for o in active_orders("LIVE", side="SELL"):
                m = _meta(o)
                if m.get("why") == "TARGET" and not m.get("market"):
                    self._cancel_live(o, ts)
        busy = {o["lot_id"] for o in active_orders("LIVE") if o["lot_id"]}
        todo = [l for l in open_lots("LIVE") if l["id"] not in busy]
        if not p.get("resting_targets"):
            bid = self._bids[0][0] if self._bids else None
            # only lots with an exit intent, or whose target the bid has reached, need an order now
            todo = [l for l in todo if l["exit_intent"] or (bid and bid >= l["target"] - 1e-6)]
        # RSI / sell-wall exits first, then targets nearest the price (most likely to fill)
        todo.sort(key=lambda l: (0 if l["exit_intent"] else 1, l["target"]))
        self.sell_note = (f"{len(todo)} lot(s) waiting for a target order" if p.get("resting_targets")
                          else f"{len(todo)} lot(s) at target – selling at market") if todo else None
        # shares physically at IIFL for lot sells = lots − sold-first (lent) − lot sells already working
        free = sum(l["open_qty"] for l in open_lots("LIVE")) - lent_qty("LIVE") - \
            sum(o["qty"] - (o["filled_qty"] or 0) for o in active_orders("LIVE", side="SELL") if o["kind"] not in RV_KINDS)
        for l in todo:
            intent = None
            if l["exit_intent"]:
                try:
                    intent = json.loads(l["exit_intent"])
                except (TypeError, ValueError):
                    intent = None
            market = False
            if intent:
                qty, price, why = min(int(intent["qty"]), l["open_qty"]), float(intent["price"]), intent["why"]
                bid = self._bids[0][0] if self._bids else None
                if p.get("instant_orders") and bid and bid >= l["entry"] * (1 + p["sw_min_profit_pct"] / 100):
                    market, price = True, bid             # sell now at the market
                elif price < l["entry"] or (p.get("instant_orders") and not market):
                    qty, price, why = l["open_qty"], l["target"], "TARGET"
            else:
                qty, price, why = l["open_qty"], l["target"], "TARGET"
            if why == "TARGET" and not p.get("resting_targets"):
                bid = self._bids[0][0] if self._bids else None
                got = self._walk(self._bids, qty)
                if not bid or bid < l["target"] - 1e-6 or got is None or got < l["entry"]:
                    continue                                # not there yet: nothing pending at IIFL
                market, price = True, bid
            if qty > free:
                self.sell_note = f"lot #{l['id']} waits: {lent_qty('LIVE'):,} shares are sold-first, buy-back pending"
                continue
            oid, err = self._place(ts, "SELL", qty, price, l["kind"], {"why": why}, lot_id=l["id"], p=p, market=market)
            if oid:
                free -= qty
            if err:
                # keep the exit intent: it is retried next second. Sells never block buys.
                self.sell_note = f"{len(todo)} lot(s) waiting for a sell order ({err})"
                break
            if intent:
                with db.tx() as c:
                    c.execute("UPDATE swing_lots SET exit_intent=NULL WHERE id=?", (l["id"],))

    def _live_recon(self, now, ts, p):
        if self._last_recon and (now - self._last_recon).total_seconds() < p["live_recon_sec"]:
            return
        self._last_recon = now
        ours = sum(l["open_qty"] for l in open_lots("LIVE"))
        if ours <= 0:
            return
        try:
            owned = self.broker.broker_owned_quantity(p["instrument_id"], p["symbol"], "DELIVERY",
                                                      self.broker.positions(), self.broker.holdings())
        except Exception as e:  # noqa: BLE001
            log.warning("event=SWING_RECON_FAILED error=%s", e)
            return
        lent = lent_qty("LIVE")
        expected = ours - lent              # sold-first shares are out until their buy-back
        set_state("recon", {"ts": ts, "bot_qty": ours, "broker_qty": owned, "lent_qty": lent})
        if owned < expected and not get_state("paused", False):
            set_state("paused", True)
            event("MISMATCH", f"IIFL shows {owned:,} SBC shares but the bot's LIVE lots hold {ours:,}"
                              + (f" ({lent:,} sold-first)" if lent else "") + ". "
                              f"New buys PAUSED – check the IIFL app, then press 'Allow new buys'.", ts)

    def _expire_orders(self, now, ts):
        p = params()
        cutoff = (now - timedelta(seconds=p["sw_limit_life_sec"])).strftime("%Y-%m-%d %H:%M:%S")
        if self.mode == "LIVE":
            for o in active_orders("LIVE"):
                if o["ts"] >= cutoff or o["status"] not in ("OPEN", "PARTIAL"):
                    continue
                if o["side"] == "BUY" or _meta(o).get("why") in ("RSI_EXIT", "SELL_WALL"):  # targets rest all day
                    self._cancel_live(o, ts)
            return
        old = db.rows("SELECT id, side, qty, limit_px, kind FROM swing_orders WHERE mode='PAPER' AND status='OPEN' "
                      "AND ts < ?", (cutoff,))
        for o in old:
            with db.tx() as c:
                c.execute("UPDATE swing_orders SET status='CANCELLED', done_at=? WHERE id=?", (ts, o["id"]))
        walls = [o for o in old if o["kind"] != "SCALP"]
        if walls:      # scalp cancels are routine – counted on the Orders tab, not logged
            event("CANCEL", f"{len(walls)} unfilled wall order(s) cancelled after {p['sw_limit_life_sec']}s", ts)

    def cancel_all_live(self):
        """Emergency button: cancel every working LIVE order at IIFL (lots stay)."""
        ts = self.now_fn().strftime("%Y-%m-%d %H:%M:%S")
        n = 0
        for o in active_orders("LIVE"):
            if o["broker_order_id"] and o["status"] in ("OPEN", "PARTIAL", "UNKNOWN"):
                self._cancel_live(o, ts)
                n += 1
        event("CANCEL", f"Cancel-all pressed: {n} LIVE order(s) sent for cancellation", ts)
        return n

    def end_of_day(self):
        ts = self.now_fn().strftime("%Y-%m-%d %H:%M:%S")
        with db.tx() as c:
            n = c.execute("UPDATE swing_orders SET status='CANCELLED', done_at=? WHERE status='OPEN' AND mode='PAPER'",
                          (ts,)).rowcount
        s = summary((get_state("heartbeat") or {}).get("ltp"), self.mode)
        left = open_legs(self.mode)
        if left:
            event("WARN", f"{len(left)} sell-first trade(s) still open at day end "
                          f"({sum(l['open_qty'] for l in left):,} shares) – bought back at tomorrow's open", ts)
        event("EOD", f"day end · {self.mode} · {n} paper orders cancelled · realised ₹{s['realized_net']:,.0f} · "
                     f"open lots {s['open_lots']} ({s['open_qty']:,} sh) · unrealised ₹{s['unrealized']:,.0f}", ts)


# ------------------------------------------------------------------ service loop
def run():
    import broker
    import market_calendar as cal
    import market_data
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bot = SwingBot()
    print(f"SBC swing bot started in {current_mode()} mode.")
    in_session = False
    fails = 0
    depth_ok, depth_fails = True, 0
    while True:
        p = params()
        now = datetime.now(IST)
        open_ = cal.is_trading_day(now) and cal.parse_hhmm("09:15") <= now.time() < cal.parse_hhmm("15:30")
        if not open_:
            if in_session:
                bot.end_of_day()
                in_session = False
            set_state("heartbeat", {**(get_state("heartbeat") or {}), "bot_ts": now.strftime("%Y-%m-%d %H:%M:%S"),
                                    "market": "closed", "session_expired": False, "mode": current_mode()})
            time.sleep(30)
            continue
        if not in_session or bot.day != now.date():
            bot.warmup()
            in_session = True
        if get_state("cancel_all"):
            set_state("cancel_all", False)
            bot.cancel_all_live()
        try:
            status, body = market_data.market_quote(p["instrument_id"], exchange=p["exchange"])
            if broker.is_session_error(status, body):
                event("SESSION", "IIFL session expired – log in on the dashboard. No new orders until then.")
                set_state("heartbeat", {**(get_state("heartbeat") or {}), "market": "open", "session_expired": True,
                                        "bot_ts": now.strftime("%Y-%m-%d %H:%M:%S")})
                time.sleep(60)
                continue
            depth = None
            if depth_ok:
                try:
                    _, depth = market_data.market_depth(p["instrument_id"], exchange=p["exchange"])
                    depth_fails = 0
                except Exception as e:  # noqa: BLE001
                    depth_fails += 1
                    if depth_fails >= 5:
                        depth_ok = False
                        event("ERROR", f"marketdepth failing ({str(e)[:150]}) – stopped asking; walls need depth")
            bot.on_quote(body, depth)
            fails = 0
        except Exception as e:  # noqa: BLE001
            fails += 1
            log.exception("swing bot loop error")
            if fails in (1, 10, 100):
                event("ERROR", f"loop failed ({fails}x): {str(e)[:200]}")
        time.sleep(p["poll_sec"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="SBC swing bot")
    ap.add_argument("cmd", choices=["run", "status"])
    a = ap.parse_args(argv)
    ensure_schema()
    if a.cmd == "run":
        run()
    else:
        hb = get_state("heartbeat") or {}
        print(json.dumps({"mode": current_mode(), "live_gate": live_gate(),
                          "heartbeat": {k: hb.get(k) for k in ("ts", "ltp", "rsi", "block", "scalp", "reverse", "churn", "sells")},
                          "paused": bool(get_state("paused", False)), "halted": bool(get_state("halted", False)),
                          "recon": get_state("recon"),
                          "limits": {k: params()[k] for k in ("capital", "live_max_capital", "sw_underwater_cap",
                                                               "sw_floor_price", "last_buy_time", "qty_min", "qty_max",
                                                               "live_max_qty_per_order", "rv_enabled", "rv_live",
                                                               "ch_enabled", "ch_live", "ch_bounce_pct", "ch_step_pct",
                                                               "ch_target_pct", "ch_qty", "ch_max_levels")},
                          "recent_blocks": [r["msg"] for r in db.rows(
                              "SELECT msg FROM swing_events WHERE kind IN ('REJECT','MISMATCH','SESSION','ERROR','WARN') "
                              "ORDER BY id DESC LIMIT 8")],
                          "summary": summary(hb.get("ltp"))}, indent=1))


if __name__ == "__main__":
    sys.exit(main())
