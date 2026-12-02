"""SBC swing bot (PAPER) – driven with fake IIFL quotes. python -m unittest tests.test_swing_bot"""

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
