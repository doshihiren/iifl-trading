"""Down-move trades (sell held shares first, buy back lower). python -m unittest tests.test_swing_reverse"""

import os
import sys
import unittest
from datetime import timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from tests.test_swing_bot import Clock, FakeIIFL, history  # noqa: E402  (sets the temp DB env first)

import db  # noqa: E402
import swing_bot as sb  # noqa: E402
import swing_rules as sr  # noqa: E402

RV = {"rv_enabled": 1, "rv_need_rsi_falling": 0, "rv_need_below_vwap": 1, "rv_gap_sec": 0,
      "sc_enabled": 0, "wh_enabled": 0, "live_sync_sec": 0, "instant_orders": 1, "smart_qty": 1}
SELL_BOOK = ([(79.00, 2000), (78.99, 2000)], [(79.01, 9000), (79.02, 9000)])    # ask-heavy 4.5x


class Base(unittest.TestCase):
    mode = "PAPER"

    def setUp(self):
        db.init_db()
        sb.ensure_schema()
        with db.tx() as c:
            for t in ("swing_lots", "swing_orders", "swing_events", "swing_state", "swing_reverse"):
                c.execute(f"DELETE FROM {t}")
        self.clk = Clock()
        self.iifl = FakeIIFL()
        self.extra()
        sb.set_state("params", dict(RV, **self.params_extra()))
        self.bot = sb.SwingBot(now_fn=self.clk, broker_api=self.iifl)
        self.bot.warmup(history_fn=lambda d0, d1: history(80.0))
        self.vol = 1_000_000
        # 2,000 held shares bought higher (underwater)
        with db.tx() as c:
            c.execute("INSERT INTO swing_lots(mode, qty, open_qty, entry, target, opened_at, kind) "
                      "VALUES(?,?,?,?,?,?,?)", (self.mode, 2000, 2000, 84.0, 84.84, "2026-11-29 10:00:00", "SCALP"))

    def extra(self):
        pass

    def tearDown(self):
        with db.tx() as c:
            c.execute("DELETE FROM swing_reverse")
        sb.set_state("params", {})

    def params_extra(self):
        return {}

    def q(self, ltp, bids, asks, vwap=80.0, step=1):
        self.vol += 500
        body = {"status": "Ok", "result": [{"ltp": ltp, "tradedVolume": self.vol, "averageTradedPrice": vwap,
                                            "close": 80.5}]}
        depth = {"result": [{"bids": [{"price": p, "quantity": q} for p, q in bids],
                             "asks": [{"price": p, "quantity": q} for p, q in asks]}]}
        self.bot.on_quote(body, depth)
        self.clk.step(step)

    def legs(self):
        return db.rows("SELECT * FROM swing_reverse ORDER BY id")


class TestPaperReverse(Base):
    def test_off_by_default_does_nothing(self):
        sb.set_state("params", {**RV, "rv_enabled": 0})
        self.q(79.0, *SELL_BOOK)
        self.assertEqual(self.legs(), [])

    def test_sells_held_shares_then_buys_back_lower(self):
        self.q(79.0, *SELL_BOOK)
        legs = self.legs()
        self.assertEqual(len(legs), 1)
        leg = legs[0]
        self.assertTrue(10 <= leg["qty"] <= 200)
        self.assertAlmostEqual(leg["sell_px"], 79.0)
        self.assertAlmostEqual(leg["target"], 78.36)        # 0.8% lower, rounded down to a tick
        lot = db.row("SELECT * FROM swing_lots")
        self.assertEqual(lot["open_qty"], 2000)             # lots untouched, never sold at a loss
        # price falls to the buy-back target
        self.q(78.3, [(78.29, 9000)], [(78.30, 9000), (78.31, 9000)])
        leg = self.legs()[0]
        self.assertEqual(leg["open_qty"], 0)
        self.assertEqual(leg["exit_reason"], "TARGET")
        s = sb.summary(78.3, "PAPER")
        self.assertAlmostEqual(s["reverse"]["gross"], round(leg["qty"] * (79.0 - 78.30), 2))
        self.assertGreater(s["realized_gross"], 0)

    def test_stop_buys_back_when_price_rises(self):
        self.q(79.0, *SELL_BOOK)
        self.q(79.6, [(79.55, 9000)], [(79.60, 9000)])      # +0.76% > 0.6% stop
        leg = self.legs()[0]
        self.assertEqual((leg["open_qty"], leg["exit_reason"]), (0, "STOP"))
        self.assertLess(sb.summary(79.6, "PAPER")["reverse"]["gross"], 0)

    def test_everything_bought_back_at_cover_time(self):
        self.q(79.0, *SELL_BOOK)
        self.clk.t = self.clk.t.replace(hour=15, minute=10)
        self.q(78.9, [(78.89, 5000)], [(78.90, 5000)])
        self.assertEqual(self.legs()[0]["exit_reason"], "EOD")

    def test_no_new_sell_first_after_last_sell_time(self):
        self.clk.t = self.clk.t.replace(hour=14, minute=50)
        self.q(79.0, *SELL_BOOK)
        self.assertEqual(self.legs(), [])
        self.assertIn("outside sell-first hours", self.bot.rv_note)

    def test_never_more_than_max_percent_of_held_shares(self):
        sb.set_state("params", {**RV, "rv_qty_min": 100, "rv_qty_max": 1500, "rv_max_lent_pct": 10, "rv_max_open": 50})
        for _ in range(10):
            self.q(79.0, [(79.00, 9000), (78.99, 9000)], [(79.01, 90000), (79.02, 90000)])
        self.assertLessEqual(sum(l["open_qty"] for l in self.legs()), 200)   # 10% of 2,000

    def test_needs_price_below_vwap(self):
        self.q(79.0, *SELL_BOOK, vwap=78.0)
        self.assertEqual(self.legs(), [])

    def test_no_held_shares_no_sell(self):
        with db.tx() as c:
            c.execute("DELETE FROM swing_lots")
        self.q(79.0, *SELL_BOOK)
        self.assertEqual(self.legs(), [])

    def test_leg_from_yesterday_bought_back_at_open(self):
        self.q(79.0, *SELL_BOOK)
        self.clk.t += timedelta(days=1)
        self.clk.t = self.clk.t.replace(hour=9, minute=16)
        self.bot.warmup(history_fn=lambda d0, d1: history(80.0))
        self.q(79.2, [(79.19, 5000)], [(79.20, 5000)])
        self.assertEqual(self.legs()[0]["exit_reason"], "EOD")


class TestRules(unittest.TestCase):
    def test_signal_and_qty(self):
        p = {**sr.DEFAULTS, "rv_enabled": 1}
        ok, why, ratio = sr.reverse_signal(p, [[79, 1000]], [[79.01, 5000]], 79, 80, 40, 45)
        self.assertTrue(ok, why)
        ok, why, _ = sr.reverse_signal(p, [[79, 1000]], [[79.01, 5000]], 79, 80, 46, 45)
        self.assertIn("RSI not falling", why)
        self.assertEqual(sr.reverse_qty(p, 2.0, [[79, 5000]], 79, 1000)[0], 10)
        self.assertEqual(sr.reverse_qty(p, 8.0, [[79, 5000]], 79, 1000)[0], 200)
        self.assertEqual(sr.reverse_qty(p, 8.0, [[79, 5000]], 79, 50)[0], 50)     # limited by free shares
        self.assertEqual(sr.reverse_qty(p, 8.0, [[79, 5000]], 79, 5)[0], 0)       # below min

    def test_validate(self):
        with self.assertRaises(ValueError):
            sb.validate_params({"rv_max_lent_pct": 80})
        with self.assertRaises(ValueError):
            sb.validate_params({"rv_cover_time": "14:00"})
        self.assertEqual(sb.validate_params({"rv_enabled": "1", "rv_live": "1"}), {"rv_enabled": 1, "rv_live": 1})


class TestLiveReverse(Base):
    mode = "LIVE"

    def extra(self):
        import config
        self._cfg = (config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED)
        config.LIVE_TRADING = config.IIFL_TRADING_IP_AUTHORIZED = True
        sb.set_state("live_mode", True)

    def params_extra(self):
        return {"live_max_capital": 1_000_000}

    def tearDown(self):
        import config
        config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED = self._cfg
        sb.set_state("live_mode", False)
        super().tearDown()

    def test_shadow_mode_sends_nothing(self):
        self.q(79.0, *SELL_BOOK)
        self.assertEqual([o for o in self.iifl.sent if o["orderType"] == "MARKET"], [])
        self.assertEqual(db.rows("SELECT * FROM swing_orders WHERE kind='RVSELL'"), [])
        self.assertEqual(len(db.rows("SELECT * FROM swing_events WHERE kind='RV_SHADOW'")), 1)

    def test_real_sell_first_then_buy_back_and_lot_sell_waits(self):
        sb.set_state("params", {**RV, "rv_live": 1, "live_max_capital": 1_000_000, "rv_max_lent_pct": 50})
        self.q(79.0, *SELL_BOOK)
        o = self.iifl.sent[0]
        self.assertEqual((o["transactionType"], o["orderType"], o["product"]), ("SELL", "MARKET", "DELIVERY"))
        qty = int(o["quantity"])
        self.iifl.fill("IIFL1", qty, 79.0)
        self.q(79.0, [(79.0, 3000)], [(79.01, 3000)])          # sync the fill (balanced book: no new sell)
        leg = self.legs()[0]
        self.assertEqual(leg["open_qty"], qty)
        # IIFL now holds fewer shares: that is expected, not a mismatch
        self.iifl.owned = 2000 - qty
        self.bot._last_recon = None
        self.q(79.0, [(79.0, 3000)], [(79.01, 3000)])
        self.assertFalse(sb.get_state("paused", False))
        # buy-back at target
        self.q(78.3, [(78.29, 9000)], [(78.30, 9000)])
        b = self.iifl.sent[-1]
        self.assertEqual((b["transactionType"], int(b["quantity"])), ("BUY", qty))
        self.iifl.fill(f"IIFL{self.iifl.n}", qty, 78.30)
        self.q(78.3, [(78.29, 3000)], [(78.30, 3000)])
        leg = self.legs()[0]
        self.assertEqual((leg["open_qty"], leg["exit_reason"]), (0, "TARGET"))
        self.assertEqual(db.row("SELECT open_qty FROM swing_lots")["open_qty"], 2000)

    def test_buy_back_ignores_live_capital_limit(self):
        sb.set_state("params", {**RV, "rv_live": 1, "live_max_capital": 1000})   # new buys would be blocked
        self.q(79.0, *SELL_BOOK)
        qty = int(self.iifl.sent[0]["quantity"])
        self.iifl.fill("IIFL1", qty, 79.0)
        self.q(79.0, [(79.0, 3000)], [(79.01, 3000)])
        self.q(79.6, [(79.55, 9000)], [(79.60, 9000)])          # stop
        self.assertEqual(self.iifl.sent[-1]["transactionType"], "BUY")

    def test_lot_target_waits_while_its_shares_are_sold_first(self):
        with db.tx() as c:
            c.execute("UPDATE swing_lots SET qty=100, open_qty=100, target=79.5")
        sb.set_state("params", {**RV, "rv_live": 1, "live_max_capital": 1_000_000, "rv_max_lent_pct": 50,
                                "rv_stop_pct": 2.0})
        self.q(79.0, *SELL_BOOK)
        qty = int(self.iifl.sent[0]["quantity"])
        self.iifl.fill("IIFL1", qty, 79.0)
        self.q(79.0, [(79.0, 3000)], [(79.01, 3000)])
        n = len(self.iifl.sent)
        self.q(79.6, [(79.55, 9000)], [(79.60, 9000)])          # lot target reached, but 50 of 100 are out
        self.assertFalse(any(s["transactionType"] == "SELL" for s in self.iifl.sent[n:]))
        self.assertIn("sold-first", self.bot.sell_note)


if __name__ == "__main__":
    unittest.main()


CH = {"rv_enabled": 0, "ch_enabled": 1, "ch_bounce_pct": 0.5, "ch_step_pct": 0.5, "ch_target_pct": 0.5,
      "ch_qty": 100, "ch_max_levels": 3, "sc_enabled": 0, "wh_enabled": 0, "live_sync_sec": 0,
      "resting_targets": 0}
FLAT = lambda px: ([(round(px - 0.01, 2), 5000)], [(px, 5000)])   # noqa: E731  balanced book, bid just below


class TestChurnPaper(Base):
    def setUp(self):
        super().setUp()
        sb.set_state("params", dict(CH))

    def churn(self):
        return [l for l in self.legs() if l["src"] == "CHURN"]

    def test_sells_on_bounce_buys_back_on_dip(self):
        self.q(78.00, *FLAT(78.00))                      # low 78.00
        self.q(78.30, *FLAT(78.30))                      # +0.38%: not yet
        self.assertEqual(self.churn(), [])
        self.q(78.40, *FLAT(78.40))                      # +0.51%: sell 100 @ bid 78.39
        leg = self.churn()[0]
        self.assertEqual((leg["qty"], leg["sell_px"], leg["target"]), (100, 78.39, 77.99))
        self.q(78.0, [(77.98, 5000)], [(77.99, 5000)])   # ask at target → bought back
        leg = self.churn()[0]
        self.assertEqual((leg["open_qty"], leg["exit_reason"]), (0, "TARGET"))
        self.assertAlmostEqual(self.bot.ch_low, 77.99)   # next bounce measured from the buy-back
        self.assertEqual(db.row("SELECT open_qty FROM swing_lots")["open_qty"], 2000)

    def test_ladder_sells_higher_only_and_caps_levels(self):
        self.q(78.00, *FLAT(78.00))
        for px in (78.40, 78.50, 78.80, 79.20, 79.60, 80.00):
            self.q(px, *FLAT(px))
        sells = sorted(l["sell_px"] for l in self.churn())
        self.assertEqual(len(sells), 3)                  # ch_max_levels
        self.assertEqual(sells, [78.39, 78.79, 79.19])   # 78.50 skipped: not 0.5% above 78.39

    def test_no_sell_into_breakout_book(self):
        self.q(78.00, *FLAT(78.00))
        self.q(78.40, [(78.39, 50000)], [(78.40, 5000)])   # buyers 10x
        self.assertEqual(self.churn(), [])
        self.assertIn("breakout", self.bot.ch_note)

    def test_float_cap(self):
        sb.set_state("params", {**CH, "ch_qty": 400, "ch_max_float_pct": 25, "ch_max_levels": 10})
        self.q(78.00, *FLAT(78.00))
        for px in (78.40, 78.80, 79.20, 79.60):
            self.q(px, [(round(px - 0.01, 2), 5000)], [(px, 5000)])
        self.assertEqual(sum(l["open_qty"] for l in self.churn()), 500)   # 25% of 2,000


class TestChurnShadowLive(Base):
    mode = "LIVE"
    def extra(self):
        import config
        self._cfg = (config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED)
        config.LIVE_TRADING = config.IIFL_TRADING_IP_AUTHORIZED = True
        sb.set_state("live_mode", True)

    def tearDown(self):
        import config
        config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED = self._cfg
        sb.set_state("live_mode", False)
        super().tearDown()

    def params_extra(self):
        return {**CH, "live_max_capital": 1_000_000}

    def setUp(self):
        super().setUp()
        sb.set_state("params", {**CH, "live_max_capital": 1_000_000})

    def test_log_only_is_scored_and_sends_nothing(self):
        self.q(78.00, *FLAT(78.00))
        self.q(78.40, *FLAT(78.40))
        self.q(78.0, [(77.98, 5000)], [(77.99, 5000)])
        self.assertEqual([o for o in self.iifl.sent if o["orderType"] == "MARKET"], [])
        s = sb.summary(77.99, "LIVE")["shadow"]["CHURN"]
        self.assertEqual((s["closed"], s["wins"]), (1, 1))
        self.assertAlmostEqual(s["gross"], 40.0)
        self.assertLess(s["net"], s["gross"])           # charges counted
        self.assertEqual(sb.summary(77.99, "LIVE")["sell_first"]["CHURN"]["closed"], 0)   # nothing real

    def test_live_churn_sends_real_orders(self):
        sb.set_state("params", {**CH, "ch_live": 1, "live_max_capital": 1_000_000})
        self.q(78.00, *FLAT(78.00))
        self.q(78.40, *FLAT(78.40))
        o = self.iifl.sent[-1]
        self.assertEqual((o["transactionType"], o["orderType"], int(o["quantity"])), ("SELL", "MARKET", 100))
        self.iifl.fill(f"IIFL{self.iifl.n}", 100, 78.39)
        self.q(78.40, *FLAT(78.40))
        leg = self.legs()[0]
        self.assertEqual((leg["mode"], leg["src"], leg["open_qty"]), ("LIVE", "CHURN", 100))


class TestChurnBacktest(unittest.TestCase):
    def test_choppy_day_wins_trending_day_stops(self):
        import math
        import churn_backtest as cb
        rows = []
        for i in range(360):
            m = 9 * 60 + 15 + i
            px = 79 + 0.6 * math.sin(i / 15)
            rows.append({"ts": f"2026-12-22 {m // 60:02d}:{m % 60:02d}", "open": round(px, 2), "high": round(px + .05, 2),
                         "low": round(px - .05, 2), "close": round(px + .01, 2)})
        P = {"bounce": 0.5, "step": 0.5, "target": 0.5, "stop": 2.0, "qty": 100, "levels": 5, "float_pct": 25,
             "last_sell": "14:45", "cover": "15:10"}
        t = cb.run_day(rows, P, 11853)
        self.assertTrue(t and not any(w == "STOP" for *_, w in t))
        self.assertGreater(cb.score(t)[1], 0)
        up = [dict(r, **{k: r[k] + i * 0.01 for k in ("open", "high", "low", "close")}) for i, r in enumerate(rows)]
        self.assertLess(cb.score(cb.run_day(up, P, 11853))[0], 0)
