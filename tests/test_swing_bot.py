"""SBC swing bot (PAPER) – driven with fake IIFL quotes. python -m unittest tests.test_swing_bot"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_TMP = tempfile.mkdtemp()
os.environ.update({"IIFL_ENV_FILE": os.path.join(_TMP, "none.env"), "BOT_DB_FILE": os.path.join(_TMP, "sw.db"),
                   "BOT_DATA_FILE": os.path.join(_TMP, "bots.json")})

import db  # noqa: E402
import swing_bot as sb  # noqa: E402
from swing_bot import IST  # noqa: E402

# The older tests below check the LIMIT-order / fixed-size path (still selectable in
# Settings). Instant MARKET orders + smart quantity are tested in TestInstantSmart.
sb.BOT_DEFAULTS["instant_orders"] = 0
sb.BOT_DEFAULTS["smart_qty"] = 0
sb.BOT_DEFAULTS["resting_targets"] = 1


def quote(ltp, vol, bids, asks):
    return {"status": "Ok", "result": [{"ltp": ltp, "volume": vol,
                                        "bids": [{"price": p, "quantity": q, "orders": 1} for p, q in bids],
                                        "asks": [{"price": p, "quantity": q, "orders": 1} for p, q in asks]}]}


def history(base=66.0):
    rows, t = [], datetime(2026, 11, 27, 9, 15)
    for i in range(300):
        c = base + (0.05 if i % 2 else -0.05)
        rows.append({"ts": (t + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M"), "open": c, "high": c, "low": c,
                     "close": c, "volume": 10000})
    return rows


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 30, 10, 0, 0, tzinfo=IST)

    def __call__(self):
        return self.t

    def step(self, s=3):
        self.t += timedelta(seconds=s)


class TestSwingBot(unittest.TestCase):
    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        self.clk = Clock()
        self.bot = sb.SwingBot(now_fn=self.clk)
        self.bot.warmup(history_fn=lambda d0, d1: history())
        self.vol = 1_000_000

    def feed(self, ltp, bids, asks, traded=3000, n=1):
        for _ in range(n):
            self.vol += traded
            self.bot.on_quote(quote(ltp, self.vol, bids, asks))
            self.clk.step()

    def events(self, kind):
        return db.rows("SELECT * FROM swing_events WHERE kind=?", (kind,))

    def test_warmup(self):
        self.assertEqual(self.bot.prev_close, 66.05)
        self.assertIsNotNone(self.bot.minutes.rsi())

    def test_buy_wall_buy_fill_target(self):
        wall = [(66.00, 250_000), (65.95, 5000)]
        asks = [(66.05, 8000), (66.10, 9000)]
        self.feed(66.05, wall, asks, n=3)               # 6 s – too young
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)
        self.feed(66.05, wall, asks, n=6)               # > 20 s and > 20k traded -> buy at best bid
        o = db.rows("SELECT * FROM swing_orders")
        self.assertEqual(len(o), 1)
        self.assertEqual((o[0]["side"], o[0]["limit_px"]), ("BUY", 66.00))
        self.assertIn(o[0]["qty"], (300, 700, 1500))
        self.feed(66.00, wall, asks)                     # trades AT our limit: 250k queue ahead -> not yet
        self.assertEqual(len(sb.open_lots()), 0)
        self.feed(65.99, wall, asks)                     # trades below our limit -> filled
        lots = sb.open_lots()
        self.assertEqual(len(lots), 1)
        self.assertAlmostEqual(lots[0]["target"], 66.99)  # +1.5%
        self.feed(67.00, [(66.95, 1000)], [(67.00, 1000)])
        self.assertEqual(len(sb.open_lots()), 0)
        s = sb.summary(67.0)
        self.assertGreater(s["realized_net"], 0)

    def test_pulled_wall_is_ignored(self):
        self.feed(66.05, [(66.00, 250_000)], [(66.05, 8000)], traded=100, n=3)
        self.feed(66.05, [(66.00, 5000)], [(66.05, 8000)], traded=100)
        self.assertEqual(len(self.events("WALL_PULLED")), 1)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)

    def test_unconfirmed_without_trades(self):
        self.feed(66.05, [(66.00, 250_000)], [(66.05, 8000)], traded=100, n=12)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)

    def test_pause_blocks_new_buys(self):
        sb.set_state("paused", True)
        self.feed(66.05, [(66.00, 250_000)], [(66.05, 8000)], n=10)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)
        self.assertIn("paused", sb.get_state("heartbeat")["block"])

    def test_floor_blocks(self):
        sb.set_state("params", {"sw_floor_price": 70.0})
        self.feed(66.05, [(66.00, 250_000)], [(66.05, 8000)], n=10)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)

    def test_unfilled_limit_cancelled(self):
        self.feed(66.05, [(66.00, 250_000)], [(66.05, 8000)], n=9)
        self.feed(66.10, [(66.05, 1000)], [(66.10, 8000)], n=9)    # price runs away, wall gone
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE status='CANCELLED'"), 1)
        self.assertEqual(len(sb.open_lots()), 0)

    def test_sell_wall_books_only_profitable_lots(self):
        now = "2026-11-30 09:30:00"
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at) VALUES('PAPER',1000,1000,64.0,65.0,?)", (now,))
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at) VALUES('PAPER',1000,1000,70.0,71.0,?)", (now,))
        sb.set_state("params", {"sw_target_pct": 5.0})
        # lot 1 target 65 already below price → it would sell at target; give it a far target
        with db.tx() as c:
            c.execute("UPDATE swing_lots SET target=70 WHERE entry=64.0")
            c.execute("UPDATE swing_lots SET target=75 WHERE entry=70.0")
        self.feed(66.0, [(65.95, 5000)], [(66.05, 250_000)], n=9)
        sells = db.rows("SELECT * FROM swing_orders WHERE side='SELL'")
        self.assertTrue(sells)
        lot70 = db.row("SELECT id FROM swing_lots WHERE entry=70.0")["id"]
        self.assertNotIn(lot70, [o["lot_id"] for o in sells])          # never sell a lot at a loss
        self.assertEqual(sum(o["qty"] for o in sells), 500)              # half of the in-profit lot

    def test_validate_params(self):
        with self.assertRaises(ValueError):
            sb.validate_params({"sw_qty_strong": 5000})
        with self.assertRaises(ValueError):
            sb.validate_params({"poll_sec": 0.5})
        self.assertEqual(sb.validate_params({"sw_floor_price": "61", "junk": 1}), {"sw_floor_price": 61.0})


class TestPage(unittest.TestCase):
    def test_state_pause_params(self):
        import app as webapp
        db.init_db()
        sb.ensure_schema()
        sb.set_state("live_mode", False)
        c = webapp.app.test_client()
        with c.session_transaction() as s:
            s["dashboard_authenticated"] = True
        self.assertEqual(c.get("/iifl/sbc-swing").status_code, 200)
        r = c.get("/iifl/api/sbc-swing/state").get_json()
        self.assertEqual(r["result"]["mode"], "PAPER")
        self.assertTrue(c.post("/iifl/api/sbc-swing/pause", json={"paused": True}).get_json()["result"]["paused"])
        self.assertEqual(c.post("/iifl/api/sbc-swing/params", json={"params": {"sw_qty_base": 50}}).status_code, 400)
        self.assertEqual(c.post("/iifl/api/sbc-swing/params", json={"params": {"sw_floor_price": 61}}).get_json()["result"]["sw_floor_price"], 61.0)
        self.assertEqual(c.post("/iifl/api/sbc-swing/reset", json={}).status_code, 400)
        self.assertEqual(webapp.app.test_client().get("/iifl/api/sbc-swing/state").status_code, 401)


if __name__ == "__main__":
    unittest.main()


class TestDepthParsing(unittest.TestCase):
    """IIFL reply shapes we may meet from /marketdata/marketdepth."""

    def test_shapes(self):
        import svie_data as sd
        shapes = [
            {"result": [{"bids": [{"price": 69.9, "quantity": 210000, "orders": 3}], "asks": [{"price": 69.95, "quantity": 500, "orders": 1}]}]},
            {"result": [{"depth": {"buy": [{"price": "69.90", "qty": "210000"}], "sell": [{"price": "69.95", "qty": "500"}]}}]},
            {"result": {"marketDepth": [{"price": 69.9, "quantity": 210000, "orders": 3, "transactionType": "BUY"},
                                        {"price": 69.95, "quantity": 500, "orders": 1, "transactionType": "SELL"}]}},
            {"result": [{"bidDepth": [{"bidPrice": 69.9, "bidQuantity": 210000}], "askDepth": [{"askPrice": 69.95, "askQuantity": 500}]}]},
        ]
        for body in shapes:
            b, a = sd.find_depth(body)
            self.assertEqual(b[0][:2], [69.9, 210000], body)
            self.assertEqual(a[0][:2], [69.95, 500], body)

    def test_marketdepth_payload_is_an_object(self):
        import market_data
        seen = {}
        old = market_data._post
        market_data._post = lambda path, payload, timeout=20: seen.update(path=path, payload=payload) or (200, {})
        try:
            market_data.market_depth(6792)
        finally:
            market_data._post = old
        self.assertEqual(seen["path"], "/v1/marketdata/marketdepth")
        self.assertEqual(seen["payload"], {"exchange": "NSEEQ", "instrumentId": "6792"})

    def test_real_quote_has_no_levels(self):
        import svie_data as sd
        q = {"status": "Ok", "result": [{"ltp": 69.91, "tradedVolume": 1381827, "close": 68.1, "bestBidPrice": 69.92,
                                         "bestBidQuantity": 105, "bestAskPrice": 69.97, "bestAskQuantity": 2081,
                                         "totalBidQuantity": 3145666, "totalAskQuantity": 593847}]}
        s = sd.parse_quote(q)
        self.assertEqual((s["ltp"], s["volume"], s["best_bid"], s["total_buy_qty"]), (69.91, 1381827, 69.92, 3145666))
        self.assertEqual(sd.find_depth(q), ([], []))

    def test_bot_uses_depth_body_and_prev_close_from_quote(self):
        db.init_db()
        sb.ensure_schema()
        clk = Clock()
        bot = sb.SwingBot(now_fn=clk)
        bot.warmup(history_fn=lambda d0, d1: [])
        q = {"status": "Ok", "result": [{"ltp": 69.91, "tradedVolume": 1000, "close": 68.1, "bestBidPrice": 69.92,
                                         "bestAskPrice": 69.97}]}
        d = {"result": [{"bids": [{"price": 69.9, "quantity": 210000}], "asks": [{"price": 69.95, "quantity": 500}]}]}
        bot.on_quote(q, d)
        hb = sb.get_state("heartbeat")
        self.assertEqual(hb["depth_levels"], 2)
        self.assertEqual(bot.prev_close, 68.1)
        self.assertEqual(hb["walls"]["BID"][0]["price"], 69.9)


class TestScalp(unittest.TestCase):
    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        self.clk = Clock()
        self.bot = sb.SwingBot(now_fn=self.clk)
        rising = history()
        rising[-1]["close"] = 66.5                     # last minute up -> RSI rising
        self.bot.warmup(history_fn=lambda d0, d1: rising)
        self.vol = 1_000_000

    def q(self, ltp, bids, asks, vwap=65.0, step=1):
        self.vol += 500
        body = {"status": "Ok", "result": [{"ltp": ltp, "tradedVolume": self.vol, "averageTradedPrice": vwap, "close": 66.0}]}
        depth = {"result": [{"bids": [{"price": p, "quantity": q} for p, q in bids],
                             "asks": [{"price": p, "quantity": q} for p, q in asks]}]}
        self.bot.on_quote(body, depth)
        self.clk.step(step)

    def test_scalp_buys_10_and_sells_at_one_percent(self):
        heavy_bid = [(66.50, 20000), (66.45, 15000)]
        thin_ask = [(66.55, 3000), (66.60, 2000)]
        self.q(66.55, heavy_bid, thin_ask)
        o = db.rows("SELECT * FROM swing_orders")
        self.assertEqual((o[0]["kind"], o[0]["qty"], o[0]["limit_px"]), ("SCALP", 10, 66.50))
        self.q(66.50, heavy_bid, thin_ask)               # at our bid, 20k queue ahead -> not filled
        self.assertEqual(len(sb.open_lots()), 0)
        self.q(66.49, heavy_bid, thin_ask)               # traded below -> filled
        lot = sb.open_lots()[0]
        self.assertEqual(lot["kind"], "SCALP")
        self.assertAlmostEqual(lot["target"], 67.17)      # +1% rounded up to the tick
        closed = "SELECT COUNT(*) FROM swing_lots WHERE kind='SCALP' AND open_qty=0"
        self.q(67.17, [(67.10, 100)], [(67.17, 100)])     # AT target: queue unknown -> wait
        self.assertEqual(db.scalar(closed), 0)
        self.q(67.18, [(67.10, 100)], [(67.18, 100)])     # above target -> sold
        self.assertGreaterEqual(db.scalar(closed), 1)
        self.assertGreater(sb.summary(66.84)["by_kind"]["SCALP"]["gross"], 0)

    def test_one_order_per_second_max_three_open(self):
        heavy_bid = [(66.50, 20000)]
        thin_ask = [(66.55, 3000)]
        for _ in range(10):
            self.q(66.55, heavy_bid, thin_ask, step=0.5)  # 2 quotes per second, never filled
        self.assertLessEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE status='OPEN'"), 3)

    def test_no_scalp_when_book_balanced_or_below_vwap(self):
        self.q(66.55, [(66.50, 5000)], [(66.55, 5000)])
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)], vwap=67.0)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)
        self.assertIn("VWAP", sb.get_state("heartbeat")["scalp"])

    def test_scalp_off(self):
        sb.set_state("params", {"sc_enabled": 0})
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)


class TestRealism(unittest.TestCase):
    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        self.clk = Clock()
        self.bot = sb.SwingBot(now_fn=self.clk)
        h = history()
        h[-1]["close"] = 66.5
        self.bot.warmup(history_fn=lambda d0, d1: h)

    def body(self, ltp, vol, tick=None):
        item = {"ltp": ltp, "tradedVolume": vol, "averageTradedPrice": 65.0, "close": 66.0}
        if tick:
            item["tickTimestamp"] = tick
        return {"status": "Ok", "result": [item]}

    def depth(self):
        return {"result": [{"bids": [{"price": 66.50, "quantity": 2000}], "asks": [{"price": 66.55, "quantity": 500}]}]}

    def test_queue_cleared_by_volume_fills_at_limit(self):
        self.bot.on_quote(self.body(66.55, 1_000_000), self.depth())       # scalp order, 2,000 queued ahead
        self.clk.step()
        self.bot.on_quote(self.body(66.50, 1_001_000), self.depth())       # 1,000 traded: not enough
        self.assertEqual(len(sb.open_lots()), 0)
        self.clk.step()
        self.bot.on_quote(self.body(66.50, 1_002_100), self.depth())       # 2,100 traded >= 2,000 + 10
        self.assertEqual(len(sb.open_lots()), 1)

    def test_stale_quote_not_traded(self):
        old = (self.clk.t - timedelta(minutes=5)).strftime("%d-%b-%Y %H:%M:%S")
        self.bot.on_quote(self.body(66.55, 1_000_000, tick=old), self.depth())
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 0)
        self.assertIn("old", sb.get_state("heartbeat")["block"])
        fresh = self.clk.t.strftime("%d-%b-%Y %H:%M:%S")
        self.bot.on_quote(self.body(66.55, 1_000_000, tick=fresh), self.depth())
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders"), 1)

    def test_new_day_resets_walls(self):
        self.bot.walls["BID"][66.0] = {"first": self.clk.t, "qty": 1, "vol0": 0, "confirmed": True, "last_fire": None}
        self.bot.warmup(history_fn=lambda d0, d1: history())
        self.assertEqual(self.bot.walls, {"BID": {}, "ASK": {}})


class TestDec2Rules(unittest.TestCase):
    """2 Dec 2026: scalp target 1%, RSI >= 80 sells in-profit lots, profit without charges."""

    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        self.clk = Clock()
        self.bot = sb.SwingBot(now_fn=self.clk)
        self.bot.warmup(history_fn=lambda d0, d1: history())
        ts = "2026-11-30 09:30:00"
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, charges, kind) "
                      "VALUES('PAPER',10,10,66.0,66.66,?,45.0,'SCALP')", (ts,))
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, charges, kind) "
                      "VALUES('PAPER',10,10,70.0,70.70,?,45.0,'SCALP')", (ts,))

    def test_rsi_80_sells_only_lots_in_profit(self):
        self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]          # straight up -> RSI 100
        body = {"status": "Ok", "result": [{"ltp": 66.4, "tradedVolume": 5000, "averageTradedPrice": 66.0}]}
        depth = {"result": [{"bids": [{"price": 66.4, "quantity": 500}], "asks": [{"price": 66.45, "quantity": 500}]}]}
        self.bot.on_quote(body, depth)                                           # order placed at best bid
        self.clk.step()
        self.bot.on_quote(body, depth)                                           # bid at our limit -> filled
        lots = {l["entry"]: l for l in db.rows("SELECT * FROM swing_lots")}
        self.assertEqual(lots[66.0]["open_qty"], 0)
        self.assertEqual(lots[66.0]["exit_reason"], "RSI_EXIT")
        self.assertEqual(lots[70.0]["open_qty"], 10)                             # below cost: kept

    def test_profit_without_charges_by_default(self):
        with db.tx() as c:
            c.execute("UPDATE swing_lots SET open_qty=0, sold_value=667.0 WHERE entry=66.0")
        s = sb.summary(70.0)
        self.assertEqual(s["realized_net"], 7.0)               # pure price profit
        self.assertEqual(s["est_charges"], 90.0)
        self.assertFalse(s["count_charges"])
        sb.set_state("params", {"count_charges": 1})
        self.assertEqual(sb.summary(70.0)["realized_net"], -83.0)

    def test_lots_are_not_closed_at_day_end(self):
        self.bot.end_of_day()
        self.assertEqual(len(sb.open_lots()), 2)


class FakeIIFL:
    """Stands in for broker.py in LIVE tests: records orders, fills them on request."""
    SessionExpired = RuntimeError

    def __init__(self):
        self.sent, self.cancelled, self.book, self.owned = [], [], {}, None
        self.n = 0

    def build_order(self, *, instrument_id, exchange, side, quantity, product, tag=None):
        return [{"instrumentId": str(instrument_id), "exchange": exchange, "transactionType": side,
                 "quantity": str(int(quantity)), "product": product, "orderType": "MARKET", "validity": "DAY",
                 "orderTag": tag}]

    def place_order(self, payload):
        self.n += 1
        oid = f"IIFL{self.n}"
        o = payload[0]
        self.sent.append(o)
        self.book[oid] = {"broker_order_id": oid, "tag": o["orderTag"], "status": "OPEN", "filled_qty": 0,
                          "avg_price": None, "quantity": int(o["quantity"]), "side": o["transactionType"],
                          "reject_reason": "", "raw_status": "open"}
        return {"outcome": "ACCEPTED", "broker_order_id": oid, "message": "ok"}

    def fill(self, oid, qty, price):
        r = self.book[oid]
        r["filled_qty"] = qty
        r["avg_price"] = price
        r["status"] = "COMPLETE" if qty >= r["quantity"] else "PARTIAL"

    def order_book(self):
        return [dict(r) for r in self.book.values()]

    def cancel_order(self, oid):
        self.cancelled.append(oid)
        self.book[oid]["status"] = "CANCELLED"
        return 200, {}

    def positions(self):
        return []

    def holdings(self):
        return []

    def broker_owned_quantity(self, *a):
        return self.owned if self.owned is not None else 10 ** 9


class TestLive(unittest.TestCase):
    def setUp(self):
        import config
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        self._cfg = (config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED)
        config.LIVE_TRADING = config.IIFL_TRADING_IP_AUTHORIZED = True
        sb.set_state("live_mode", True)
        sb.set_state("params", {"live_sync_sec": 0})    # sync the order book on every quote
        self.clk = Clock()
        self.iifl = FakeIIFL()
        self.bot = sb.SwingBot(now_fn=self.clk, broker_api=self.iifl)
        h = history()
        h[-1]["close"] = 66.5
        self.bot.warmup(history_fn=lambda d0, d1: h)
        self.vol = 1_000_000

    def tearDown(self):
        import config
        config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED = self._cfg
        sb.set_state("live_mode", False)
        sb.set_state("halted", False)

    def q(self, ltp, bids, asks, traded=500, step=1):
        self.vol += traded
        body = {"status": "Ok", "result": [{"ltp": ltp, "tradedVolume": self.vol, "averageTradedPrice": 65.0, "close": 66.0}]}
        depth = {"result": [{"bids": [{"price": p, "quantity": q} for p, q in bids],
                             "asks": [{"price": p, "quantity": q} for p, q in asks]}]}
        self.bot.on_quote(body, depth)
        self.clk.step(step)

    def test_gate_needs_all_three(self):
        import config
        self.assertEqual(sb.current_mode(), "LIVE")
        config.IIFL_TRADING_IP_AUTHORIZED = False
        self.assertEqual(sb.current_mode(), "PAPER")
        self.assertIn("IIFL_TRADING_IP_AUTHORIZED is false in .env", sb.live_gate())

    def test_scalp_sends_real_limit_order_then_target(self):
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        self.assertEqual(len(self.iifl.sent), 1)
        o = self.iifl.sent[0]
        self.assertEqual((o["transactionType"], o["orderType"], o["price"], o["quantity"], o["product"]),
                         ("BUY", "LIMIT", "66.50", "10", "DELIVERY"))
        self.assertTrue(o["orderTag"].startswith("SBC"))
        self.iifl.fill("IIFL1", 10, 66.50)
        self.q(66.50, [(66.50, 100)], [(66.55, 100)], step=3)   # sync -> lot; then a target sell is placed
        lot = sb.open_lots("LIVE")[0]
        self.assertEqual((lot["qty"], lot["entry"], lot["kind"]), (10, 66.5, "SCALP"))
        sells = [s for s in self.iifl.sent if s["transactionType"] == "SELL"]
        self.assertEqual(len(sells), 1)
        self.assertEqual((sells[0]["orderType"], sells[0]["price"], sells[0]["quantity"]), ("LIMIT", "67.17", "10"))
        sid = next(k for k, r in self.iifl.book.items() if r["side"] == "SELL")
        self.iifl.fill(sid, 10, 67.17)
        self.q(67.2, [(67.1, 100)], [(67.2, 100)], step=3)
        self.assertEqual(len(sb.open_lots("LIVE")), 0)
        self.assertEqual(db.row("SELECT exit_reason FROM swing_lots")["exit_reason"], "TARGET")
        self.assertAlmostEqual(sb.summary(67.2, "LIVE")["realized_net"], 6.7, places=2)

    def test_live_limits(self):
        sb.set_state("params", {"live_max_qty_per_order": 5, "live_max_capital": 340, "live_sync_sec": 0})
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        self.assertEqual(self.iifl.sent[0]["quantity"], "5")              # capped per order
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)], step=2)
        self.assertEqual(len(self.iifl.sent), 1)                         # ₹400 cap: 5 x 66.5 already used
        self.assertIn("live capital", sb.get_state("heartbeat")["block"])

    def test_unfilled_buy_cancelled_at_iifl(self):
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        for _ in range(25):
            self.q(66.60, [(66.55, 100)], [(66.60, 3000)])             # signal gone, price away
        self.assertIn("IIFL1", self.iifl.cancelled)
        self.assertEqual(db.row("SELECT status FROM swing_orders WHERE broker_order_id='IIFL1'")["status"], "CANCELLED")

    def test_mismatch_pauses_buys(self):
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',50,50,66.0,66.66,'2026-11-30 09:30:00','SCALP')")
        self.iifl.owned = 20
        self.q(66.55, [(66.50, 100)], [(66.55, 100)])
        self.assertTrue(sb.get_state("paused"))
        self.assertTrue(db.rows("SELECT * FROM swing_events WHERE kind='MISMATCH'"))

    def test_rsi_exit_cancels_target_then_sells_at_bid(self):
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.66,'2026-11-30 09:30:00','SCALP')")
        self.q(66.2, [(66.2, 100)], [(66.25, 100)])                    # target sell placed
        self.assertEqual(self.iifl.sent[-1]["price"], "66.66")
        self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]     # RSI 100
        self.q(66.4, [(66.4, 100)], [(66.45, 100)], step=3)             # cancel target
        self.assertIn("IIFL1", self.iifl.cancelled)
        self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]
        self.q(66.4, [(66.4, 100)], [(66.45, 100)], step=3)             # sync sees cancel -> sell at bid
        last = self.iifl.sent[-1]
        self.assertEqual((last["transactionType"], last["price"]), ("SELL", "66.40"))
        self.assertEqual(len(self.iifl.sent), 2)                       # no churn

    def test_never_sends_below_cost_and_halt_stops_everything(self):
        sb.set_state("halted", True)
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.66,'2026-11-30 09:30:00','SCALP')")
        self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        self.assertEqual(self.iifl.sent, [])

    def test_old_day_orders_expire_and_targets_return(self):
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.66,'2026-11-27 09:30:00','SCALP')")
            c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, status, lot_id, kind, broker_order_id) "
                      "VALUES('LIVE','2026-11-27 09:31:00','SELL',10,66.66,'OPEN',1,'SCALP','OLD1')")
        self.bot.warmup(history_fn=lambda d0, d1: history())
        self.assertEqual(db.row("SELECT status FROM swing_orders WHERE broker_order_id='OLD1'")["status"], "EXPIRED")
        self.q(66.2, [(66.2, 100)], [(66.25, 100)])
        self.assertEqual((self.iifl.sent[-1]["transactionType"], self.iifl.sent[-1]["price"]), ("SELL", "66.66"))


class TestWallTraded(unittest.TestCase):
    """7 Dec 2026: a 2 L bid wall that really trades -> one buy of 5 x scalp qty at that price."""

    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state"):
                c.execute(f"DELETE FROM {t}")
        sb.set_state("params", {"sc_enabled": 0})          # isolate the rule
        self.clk = Clock()
        self.bot = sb.SwingBot(now_fn=self.clk)
        self.bot.warmup(history_fn=lambda d0, d1: history())
        self.vol = 1_000_000

    def q(self, ltp, bid_qty, traded, rsi_high=False):
        self.vol += traded
        body = {"status": "Ok", "result": [{"ltp": ltp, "tradedVolume": self.vol, "close": 66.0}]}
        bids = [{"price": 66.00, "quantity": bid_qty}] if bid_qty else [{"price": 65.95, "quantity": 500}]
        depth = {"result": [{"bids": bids, "asks": [{"price": 66.05, "quantity": 800}]}]}
        if rsi_high:
            self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]
        self.bot.on_quote(body, depth)
        self.clk.step()

    def test_buys_50_once_when_2L_executes(self):
        self.q(66.05, 250_000, 0)
        self.q(66.00, 150_000, 100_000)          # 1 L executed at the level
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE kind='WALLHIT'"), 0)
        self.q(66.00, 40_000, 120_000, rsi_high=True)   # 2.1 L executed – RSI ignored
        o = db.rows("SELECT * FROM swing_orders WHERE kind='WALLHIT'")
        self.assertEqual(len(o), 1)
        self.assertEqual((o[0]["qty"], o[0]["limit_px"]), (50, 66.0))
        self.q(66.00, 10_000, 30_000)
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE kind='WALLHIT'"), 1)   # once per wall

    def test_wall_eaten_completely_counts(self):
        self.q(66.05, 210_000, 0)
        self.q(65.95, 0, 250_000)                # level gone, price traded through it
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE kind='WALLHIT'"), 1)

    def test_cancelled_wall_does_not_count(self):
        self.q(66.05, 250_000, 0)
        self.q(66.10, 0, 1_000)                  # vanished, price above, little volume
        self.assertEqual(db.scalar("SELECT COUNT(*) FROM swing_orders WHERE kind='WALLHIT'"), 0)

    def test_fixed_qty_setting(self):
        sb.set_state("params", {"sc_enabled": 0, "wh_qty": 200})
        self.q(66.05, 250_000, 0)
        self.q(66.00, 10_000, 250_000)
        self.assertEqual(db.row("SELECT qty FROM swing_orders WHERE kind='WALLHIT'")["qty"], 200)


class TestLivePage(unittest.TestCase):
    def test_go_live_needs_typed_word_and_cancel_all_halts(self):
        import app as webapp
        db.init_db()
        sb.ensure_schema()
        c = webapp.app.test_client()
        with c.session_transaction() as s:
            s["dashboard_authenticated"] = True
        self.assertEqual(c.post("/iifl/api/sbc-swing/live", json={"on": True}).status_code, 400)
        r = c.post("/iifl/api/sbc-swing/live", json={"on": True, "confirm": "LIVE"}).get_json()["result"]
        self.assertTrue(r["live_requested"])
        st = c.get("/iifl/api/sbc-swing/state").get_json()["result"]
        self.assertTrue(st["live_requested"])
        c.post("/iifl/api/sbc-swing/cancel-all", json={})
        self.assertTrue(sb.get_state("halted") and sb.get_state("paused") and sb.get_state("cancel_all"))
        c.post("/iifl/api/sbc-swing/resume", json={})
        self.assertFalse(sb.get_state("halted"))
        c.post("/iifl/api/sbc-swing/live", json={"on": False})
        self.assertFalse(sb.get_state("live_mode"))
        self.assertEqual(c.post("/iifl/api/sbc-swing/params", json={"params": {"live_max_capital": 99_000_000}}).status_code, 400)


class TestLiveRateLimits(TestLive):
    """8 Dec 2026: many lots re-placing targets must never block buys."""

    def test_target_sells_do_not_block_buys(self):
        with db.tx() as c:
            for i in range(40):
                c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                          "VALUES('LIVE',10,10,?,?,'2026-11-30 09:30:00','SCALP')", (66.0 + i * 0.01, 66.7 + i * 0.01))
        sb.set_state("params", {"live_sync_sec": 0, "live_max_capital": 1_000_000})
        for _ in range(15):
            self.q(66.55, [(66.50, 20000)], [(66.55, 3000)])
        buys = [o for o in self.iifl.sent if o["transactionType"] == "BUY"]
        sells = [o for o in self.iifl.sent if o["transactionType"] == "SELL"]
        self.assertGreaterEqual(len(buys), 3)            # scalps kept going (3 open max, 1/sec)
        self.assertGreater(len(sells), 20)               # targets placed from their own budget
        self.assertNotIn("limit", sb.get_state("heartbeat")["block"] or "")
        first = sells[0]
        self.assertEqual(first["price"], "66.70")        # nearest target first

    def test_per_second_cap(self):
        with db.tx() as c:
            for i in range(20):
                c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                          "VALUES('LIVE',10,10,66.0,66.7,'2026-11-30 09:30:00','SCALP')")
        self.q(66.2, [(66.2, 100)], [(66.25, 100)])
        self.assertEqual(len(self.iifl.sent), 5)         # 5 orders in this second, rest next second
        self.assertIn("waiting", sb.get_state("heartbeat")["sells"])

    def test_exit_intent_kept_when_rate_limited(self):
        sb.set_state("params", {"live_sync_sec": 0, "live_max_sell_orders_per_min": 1})
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.7,'2026-11-30 09:30:00','SCALP')")
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind, exit_intent) "
                      "VALUES('LIVE',10,10,66.0,66.7,'2026-11-30 09:30:00','SCALP',?)",
                      (json.dumps({"why": "RSI_EXIT", "price": 66.4, "qty": 10}),))
        self.q(66.4, [(66.4, 100)], [(66.45, 100)])
        self.assertEqual(self.iifl.sent[0]["price"], "66.40")       # the RSI exit goes first
        rows = db.rows("SELECT exit_intent FROM swing_lots ORDER BY id")
        self.assertIsNone(rows[1]["exit_intent"])                    # placed -> cleared
        self.assertEqual(len(self.iifl.sent), 1)                      # sell budget 1/min: the target waits
        self.q(66.4, [(66.4, 100)], [(66.45, 100)])
        self.assertEqual(len(self.iifl.sent), 1)


class TestInstantSmart(TestLive):
    """11 Dec 2026: buys go as MARKET orders; the bot picks the size between min and max."""

    # limit-order tests inherited from TestLive do not apply in instant mode
    test_scalp_sends_real_limit_order_then_target = None
    test_rsi_exit_cancels_target_then_sells_at_bid = None

    def setUp(self):
        super().setUp()
        sb.set_state("params", {"live_sync_sec": 0, "instant_orders": 1, "smart_qty": 1, "qty_min": 10,
                                "qty_max": 200, "live_max_qty_per_order": 500, "live_max_capital": 1_000_000})

    def test_live_scalp_is_market_order_sized_by_strength(self):
        self.q(66.52, [(66.50, 60000)], [(66.52, 5000), (66.53, 5000)])   # 6x book, at/below VWAP? (VWAP 65)
        o = self.iifl.sent[0]
        self.assertEqual((o["transactionType"], o["orderType"]), ("BUY", "MARKET"))
        self.assertNotIn("price", o)
        self.assertTrue(10 <= int(o["quantity"]) <= 200)

    def test_strong_signal_buys_more_than_weak(self):
        import swing_rules as r
        p = sb.params()
        weak = r.signal_strength(p, ratio=2.1, rsi=50, rsi_prev=51, vol_x=1, ltp=66.6, vwap=66.0)
        strong = r.signal_strength(p, ratio=9, rsi=55, rsi_prev=50, vol_x=3, ltp=66.0, vwap=66.0)
        self.assertLess(weak, 0.2)
        self.assertGreater(strong, 0.95)
        asks = [[66.5, 10000, 1]]
        self.assertEqual(r.smart_qty(p, weak, asks, 66.5)[0], 10 + round(190 * weak))
        self.assertEqual(r.smart_qty(p, strong, asks, 66.5)[0], 10 + round(190 * strong))
        self.assertGreaterEqual(r.signal_strength(p, ratio=0, rsi=None, rsi_prev=None, vol_x=0, ltp=67, vwap=66,
                                                  kind="WALLHIT"), 0.85)

    def test_never_takes_more_than_offered_near_price(self):
        import swing_rules as r
        p = sb.params()
        qty, note = r.smart_qty(p, 1.0, [[66.5, 40, 1], [67.5, 9000, 1]], 66.5)   # 2nd level is 1.5% away
        self.assertEqual(qty, 40)
        qty, note = r.smart_qty(p, 1.0, [[66.5, 5, 1]], 66.5)
        self.assertEqual(qty, 0)
        self.assertIn("below min", note)

    def test_max_shares_per_minute(self):
        sb.set_state("params", {**sb.get_state("params"), "max_qty_per_min": 25, "qty_min": 10, "qty_max": 10,
                                "sc_max_open_orders": 10})
        for _ in range(6):
            self.q(66.52, [(66.50, 60000)], [(66.52, 5000)])
        self.assertEqual(sum(int(o["quantity"]) for o in self.iifl.sent if o["transactionType"] == "BUY"), 25)
        self.assertIn("shares/min", sb.get_state("heartbeat")["block"])

    def test_wide_spread_blocks_instant_buy(self):
        self.q(66.52, [(66.50, 60000)], [(66.90, 5000)])
        self.assertEqual(self.iifl.sent, [])
        self.assertIn("spread", sb.get_state("heartbeat")["block"])

    def test_rsi_exit_is_market_sell_and_never_below_cost(self):
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.66,'2026-11-30 09:30:00','SCALP')")
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,67.0,67.67,'2026-11-30 09:30:00','SCALP')")
        sb.set_state("params", {**sb.get_state("params"), "sc_enabled": 0})
        self.q(66.3, [(66.3, 100)], [(66.35, 100)])                     # both targets rest at IIFL
        self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]     # RSI 100
        self.q(66.4, [(66.4, 100)], [(66.45, 100)])                     # cancel lot-1 target
        self.bot.minutes.closes = [60 + i * 0.1 for i in range(60)]
        self.q(66.4, [(66.4, 100)], [(66.45, 100)])
        mkt = [o for o in self.iifl.sent if o["orderType"] == "MARKET"]
        self.assertEqual(len(mkt), 1)
        self.assertEqual((mkt[0]["transactionType"], mkt[0]["quantity"]), ("SELL", "10"))
        lot2 = db.row("SELECT * FROM swing_lots WHERE entry=67.0")
        self.assertEqual(lot2["open_qty"], 10)                          # below cost: kept, target stays

    def test_paper_market_buy_fills_at_once(self):
        import config
        config.LIVE_TRADING = False                                    # -> PAPER
        self.q(66.52, [(66.50, 60000)], [(66.52, 5000)])
        lots = sb.open_lots("PAPER")
        self.assertEqual(len(lots), 1)
        self.assertAlmostEqual(lots[0]["entry"], 66.52)
        self.assertEqual(sb.active_orders("PAPER"), [])


class TestNoPendingTargets(TestLive):
    """11 Dec 2026: no target orders wait at IIFL; the bot sells at market when the bid reaches target."""
    test_scalp_sends_real_limit_order_then_target = None
    test_rsi_exit_cancels_target_then_sells_at_bid = None
    test_old_day_orders_expire_and_targets_return = None
    test_live_limits = None
    test_unfilled_buy_cancelled_at_iifl = None

    def setUp(self):
        super().setUp()
        sb.set_state("params", {"live_sync_sec": 0, "instant_orders": 1, "resting_targets": 0, "sc_enabled": 0})
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES('LIVE',10,10,66.0,66.66,'2026-11-30 09:30:00','SCALP')")

    def test_nothing_pending_until_target_then_market_sell(self):
        self.q(66.3, [(66.3, 500)], [(66.35, 500)])
        self.assertEqual(self.iifl.sent, [])                       # no pending target order
        self.q(66.66, [(66.66, 500)], [(66.7, 500)])
        o = self.iifl.sent[-1]
        self.assertEqual((o["transactionType"], o["orderType"], o["quantity"]), ("SELL", "MARKET", "10"))

    def test_old_resting_targets_are_cancelled(self):
        with db.tx() as c:
            c.execute("INSERT INTO swing_orders(mode, ts, side, qty, limit_px, reason, status, lot_id, kind, broker_order_id) "
                      "VALUES('LIVE','2026-11-30 09:59:00','SELL',10,66.66,?,'OPEN',"
                      "(SELECT MAX(id) FROM swing_lots),'SCALP','OLDT')", (json.dumps({"why": "TARGET"}),))
        self.iifl.book["OLDT"] = {"broker_order_id": "OLDT", "tag": None, "status": "OPEN", "filled_qty": 0,
                                  "avg_price": None, "quantity": 10, "side": "SELL", "reject_reason": "", "raw_status": "open"}
        self.q(66.3, [(66.3, 500)], [(66.35, 500)])
        self.assertIn("OLDT", self.iifl.cancelled)
