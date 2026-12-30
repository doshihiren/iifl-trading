"""LIVE execution for Option momentum, against a fake IIFL broker (no network)."""
import os
import tempfile
import unittest
from datetime import timedelta

import alpha_fo as fo
import alpha_live as lv
import alpha_paper as a
import alpha_report
import config
from tests.test_alpha_fo import CUR_ROWS, FO_ROWS, T0, Market, eq


class FakeBroker:
    def __init__(self):
        self.sent, self.book, self.cancelled, self.n = [], {}, [], 0
        self.reply = "ACCEPTED"

    def place_order(self, payload):
        o = payload[0]
        self.sent.append(o)
        if self.reply != "ACCEPTED":
            return {"outcome": self.reply, "message": "fake " + self.reply, "broker_order_id": None}
        self.n += 1
        bid = f"B{self.n}"
        self.book[bid] = {"broker_order_id": bid, "tag": o["orderTag"], "status": "OPEN", "filled_qty": 0,
                          "avg_price": None, "reject_reason": ""}
        return {"outcome": "ACCEPTED", "broker_order_id": bid, "message": "ok"}

    def fill(self, bid, qty, px, status="COMPLETE"):
        self.book[bid].update(filled_qty=qty, avg_price=px, status=status)

    def by_tag(self, part):
        return [k for k, v in self.book.items() if part in v["tag"]]

    def fill_open(self, px_of=lambda o: 100.0):
        """Fill every OPEN order completely at px_of(sent order)."""
        for k, v in self.book.items():
            if v["status"] == "OPEN":
                sent = next(o for o in self.sent if o["orderTag"] == v["tag"])
                self.fill(k, int(sent["quantity"]), px_of(sent))

    def order_book(self):
        return [dict(v) for v in self.book.values()]

    def cancel_order(self, bid):
        self.cancelled.append(bid)
        self.book[bid]["status"] = "CANCELLED"
        return 200, {}

    def check_session(self):
        return True


class LiveBase(unittest.TestCase):
    engine = 1

    def setUp(self):
        self.db = tempfile.mktemp(suffix=".sqlite3")
        self._cfg = (config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED)
        config.LIVE_TRADING = config.IIFL_TRADING_IP_AUTHORIZED = True
        self.m = Market()
        self.m.vwap = 25550
        self.vol = 100000
        self.br = FakeBroker()
        a.access(self.db, lambda s: (a.action(s, "start", {}),
                                     a.action(s, "engines", {"enabled": [i == self.engine for i in range(7)]})))

    def tearDown(self):
        config.LIVE_TRADING, config.IIFL_TRADING_IP_AUTHORIZED = self._cfg
        if os.path.exists(self.db):
            os.remove(self.db)

    def st(self):
        return a.access(self.db)

    def tick(self, now):
        s = self.st()
        C = fo.select_contracts(FO_ROWS, CUR_ROWS, now.date(), (s.get("fo") or {}).get("fwd") or self.m.F)
        held = [dict(lg) for p in s["positions"] if p.get("kind") == "FO" for lg in p["struct"]]
        Q = self.m.quotes(C, now, held)
        self.vol += 1000
        eqq = {k: eq(v, now, self.vol) for k, v in {"HDFCBANK": 1800.0, "ICICIBANK": 1300.0}.items()}
        a.access(self.db, lambda s: a.cycle(s, eqq, now, True, True, {"quotes": Q, "contracts": C}))
        lv.execute(self.db, broker=self.br, now=now)

    def arm(self, lots=1, test=True):
        if test:
            a.access(self.db, lambda s: lv.L(s).update(test={"ok": True, "at": "x", "detail": "fake"}))
        a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": self.engine, "confirm": "GO LIVE", "lots": lots,
                                                             "max_loss": 2000, "override": "I ACCEPT THE RISK"}))

    def momentum_entry(self, start=T0):
        t = start
        for _ in range(16):
            self.m.F += 5
            self.tick(t)
            t += timedelta(seconds=20)
            if self.br.sent:
                break
        return t

    def live(self):
        return lv.L(self.st())


class TestGates(LiveBase):
    def test_not_armed_sends_nothing(self):
        self.momentum_entry()
        self.assertTrue([p for p in self.st()["positions"] if p.get("kind") == "FO"])   # paper trade taken
        self.assertEqual(self.br.sent, [])

    def test_arm_requires_test_confirmation_and_override(self):
        with self.assertRaisesRegex(ValueError, "test order"):
            self.arm(test=False)
        a.access(self.db, lambda s: lv.L(s).update(test={"ok": True}))
        with self.assertRaisesRegex(ValueError, "GO LIVE"):
            a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": 1, "confirm": "yes"}))
        with self.assertRaisesRegex(ValueError, "ACCEPT THE RISK"):
            a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": 1, "confirm": "GO LIVE"}))
        with self.assertRaisesRegex(ValueError, "No live module"):
            a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": 2, "confirm": "GO LIVE"}))
        with self.assertRaisesRegex(ValueError, "No live module"):
            a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": 6, "confirm": "GO LIVE"}))
        with self.assertRaisesRegex(ValueError, "Lots"):
            a.access(self.db, lambda s: a.action(s, "live_arm", {"engine": 1, "confirm": "GO LIVE", "lots": 9,
                                                                 "override": "I ACCEPT THE RISK"}))

    def test_env_switches_off_means_not_sent(self):
        self.arm()
        config.LIVE_TRADING = False
        self.momentum_entry()
        self.assertEqual(self.br.sent, [])
        self.assertFalse(any(o["status"] == "WORKING" for o in self.live()["orders"]))


class TestFlow(LiveBase):
    def test_full_round_trip_uses_real_fill_prices(self):
        self.arm(lots=2)
        t = self.momentum_entry()
        o = self.br.sent[0]
        self.assertEqual((o["transactionType"], o["orderType"], o["product"], o["exchange"]), ("BUY", "LIMIT", "INTRADAY", "NSEFO"))
        self.assertEqual(int(o["quantity"]), 130)                 # 2 lots × 65, independent of paper size
        self.assertTrue(o["orderTag"].startswith("AL"))
        pos = self.live()["positions"][0]
        self.assertEqual(pos["state"], "ENTRY_PENDING")          # accepted ≠ executed
        self.br.fill("B1", 130, 171.10)
        self.tick(t + timedelta(seconds=20))
        pos = self.live()["positions"][0]
        self.assertEqual((pos["state"], pos["legs"][0]["qty"], pos["legs"][0]["entry"]), ("OPEN", 130, 171.10))
        # 15:10 – paper twin closes, live exit goes out
        end = T0.replace(hour=15, minute=10)
        self.tick(end)
        x = self.br.sent[-1]
        self.assertEqual((x["transactionType"], int(x["quantity"]), x["orderType"]), ("SELL", 130, "LIMIT"))
        self.br.fill("B2", 130, 180.00)
        self.tick(end + timedelta(seconds=20))
        c = self.live()["closed"][-1]
        self.assertEqual(c["state"], "CLOSED")
        self.assertEqual([(f["side"], f["qty"], f["px"]) for f in c["fills"]], [("BUY", 130, 171.1), ("SELL", 130, 180.0)])
        self.assertAlmostEqual(c["pnl"], 130 * (180 - 171.10), places=1)
        self.assertLess(c["net"], c["pnl"])
        self.assertAlmostEqual(self.live()["day_pnl"], c["net"], places=1)

    def test_tags_unique(self):
        self.arm()
        t = self.momentum_entry()
        self.br.fill("B1", 65, 170.0)
        self.tick(t + timedelta(seconds=20))
        self.tick(T0.replace(hour=15, minute=10))
        tags = [o["orderTag"] for o in self.br.sent]
        self.assertEqual(len(tags), len(set(tags)))

    def test_restart_never_resends(self):
        self.arm()
        self.momentum_entry()
        n = len(self.br.sent)
        # simulate a crash after SENDING was saved but before the reply was recorded
        a.access(self.db, lambda s: lv.L(s)["orders"][0].update(status="SENDING", broker_id=None))
        self.tick(T0 + timedelta(minutes=6))
        self.assertEqual(len(self.br.sent), n)                    # not sent again
        self.assertEqual(self.live()["orders"][0]["broker_id"], "B1")      # adopted from the order book by tag
        self.assertNotEqual(self.live()["orders"][0]["status"], "SENDING")

    def test_unfilled_entry_cancelled_then_no_position(self):
        self.arm()
        t = self.momentum_entry()
        self.tick(t + timedelta(seconds=45))                      # > 30 s, still OPEN at broker
        self.assertIn("B1", self.br.cancelled)
        self.tick(t + timedelta(seconds=65))
        self.assertEqual(self.live()["positions"][0]["state"], "FAILED")

    def test_partial_entry_then_cancel_keeps_filled_part(self):
        self.arm(lots=2)
        t = self.momentum_entry()
        self.br.fill("B1", 65, 170.0, status="OPEN")
        self.tick(t + timedelta(seconds=45))
        self.tick(t + timedelta(seconds=65))
        pos = self.live()["positions"][0]
        self.assertEqual((pos["state"], pos["legs"][0]["qty"]), ("OPEN", 65))

    def test_unknown_reply_not_in_book_halts(self):
        self.arm()
        self.br.reply = "UNKNOWN"
        t = self.momentum_entry()
        self.tick(t + timedelta(seconds=120))
        self.assertIn("not found at IIFL", self.live()["halt"])
        self.assertEqual(lv.entry_block(self.st(), 1)[:11], "live halted")

    def test_rejected_entry_fails_cleanly(self):
        self.arm()
        self.br.reply = "REJECTED"
        t = self.momentum_entry()
        self.tick(t + timedelta(seconds=20))
        self.assertEqual(self.live()["positions"][0]["state"], "FAILED")

    def test_stuck_exit_is_cancelled_and_resent(self):
        self.arm()
        t = self.momentum_entry()
        self.br.fill("B1", 65, 170.0)
        self.tick(t + timedelta(seconds=20))
        end = T0.replace(hour=15, minute=10)
        self.tick(end)
        self.tick(end + timedelta(seconds=30))                    # exit not filled within 20 s
        self.assertIn("B2", self.br.cancelled)
        self.tick(end + timedelta(seconds=50))
        self.assertIn("X0", self.br.sent[-1]["orderTag"])          # a new exit order …
        self.assertEqual(len([o for o in self.br.sent if "X0" in o["orderTag"]]), 2)   # … the second attempt
        self.br.fill("B3", 65, 168.0)
        self.tick(end + timedelta(seconds=70))
        self.assertEqual(self.live()["closed"][-1]["fills"][-1]["px"], 168.0)

    def test_daily_loss_limit_stops_new_entries(self):
        self.arm()
        a.access(self.db, lambda s: lv.L(s).update(day=T0.date().isoformat(), day_pnl=-2500))
        self.momentum_entry()
        self.assertEqual(self.br.sent, [])

    def test_exit_all_and_back_to_paper(self):
        self.arm()
        t = self.momentum_entry()
        self.br.fill("B1", 65, 170.0)
        self.tick(t + timedelta(seconds=20))
        a.access(self.db, lambda s: a.action(s, "live_exit_all", {"confirm": "EXIT_LIVE"}))
        self.tick(t + timedelta(seconds=40))
        self.assertEqual(self.br.sent[-1]["transactionType"], "SELL")
        self.assertFalse(any(self.live()["armed"].values()))

    def test_report_has_live_and_margin(self):
        self.arm()
        t = self.momentum_entry()
        self.br.fill("B1", 65, 170.0)
        self.tick(t + timedelta(seconds=20))
        rep = alpha_report.build(self.st())
        self.assertEqual(rep["live"]["positions"][0]["state"], "OPEN")
        om = next(r for r in rep["strategies"] if r["strategy"] == "Option momentum")
        self.assertGreater(om["open_margin"], 0)
        self.assertGreater(om["peak_margin"], 0)


class TestMargin(unittest.TestCase):
    def test_peak_margin_counts_overlap(self):
        d = T0
        spans = [(d, d + timedelta(hours=1), 100), (d + timedelta(minutes=30), d + timedelta(hours=2), 50),
                 (d + timedelta(hours=3), d + timedelta(hours=4), 120)]
        self.assertEqual(alpha_report.peak_margin(spans), 150)


if __name__ == "__main__":
    unittest.main()


class TestProtectedFuturesLive(LiveBase):
    engine = 0

    def test_option_first_then_future_and_future_exits_first(self):
        self.arm()
        t = self.momentum_entry()
        self.assertEqual(len(self.br.sent), 1)                     # only the protective put goes first
        first = self.br.sent[0]
        self.assertEqual(first["transactionType"], "BUY")
        self.assertTrue(first["orderTag"].startswith("AL") and "N1" in first["orderTag"])
        self.br.fill_open(lambda o: 150.0)
        self.tick(t + timedelta(seconds=20))
        fut = self.br.sent[-1]
        self.assertEqual((fut["transactionType"], int(fut["quantity"])), ("BUY", 65))  # long future after the put fills
        self.assertIn("N0", fut["orderTag"])
        self.br.fill_open(lambda o: 25640.0)
        self.tick(t + timedelta(seconds=40))
        pos = self.live()["positions"][0]
        self.assertEqual(pos["state"], "OPEN")
        self.assertEqual(sorted(lg["qty"] for lg in pos["legs"]), [65, 65])
        end = T0.replace(hour=15, minute=10)
        self.tick(end)
        x = [o for o in self.br.sent if "X" in o["orderTag"][3:]]
        self.assertEqual(len(x), 1)                                # future closed first …
        self.assertIn("X0", x[0]["orderTag"])
        self.assertEqual(x[0]["transactionType"], "SELL")
        self.br.fill_open(lambda o: 25700.0)
        self.tick(end + timedelta(seconds=20))
        x = [o for o in self.br.sent if "X" in o["orderTag"][3:]]
        self.assertEqual(len(x), 2)                                # … then the put
        self.br.fill_open(lambda o: 120.0)
        self.tick(end + timedelta(seconds=40))
        c = self.live()["closed"][-1]
        self.assertAlmostEqual(c["pnl"], 65 * (25700 - 25640) + 65 * (120 - 150), places=1)

    def test_future_not_filled_unwinds_protection(self):
        self.arm()
        t = self.momentum_entry()
        self.br.fill_open(lambda o: 150.0)
        self.tick(t + timedelta(seconds=20))                       # future sent
        self.tick(t + timedelta(seconds=60))                       # not filled in 30 s → cancelled
        self.tick(t + timedelta(seconds=80))
        last = self.br.sent[-1]
        self.assertEqual(last["transactionType"], "SELL")          # protective put sold again
        self.assertIn("X1", last["orderTag"])
        self.br.fill_open(lambda o: 149.0)
        self.tick(t + timedelta(seconds=100))
        self.assertEqual(self.live()["closed"][-1]["reason"], "futures leg not filled – unwinding protection")

    def test_protection_not_filled_means_no_future(self):
        self.arm()
        t = self.momentum_entry()
        self.tick(t + timedelta(seconds=45))
        self.tick(t + timedelta(seconds=65))
        self.assertEqual(len(self.br.sent), 1)                     # future never sent
        self.assertEqual(self.live()["positions"][0]["state"], "FAILED")


class TestGammaLive(LiveBase):
    engine = 3

    def test_straddle_then_live_hedge_follows_paper(self):
        self.arm(lots=2)                                           # same size as paper → 1 futures lot hedge
        self.tick(T0)
        self.tick(T0 + timedelta(seconds=20))
        sides = sorted(o["transactionType"] for o in self.br.sent)
        self.assertEqual(sides, ["BUY", "BUY"])                    # call + put together, no future yet
        self.br.fill_open(lambda o: 170.0)
        self.tick(T0 + timedelta(seconds=40))
        self.assertEqual(self.live()["positions"][0]["state"], "OPEN")
        self.m.F += 300                                            # paper sells futures to hedge
        self.tick(T0 + timedelta(seconds=60))
        h = self.br.sent[-1]
        self.assertIn("H", h["orderTag"][3:])
        self.assertEqual(h["transactionType"], "SELL")
        self.br.fill_open(lambda o: 25900.0)
        self.tick(T0 + timedelta(seconds=80))
        fut = [lg for lg in self.live()["positions"][0]["legs"] if lg["type"] == "XX"][0]
        self.assertEqual(fut["qty"], -65)
        end = T0.replace(hour=15, minute=10)                       # exit: future bought back first, then options
        self.tick(end)
        x = [o for o in self.br.sent if "X" in o["orderTag"][3:]]
        self.assertEqual([(o["transactionType"], o["orderTag"][3:5]) for o in x], [("BUY", "X2")])
        self.br.fill_open(lambda o: 25950.0)
        self.tick(end + timedelta(seconds=20))
        self.br.fill_open(lambda o: 200.0)
        self.tick(end + timedelta(seconds=40))
        c = self.live()["closed"][-1]
        self.assertAlmostEqual(c["pnl"], 2 * 130 * (200 - 170) + 65 * (25900 - 25950), places=1)

    def test_one_lot_live_hedges_only_at_a_full_futures_lot(self):
        self.arm(lots=1)
        self.tick(T0)
        self.tick(T0 + timedelta(seconds=20))
        self.br.fill_open(lambda o: 170.0)
        self.tick(T0 + timedelta(seconds=40))
        self.m.F += 300
        self.tick(T0 + timedelta(seconds=60))
        self.assertFalse([o for o in self.br.sent if "H" in o["orderTag"][3:]])

    def test_uneven_straddle_fill_unwinds(self):
        self.arm()
        self.tick(T0)
        self.tick(T0 + timedelta(seconds=20))
        ce = self.br.by_tag("N0")[0]
        self.br.fill(ce, 65, 170.0)                                # call fills, put does not
        self.tick(T0 + timedelta(seconds=60))
        self.tick(T0 + timedelta(seconds=80))
        self.assertEqual(self.br.sent[-1]["transactionType"], "SELL")
        self.assertIn("unevenly", self.live()["positions"][0]["reason"])


class TestLimits(LiveBase):
    def test_max_live_positions_across_strategies(self):
        st = a.seed()
        live = lv.L(st)
        live.update(test={"ok": True}, armed={"0": True, "1": True, "3": True}, env_ok=True)
        live["positions"] = [{"id": 1, "engine": 0, "state": "OPEN"}, {"id": 2, "engine": 3, "state": "OPEN"}]
        self.assertIn("already open", lv.entry_block(st, 1))
        self.assertIn("this strategy already", lv.entry_block(st, 0))
