"""Strategy report, fill records, size multipliers."""
import unittest
from datetime import timedelta

import alpha_paper as a
import alpha_report as r
from tests.test_alpha_fo import T0, Base


class TestReport(Base):
    def test_fo_trade_records_every_fill_and_leg(self):
        self.enable(2)
        self.run_until(T0, 240)
        self.m.vol = .04
        self.tick(T0 + timedelta(minutes=10))
        c = self.s["closed"][-1]
        self.assertEqual([f["side"] for f in c["fills"]].count("SELL"), 4)   # 2 short entries + 2 long exits
        self.assertEqual(len(c["fills"]), 8)
        self.assertEqual(len(c["leg_detail"]), 4)
        self.assertAlmostEqual(sum(l["pnl"] for l in c["leg_detail"]), c["pnl"], places=0)
        rep = r.build(self.s, brokerage=20)
        st = next(x for x in rep["strategies"] if x["strategy"] == "Long & hedged short straddle")
        self.assertEqual((st["trades"], st["wins"]), (1, 1))
        self.assertGreater(st["charges"], 8 * 20)                           # 8 orders × ₹20 + statutory
        self.assertAlmostEqual(st["net"], st["gross"] - st["charges"], places=1)
        self.assertIn("Hedged short straddle (iron fly)", st["variants"])
        self.assertEqual(len(rep["fills"]), 8)
        self.assertEqual(rep["ranking"], ["Long & hedged short straddle"])

    def test_gamma_hedge_fill_recorded(self):
        self.enable(3)
        self.tick(T0)
        self.tick(T0 + timedelta(seconds=20))
        self.m.F += 300
        self.tick(T0 + timedelta(seconds=40))
        notes = [f["note"] for f in self.fo_pos()[0]["fills"]]
        self.assertIn("delta hedge", notes)

    def test_equity_trades_rebuilt_without_fills(self):
        s = a.seed()
        s["closed"] = [{"id": 1, "sym": "SBIN", "name": "Equity momentum", "qty": 100, "entry": 800.0, "exit": 808.0,
                        "pnl": 800.0, "reason": "Target", "opened_at": "2026-12-24T04:00:00+00:00",
                        "closed_at": "2026-12-24T04:30:00+00:00"}]
        rep = r.build(s, brokerage=0)
        t = rep["trades"][0]
        self.assertEqual([f["side"] for f in t["fills"]], ["BUY", "SELL"])
        self.assertEqual(t["hold_min"], 30.0)
        self.assertEqual(t["opened"], "2026-12-24 09:30")                   # shown in IST
        self.assertGreater(t["charges"], 0)                                 # STT etc. even at zero brokerage

    def test_readiness_rules(self):
        st = {"trades": 20, "net": 5000, "profit_factor": 1.8, "wins": 14, "days": 5, "green_days": 4, "max_dd_pct": .4}
        self.assertEqual(r.readiness(st)["status"], "READY")
        self.assertEqual(r.readiness({**st, "trades": 6})["status"], "PROMISING")
        self.assertEqual(r.readiness({**st, "net": -10, "profit_factor": .7})["status"], "NOT READY")
        self.assertIn("text", r.readiness(st)["checks"][0])

    def test_text_report(self):
        self.enable(2)
        self.run_until(T0, 240)
        self.m.vol = .04
        self.tick(T0 + timedelta(minutes=10))
        out = r.text(r.build(self.s))
        self.assertIn("Long & hedged short straddle", out)
        self.assertIn("by day", out)


class TestSizes(Base):
    def test_size_validation(self):
        with self.assertRaises(ValueError):
            a.action(self.s, "sizes", {"size": {"EQ": 9}})
        with self.assertRaises(ValueError):
            a.action(self.s, "sizes", {"size": {"X": 1}})
        a.action(self.s, "sizes", {"size": {"EQ": 2, "2": .5}})
        self.assertEqual(self.s["settings"]["size"], {"EQ": 2.0, "2": .5})
        settings = {k: self.s["settings"][k] for k in ("capital", "sessions", "dd", "loss", "profile", "overnight",
                                                       "dynamic", "trailing")}
        a.action(self.s, "settings", settings)
        self.assertEqual(self.s["settings"]["size"], {"EQ": 2.0, "2": .5})  # survives a settings save

    def lots_for(self, mult):
        self.setUp()
        a.action(self.s, "sizes", {"size": {"2": mult}})
        self.enable(2)
        self.run_until(T0, 240)
        return self.fo_pos()[0]["struct"][0]["units"] // 65

    def test_multiplier_scales_lots(self):
        base = self.lots_for(1.0)
        self.assertGreater(self.lots_for(2.0), base)
        self.assertLessEqual(self.lots_for(.5), base)


if __name__ == "__main__":
    unittest.main()
