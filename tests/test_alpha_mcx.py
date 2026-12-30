"""MCX commodity momentum (paper)."""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import alpha_mcx as mx
import alpha_paper as a
import alpha_report

IST = ZoneInfo("Asia/Kolkata")
EVE = datetime(2026, 12, 30, 18, 0, tzinfo=IST)          # NSE closed, MCX open
ROWS = [
    {"instrumentId": "578779", "instrumentType": "FUTCOM", "underlyingInstrumentSymbol": "GOLDM", "lotSize": "100",
     "quantityUnit": "10 GRMS", "tickSize": "1.0000", "expiry": "05-Jan-2027 23:59", "tradingSymbol": "GOLDM05JAN27FUT"},
    {"instrumentId": "578000", "instrumentType": "FUTCOM", "underlyingInstrumentSymbol": "GOLDM", "lotSize": "100",
     "quantityUnit": "10 GRMS", "tickSize": "1.0000", "expiry": "31-Dec-2026 23:59", "tradingSymbol": "GOLDM31DEC26FUT"},
    {"instrumentId": "574843", "instrumentType": "FUTCOM", "underlyingInstrumentSymbol": "SILVERMIC", "lotSize": "1",
     "quantityUnit": "1 KGS", "tickSize": "1.0000", "expiry": "26-Feb-2027 23:59", "tradingSymbol": "SILVERMIC26FEB27FUT"},
    {"instrumentId": "590200", "instrumentType": "FUTCOM", "underlyingInstrumentSymbol": "NATGASMINI", "lotSize": "250",
     "quantityUnit": "1 mmBtu", "tickSize": "0.1000", "expiry": "27-Jan-2027 23:59", "tradingSymbol": "NATGASMINI27JAN27FUT"},
    {"instrumentId": "590149", "instrumentType": "OPTFUT", "underlyingInstrumentSymbol": "NATGASMINI", "lotSize": "250",
     "quantityUnit": "1 mmBtu", "tickSize": "0.05", "expiry": "21-Jan-2027 23:59", "tradingSymbol": "NATGASMINI21JAN27305CE"},
]


class Mkt:
    def __init__(self):
        self.px = {"578779": 122284.0, "574843": 147499.0, "590200": 300.0}
        self.vwap = dict(self.px)

    def quotes(self, C):
        out = {}
        for m in C.values():
            p = self.px[m["iid"]]
            out[m["iid"]] = dict(ltp=p, bid=p - m["tick"], ask=p + m["tick"], bid_qty=10, ask_qty=10,
                                 vwap=self.vwap[m["iid"]], open=p, volume=1, age=1)
        return out


class TestMcx(unittest.TestCase):
    def setUp(self):
        self.s = a.seed()
        a.action(self.s, "start", {})
        a.action(self.s, "engines", {"enabled": [False] * 7 + [True]})
        self.m = Mkt()

    def tick(self, now):
        C = mx.select(ROWS, now.date())
        a.cycle(self.s, {}, now, False)                        # NSE closed
        a.cycle_mcx(self.s, {"quotes": self.m.quotes(C), "contracts": C}, now)

    def run_until(self, start, sec, fn=None):
        t = start
        while t <= start + timedelta(seconds=sec):
            if fn:
                fn(t)
            self.tick(t)
            t += timedelta(seconds=20)
        return t

    def pos(self):
        return [p for p in self.s["positions"] if p.get("kind") == "MCX"]

    def test_contract_selection_and_multipliers(self):
        C = mx.select(ROWS, EVE.date())
        self.assertEqual(C["GOLDM"]["sym"], "GOLDM05JAN27FUT")          # 31-Dec expires in < 3 days → next
        self.assertEqual((C["GOLDM"]["mult"], C["SILVERMIC"]["mult"], C["NATGASMINI"]["mult"]), (10, 1, 250))
        self.assertEqual(C["NATGASMINI"]["sym"], "NATGASMINI27JAN27FUT")  # options on futures ignored

    def test_evening_gold_long_and_pnl_uses_multiplier(self):
        self.m.vwap["578779"] = 122000
        self.run_until(EVE, 360, fn=lambda t: self.m.px.__setitem__("578779", self.m.px["578779"] + 30))
        p = next(x for x in self.pos() if x["commodity"] == "GOLDM")
        self.assertEqual(self.s["worker_status"][:11], "MCX SESSION")
        lg = p["struct"][0]
        self.assertEqual((lg["side"], lg["mult"]), (1, 10))
        before = p["pnl"]
        self.m.px["578779"] += 100
        self.tick(EVE + timedelta(minutes=7))
        p = next(x for x in self.pos() if x["commodity"] == "GOLDM")
        self.assertAlmostEqual(p["pnl"] - before, 100 * 10 * lg["units"], delta=1)

    def test_short_natural_gas_and_flat_by_2300(self):
        self.m.vwap["590200"] = 305
        self.run_until(EVE, 360, fn=lambda t: self.m.px.__setitem__("590200", self.m.px["590200"] - .3))
        p = next(x for x in self.pos() if x["commodity"] == "NATGASMINI")
        self.assertEqual(p["struct"][0]["side"], -1)
        self.tick(EVE.replace(hour=23, minute=0))
        self.assertFalse(self.pos())
        self.assertTrue(self.s["closed"][-1]["reason"].startswith("MCX intraday exit"))

    def test_off_by_default_and_no_entries_after_2230(self):
        a.action(self.s, "engines", {"enabled": [False] * 8})
        self.run_until(EVE, 360, fn=lambda t: self.m.px.__setitem__("578779", self.m.px["578779"] + 30))
        self.assertFalse(self.pos())
        a.action(self.s, "engines", {"enabled": [False] * 7 + [True]})
        late = EVE.replace(hour=22, minute=35)
        self.run_until(late, 360, fn=lambda t: self.m.px.__setitem__("578779", self.m.px["578779"] + 30))
        self.assertFalse(self.pos())

    def test_report_and_charges(self):
        self.m.vwap["574843"] = 147000
        self.run_until(EVE, 360, fn=lambda t: self.m.px.__setitem__("574843", self.m.px["574843"] + 60))
        self.tick(EVE.replace(hour=23, minute=0))
        rep = alpha_report.build(self.s)
        st = next(r for r in rep["strategies"] if r["strategy"] == "Commodity momentum (MCX)")
        self.assertGreaterEqual(st["trades"], 1)
        self.assertGreater(st["charges"], 0)
        self.assertTrue(any(f["instrument"].startswith("SILVERMIC") for f in rep["fills"]))

    def test_session_hours(self):
        import market_calendar
        self.assertTrue(mx.session_open(EVE, lambda n: True))
        self.assertFalse(mx.session_open(EVE.replace(hour=23, minute=45), lambda n: True))
        self.assertFalse(mx.session_open(EVE.replace(hour=8, minute=30), lambda n: True))
        self.assertTrue(callable(market_calendar.is_trading_day))


if __name__ == "__main__":
    unittest.main()
