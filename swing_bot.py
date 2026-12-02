"""SBC Swing Bot – live market data, PAPER orders (rule sheet v1, swing_rules.py).

    python swing_bot.py run          # the service loop (deploy/sbc-swing.service)
    python swing_bot.py status       # print lots / P&L

What it does every few seconds during market hours:
  1. Reads SBC's live quote + top-5 order book from IIFL (read-only API call).
  2. Builds 1-minute candles from the quotes -> RSI14 (1m) and "high volume".
  3. Tracks walls: a single bid/ask level with >= sw_wall_qty shares. A wall
     counts only after it stayed sw_wall_hold_sec AND >= sw_wall_confirm_qty
     shares traded since it appeared AND price has not broken through it.
     A wall that vanishes without trades is logged as "pulled" and ignored.
  4. Buy wall  -> paper LIMIT buy at best bid (size 300/700/1500 by strength),
                  unless a rule blocks it (floor, RSI, day fall, underwater cap…).
     Sell wall -> paper LIMIT sell at best ask for ~50% of the in-profit lots.
     Each lot  -> paper LIMIT sell at its target (+1.5%, or +1% if RSI was high).
  5. Paper fills: a buy limit fills when LTP or best ask reaches it; a sell
     limit when LTP or best bid reaches it. Unfilled limits are cancelled after
     sw_limit_life_sec. No lot is ever sold below its buy price.

THIS VERSION NEVER SENDS ORDERS TO IIFL. Live orders get added only after the
paper results have been reviewed (rollout step 3).
"""

import argparse
import json
import logging
import math
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import db
import swing_rules as sr
from lab_backtest import leg_charges

IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("iifl.swing_bot")
MODE = "PAPER"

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
"""


def ensure_schema():
    c = db.conn()
    c.executescript(SCHEMA)
    for table in ("swing_lots", "swing_orders"):          # added 30 Nov: WALL vs SCALP
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})").fetchall()}
        if "kind" not in cols:
            c.execute(f"ALTER TABLE {table} ADD COLUMN kind TEXT NOT NULL DEFAULT 'WALL'")
        if table == "swing_lots" and "exit_reason" not in cols:
            c.execute("ALTER TABLE swing_lots ADD COLUMN exit_reason TEXT")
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
    return out


def event(kind, msg, ts=None):
    ts = ts or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")
    with db.tx() as c:
        c.execute("INSERT INTO swing_events(ts, kind, msg) VALUES(?,?,?)", (ts, kind, msg))
    log.info("event=%s %s", kind, msg)


def open_lots():
    return db.rows("SELECT * FROM swing_lots WHERE open_qty > 0 ORDER BY id")


def summary(price=None):
    p = params()
    lots = open_lots()
    closed = db.rows("SELECT * FROM swing_lots WHERE open_qty = 0")
    realized = 0.0
    for l in db.rows("SELECT * FROM swing_lots"):
        sold_qty = l["qty"] - l["open_qty"]
        realized += l["sold_value"] - sold_qty * l["entry"]
    est_charges = sum(l["charges"] for l in db.rows("SELECT charges FROM swing_lots"))
    charges = est_charges if p.get("count_charges") else 0.0
    invested = sum(l["open_qty"] * l["entry"] for l in lots)
    mtm = sum(l["open_qty"] * (price - l["entry"]) for l in lots) if price else 0.0
    return {
        "mode": MODE, "capital": p["capital"], "invested": round(invested, 2),
        "cash": round(p["capital"] - invested + realized - charges, 2),
        "realized_gross": round(realized, 2), "charges": round(charges, 2),
        "est_charges": round(est_charges, 2), "count_charges": bool(p.get("count_charges")),
        "realized_net": round(realized - charges, 2), "unrealized": round(mtm, 2),
        "underwater": round(sr.underwater_value([(l["open_qty"], l["entry"]) for l in lots], price or 0), 2) if price else None,
        "underwater_cap": p["sw_underwater_cap"], "open_lots": len(lots),
        "open_qty": sum(l["open_qty"] for l in lots), "closed_lots": len(closed),
        "by_kind": {k: {"closed": sum(1 for l in closed if l["kind"] == k),
                        "gross": round(sum(l["sold_value"] - (l["qty"] - l["open_qty"]) * l["entry"]
                                           for l in db.rows("SELECT * FROM swing_lots") if l["kind"] == k), 2),
                        "open": sum(1 for l in lots if l["kind"] == k)} for k in ("WALL", "SCALP")},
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

    def vol_high(self, x):
        if len(self.vols) < 21:
            return False
        avg = sum(self.vols[-21:-1]) / 20
        return avg > 0 and self.vols[-1] >= x * avg


# ------------------------------------------------------------------ the bot
class SwingBot:
    def __init__(self, now_fn=None):
        ensure_schema()
        self.now_fn = now_fn or (lambda: datetime.now(IST))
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
        self.prev_close = prior[-1]["close"] if prior else None
        self.day = today
        event("START", f"{MODE} mode · warm-up {len(rows)} candles · yesterday close {self.prev_close}")

    # ---- one quote
    def on_quote(self, body, depth_body=None):
        import svie_data
        p = params()
        now = self.now_fn()
        ts = now.strftime("%Y-%m-%d %H:%M:%S")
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
        stale = self._tick_age(body, now)
        if stale is not None and stale > p["max_quote_age_sec"]:
            set_state("heartbeat", {**(get_state("heartbeat") or {}), "ts": ts, "ltp": ltp,
                                    "block": f"IIFL quote is {int(stale)}s old – not trading on it"})
            return
        self.cum_vol = q["volume"]
        self.minutes.update(now, ltp, q["volume"])
        self.last_quote = now
        rsi, rsi_p = self.minutes.rsi(), self.minutes.rsi_prev()

        self._paper_fills(ts, ltp, best_bid, best_ask)
        self._expire_orders(now, ts)
        buy_wall, sell_wall = self._track_walls(now, ts, bids, asks, ltp, p)

        info = {"ts": ts, "ltp": ltp, "bid": best_bid, "ask": best_ask, "rsi": rsi, "volume": q["volume"],
                "bids": bids[:5], "asks": asks[:5], "prev_close": self.prev_close,
                "walls": {s: [{"price": k, "qty": v["qty"], "age": int((now - v["first"]).total_seconds()),
                               "traded": self._traded_since(v["vol0"])}
                              for k, v in self.walls[s].items()] for s in self.walls},
                "depth_levels": len(bids) + len(asks), "block": None,
                "total_bid_qty": q["total_buy_qty"], "total_ask_qty": q["total_sell_qty"],
                "market": "open", "session_expired": False}

        if sell_wall:
            self._book_on_sell_wall(ts, best_ask or ltp, p)
        if p.get("rsi_exit") and rsi is not None and rsi >= p["rsi_exit"] and best_bid:
            self._rsi_exit(ts, best_bid, rsi, p)
        vwap = None
        try:
            item = (body.get("result") or [{}])[0]
            vwap = float(item.get("averageTradedPrice") or 0) or None
        except (AttributeError, TypeError, ValueError, IndexError):
            pass
        info["vwap"] = vwap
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
        info["block"] = self.last_block
        info["scalp"] = self.scalp_note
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
    def _track_walls(self, now, ts, bids, asks, ltp, p):
        fired = {"BID": False, "ASK": False}
        for side, levels in (("BID", bids), ("ASK", asks)):
            seen = dict(sr.find_walls(levels, p["sw_wall_qty"]))
            book = self.walls[side]
            for price in list(book):
                if price not in seen:
                    w = book.pop(price)
                    traded = self._traded_since(w["vol0"])
                    if traded < p["sw_wall_confirm_qty"] and not w["confirmed"]:
                        event("WALL_PULLED", f"{side} wall {w['qty']:,} @ {price} vanished with only {traded:,} traded – ignored", ts)
            for price, qty in seen.items():
                w = book.setdefault(price, {"first": now, "qty": qty, "vol0": self.cum_vol, "confirmed": False,
                                            "last_fire": None})
                w["qty"] = qty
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
        return fired["BID"], fired["ASK"]

    # ---- orders (paper)
    def _try_buy(self, now, ts, best_bid, rsi, rsi_p, p):
        if now.strftime("%H:%M") > p["last_buy_time"]:
            return "after last buy time"
        if db.scalar("SELECT COUNT(*) FROM swing_orders WHERE side='BUY' AND status='OPEN' AND kind='WALL'"):
            return "a wall buy order is already open"
        qty = sr.order_qty(p, rsi is not None and rsi_p is not None and rsi > rsi_p,
                           self.minutes.vol_high(p["sw_vol_high_x"]))
        lots = open_lots()
        last = db.row("SELECT entry FROM swing_lots ORDER BY id DESC LIMIT 1")
        s = summary(best_bid)
        why = sr.buy_block_reason(p, price=best_bid, rsi=rsi, prev_close=self.prev_close,
                                  lots=[(l["open_qty"], l["entry"]) for l in lots],
                                  last_buy=last["entry"] if last and lots else None,
                                  cash=s["cash"], capital=p["capital"], qty=qty,
                                  killed=bool(get_state("paused", False)))
        if why:
            return why
        with db.tx() as c:
            c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, kind) "
                      "VALUES(?,?,?,?,?,?,?,?)", (MODE, ts, "BUY", qty, best_bid,
                                                  json.dumps({"rsi": rsi, **self._queue(best_bid, "BID")}), "OPEN", "WALL"))
        event("ORDER", f"{MODE} WALL BUY {qty} @ {best_bid} (limit at best bid, RSI {rsi and round(rsi)})", ts)
        return None

    def _try_scalp(self, now, ts, best_bid, rsi, p, detail):
        if now.strftime("%H:%M") > p["last_buy_time"]:
            return "after last buy time"
        if self.last_scalp and (now - self.last_scalp).total_seconds() < p["sc_order_gap_sec"]:
            return None                                    # pacing, not a block
        if db.scalar("SELECT COUNT(*) FROM swing_orders WHERE side='BUY' AND status='OPEN' AND kind='SCALP'") \
                >= p["sc_max_open_orders"]:
            return None
        lots = open_lots()
        last = db.row("SELECT entry FROM swing_lots ORDER BY id DESC LIMIT 1")
        s = summary(best_bid)
        why = sr.buy_block_reason({**p, "sw_rebuy_gap_pct": p["sc_rebuy_gap_pct"]}, price=best_bid, rsi=rsi,
                                  prev_close=self.prev_close, lots=[(l["open_qty"], l["entry"]) for l in lots],
                                  last_buy=last["entry"] if last and lots else None, cash=s["cash"],
                                  capital=p["capital"], qty=int(p["sc_qty"]), killed=bool(get_state("paused", False)))
        if why:
            return why
        self.last_scalp = now
        with db.tx() as c:
            c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, kind) "
                      "VALUES(?,?,?,?,?,?,?,?)", (MODE, ts, "BUY", int(p["sc_qty"]), best_bid,
                                                  json.dumps({"rsi": rsi, "kind": "SCALP", **self._queue(best_bid, "BID")}),
                                                  "OPEN", "SCALP"))
        self._scalp_orders = getattr(self, "_scalp_orders", 0) + 1
        if self._scalp_orders <= 3 or self._scalp_orders % 50 == 0:   # keep the log readable
            event("ORDER", f"{MODE} SCALP BUY {int(p['sc_qty'])} @ {best_bid} ({detail}) "
                           f"[{self._scalp_orders} scalp orders today]", ts)
        return None

    def _book_on_sell_wall(self, ts, best_ask, p):
        pending = {r["lot_id"] for r in db.rows("SELECT lot_id FROM swing_orders WHERE side='SELL' AND status='OPEN'")}
        lots = [(l["id"], l["open_qty"], l["entry"]) for l in open_lots() if l["id"] not in pending]
        for lot_id, qty in sr.lots_to_book_on_sell_wall(p, lots, best_ask):
            with db.tx() as c:
                c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, lot_id) "
                          "VALUES(?,?,?,?,?,?,?,?)", (MODE, ts, "SELL", qty, best_ask,
                                                      json.dumps({"why": "SELL_WALL", **self._queue(best_ask, "ASK")}),
                                                      "OPEN", lot_id))
            event("ORDER", f"{MODE} SELL {qty} of lot #{lot_id} @ {best_ask} (sell wall)", ts)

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
        try:
            meta = json.loads(o["reason"] or "{}")
            meta = meta if isinstance(meta, dict) else {}
        except (TypeError, ValueError):
            meta = {}
        cleared = self._traded_since(meta.get("vol0")) >= (meta.get("queue") or 0) + o["qty"]
        if o["side"] == "BUY":
            return ltp < lim - eps or (best_ask is not None and best_ask <= lim + eps) or \
                (abs(ltp - lim) < eps and cleared)
        return ltp > lim + eps or (best_bid is not None and best_bid >= lim - eps) or \
            (abs(ltp - lim) < eps and cleared)

    def _rsi_exit(self, ts, best_bid, rsi, p):
        """RSI14 >= rsi_exit: sell every lot that is in profit at the best bid (a limit
        order that fills at once). Lots below cost are never sold."""
        pending = {r["lot_id"] for r in db.rows("SELECT lot_id FROM swing_orders WHERE side='SELL' AND status='OPEN'")}
        n = 0
        for l in open_lots():
            if l["id"] in pending or best_bid < l["entry"] * (1 + p["sw_min_profit_pct"] / 100):
                continue
            with db.tx() as c:
                c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, lot_id, kind) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", (MODE, ts, "SELL", l["open_qty"], best_bid,
                                                        json.dumps({"why": "RSI_EXIT", **self._queue(best_bid, "BID")}),
                                                        "OPEN", l["id"], l["kind"]))
            n += 1
        if n:
            event("ORDER", f"{MODE} RSI {rsi:.0f} ≥ {p['rsi_exit']:.0f}: selling {n} in-profit lot(s) @ {best_bid}", ts)

    def _paper_fills(self, ts, ltp, best_bid, best_ask):
        p = params()
        for o in db.rows("SELECT * FROM swing_orders WHERE status='OPEN' ORDER BY id"):
            if not self._limit_filled(o, ltp, best_bid, best_ask):
                continue
            if o["side"] == "BUY":
                self._fill_buy(o, ts, p)
            else:
                self._fill_sell(o, o["limit_px"], ts, p)
        # standing targets (limit sells resting at the exchange in live mode). Queue at the
        # target is unknown, so only a trade ABOVE it or a bid AT it counts as a fill.
        for l in open_lots():
            if ltp > l["target"] + 1e-6 or (best_bid and best_bid >= l["target"] - 1e-6):
                if not db.scalar("SELECT COUNT(*) FROM swing_orders WHERE status='OPEN' AND lot_id=?", (l["id"],)):
                    self._sell_lot(l, l["open_qty"], l["target"], ts, p, "TARGET")

    def _fill_buy(self, o, ts, p):
        px = o["limit_px"]
        rsi = (json.loads(o["reason"] or "{}") or {}).get("rsi")
        kind = o["kind"] if "kind" in o.keys() else "WALL"
        if kind == "SCALP":
            tgt = math.ceil(round(px * (1 + p["sc_target_pct"] / 100) / p["tick"], 6)) * p["tick"]
        else:
            tgt = sr.target_price(p, px, rsi, p["tick"])
        ch = leg_charges(o["qty"] * px, "BUY", "DELIVERY", p["brokerage_per_order"])
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, rsi, opened_at, charges, kind) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", (MODE, o["qty"], o["qty"], px, tgt, rsi, ts, ch, kind))
            lot_id = c.execute("SELECT last_insert_rowid()").fetchone()[0]
            c.execute("UPDATE swing_orders SET status='FILLED', done_at=?, fill_px=?, lot_id=? WHERE id=?",
                      (ts, px, lot_id, o["id"]))
        event("FILL", f"{MODE} {kind} BOUGHT {o['qty']} @ {px} → lot #{lot_id}, target {tgt:.2f}", ts)

    def _fill_sell(self, o, px, ts, p):
        lot = db.row("SELECT * FROM swing_lots WHERE id=?", (o["lot_id"],))
        if lot and lot["open_qty"] > 0 and px >= lot["entry"]:
            try:
                why = json.loads(o["reason"] or "{}").get("why") or "SELL_WALL"
            except (TypeError, ValueError, AttributeError):
                why = "SELL_WALL"
            self._sell_lot(lot, min(o["qty"], lot["open_qty"]), px, ts, p, why)
        with db.tx() as c:
            c.execute("UPDATE swing_orders SET status='FILLED', done_at=?, fill_px=? WHERE id=?", (ts, px, o["id"]))

    def _sell_lot(self, lot, qty, px, ts, p, reason):
        if px < lot["entry"]:   # rule: never book a loss
            return
        ch = leg_charges(qty * px, "SELL", "DELIVERY", p["brokerage_per_order"])
        left = lot["open_qty"] - qty
        with db.tx() as c:
            c.execute("UPDATE swing_lots SET open_qty=?, sold_value=sold_value+?, charges=charges+?, closed_at=?, "
                      "exit_reason=? WHERE id=?", (left, qty * px, ch, ts if left == 0 else None, reason, lot["id"]))
        event("FILL", f"{MODE} {lot['kind']} SOLD {qty} of lot #{lot['id']} @ {px:.2f} ({reason}) "
                      f"profit ₹{qty * (px - lot['entry']):,.0f}", ts)

    def _expire_orders(self, now, ts):
        p = params()
        cutoff = (now - timedelta(seconds=p["sw_limit_life_sec"])).strftime("%Y-%m-%d %H:%M:%S")
        old = db.rows("SELECT id, side, qty, limit_px, kind FROM swing_orders WHERE status='OPEN' AND ts < ?", (cutoff,))
        for o in old:
            with db.tx() as c:
                c.execute("UPDATE swing_orders SET status='CANCELLED', done_at=? WHERE id=?", (ts, o["id"]))
        walls = [o for o in old if o["kind"] != "SCALP"]
        if walls:      # scalp cancels are routine – counted on the Orders tab, not logged
            event("CANCEL", f"{len(walls)} unfilled wall order(s) cancelled after {p['sw_limit_life_sec']}s", ts)

    def end_of_day(self):
        ts = self.now_fn().strftime("%Y-%m-%d %H:%M:%S")
        with db.tx() as c:
            n = c.execute("UPDATE swing_orders SET status='CANCELLED', done_at=? WHERE status='OPEN'", (ts,)).rowcount
        s = summary((get_state("heartbeat") or {}).get("ltp"))
        event("EOD", f"day end · {n} open orders cancelled · realised net ₹{s['realized_net']:,.0f} · "
                     f"open lots {s['open_lots']} ({s['open_qty']:,} sh) · unrealised ₹{s['unrealized']:,.0f}", ts)


# ------------------------------------------------------------------ service loop
def run():
    import broker
    import market_calendar as cal
    import market_data
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    bot = SwingBot()
    print(f"SBC swing bot started in {MODE} mode – it never sends orders to IIFL.")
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
                                    "market": "closed", "session_expired": False})
            time.sleep(30)
            continue
        if not in_session or bot.day != now.date():
            bot.warmup()
            in_session = True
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
            if fails in (1, 10, 100):
                event("ERROR", f"quote failed ({fails}x): {str(e)[:200]}")
        time.sleep(p["poll_sec"])


def main(argv=None):
    ap = argparse.ArgumentParser(description="SBC swing bot (PAPER)")
    ap.add_argument("cmd", choices=["run", "status"])
    a = ap.parse_args(argv)
    ensure_schema()
    if a.cmd == "run":
        run()
    else:
        hb = get_state("heartbeat") or {}
        print(json.dumps({"heartbeat": {k: hb.get(k) for k in ("ts", "ltp", "rsi", "block")},
                          "summary": summary(hb.get("ltp"))}, indent=1))


if __name__ == "__main__":
    sys.exit(main())
