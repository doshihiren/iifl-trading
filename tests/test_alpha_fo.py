"""Derivatives / currency / pairs paper engines, driven by a synthetic but consistent market."""
import math
import random
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import alpha_fo as fo
import alpha_paper as a

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 12, 22, 10, 0, tzinfo=IST)


def rows():
    out = [{"instrumentId": "900", "instrumentType": "FUTIDX", "underlyingInstrumentSymbol": "NIFTY", "optionType": "XX",
            "expiry": "26-Jan-2027 23:59", "strikePrice": "", "lotSize": "65", "tickSize": "0.1", "tradingSymbol": "NIFTY27JANFUT"}]
    n = 1000
    for exp in ("29-Dec-2026", "05-Jan-2027"):
        for k in range(24000, 27001, 50):
            for t in ("CE", "PE"):
                n += 1
                out.append({"instrumentId": str(n), "instrumentType": "OPTIDX", "underlyingInstrumentSymbol": "NIFTY",
                            "optionType": t, "expiry": exp + " 23:59", "strikePrice": str(k), "lotSize": "65",
                            "tickSize": "0.05", "tradingSymbol": f"NIFTY{exp[:6]}{k}{t}"})
    cur = [{"instrumentId": "77", "instrumentType": "FUTCURR", "underlyingInstrumentSymbol": "USDINR", "optionType": "XX",
            "expiry": "27-Jan-2027 23:59", "strikePrice": "", "lotSize": "1", "tickSize": "0.0025",
            "tradingSymbol": "USDINR27JANFUT"}]
    return out, cur


FO_ROWS, CUR_ROWS = rows()


class Market:
    def __init__(self, F=25600.0, vol=.12, usd=93.20):
        self.F, self.vol, self.usd, self.vwap, self.open = F, vol, usd, F, F
        self.usd_vwap = usd

    def quotes(self, contracts, now, extra=()):
        q = {}
        metas = list(contracts.values()) + list(extra)
        for m in metas:
            if m["exchange"] == "NSECURR":
                px = self.usd
                q[m["iid"]] = dict(ltp=px, bid=px - .0025, ask=px + .0025, bid_qty=500, ask_qty=500, vwap=self.usd_vwap,
                                   open=px, volume=1, age=1)
            elif m.get("type") in ("CE", "PE"):
                T = fo.years_to(m["expiry"], now)
                mid = max(.05, fo.bs_price(self.F, m["strike"], T, self.vol, m["type"]))
                h = max(.05, round(mid * .004, 2))
                q[m["iid"]] = dict(ltp=mid, bid=round(mid - h, 2), ask=round(mid + h, 2), bid_qty=1300, ask_qty=1300,
                                   vwap=mid, open=mid, volume=1, age=1)
            else:
                q[m["iid"]] = dict(ltp=self.F, bid=self.F - .5, ask=self.F + .5, bid_qty=650, ask_qty=650,
                                   vwap=self.vwap, open=self.open, volume=1, age=1)
        return q


def eq(px, now, vol):
    return dict(ltp=px, volume=vol, best_bid=round(px - .05, 2), best_ask=round(px + .05, 2), best_bid_qty=20000,
                best_ask_qty=20000, quote_ts=now.timestamp())


class Base(unittest.TestCase):
    def setUp(self):
        self.s = a.seed()
        a.action(self.s, "start", {})
        self.m = Market()
        self.vol = 100000
        self.eqpx = {"HDFCBANK": 1800.0, "ICICIBANK": 1300.0, "AXISBANK": 1100.0, "SBIN": 800.0}

    def enable(self, *idx):
        a.action(self.s, "engines", {"enabled": [i in idx for i in range(7)]})

    def tick(self, now, eq_override=None):
        fwd = (self.s.get("fo") or {}).get("fwd")
        C = fo.select_contracts(FO_ROWS, CUR_ROWS, now.date(), fwd or self.m.F)
        held = [dict(lg) for p in self.s["positions"] if p.get("kind") == "FO" for lg in p["struct"]
                if lg["exchange"] != "NSEEQ"]
        Q = self.m.quotes(C, now, held)
        self.vol += 1000
        px = {**self.eqpx, **(eq_override or {})}
        eqq = {k: eq(v, now, self.vol) for k, v in px.items()}
        a.cycle(self.s, eqq, now, True, True, {"quotes": Q, "contracts": C})

    def run_until(self, start, seconds, step=20, fn=None):
        t = start
        while t <= start + timedelta(seconds=seconds):
            if fn:
                fn(t)
            self.tick(t)
            t += timedelta(seconds=step)
        return t

    def fo_pos(self):
        return [p for p in self.s["positions"] if p.get("kind") == "FO"]


class TestContracts(unittest.TestCase):
    def test_select(self):
        today = T0.date()
        c = fo.select_contracts(FO_ROWS, CUR_ROWS, today, None)
        self.assertEqual(set(c), {"FUT", "USD"})                 # first cycle learns the price
        c = fo.select_contracts(FO_ROWS, CUR_ROWS, today, 25612)
        self.assertEqual(c["CE+0"]["strike"], 25600)
        self.assertEqual(c["CE+200"]["strike"], 25800)
        self.assertEqual(c["PE-300"]["strike"], 25300)
        self.assertEqual(c["CE+0"]["expiry"], "29-Dec-2026")     # nearest expiry after today
        c2 = fo.select_contracts(FO_ROWS, CUR_ROWS, datetime(2026, 12, 29).date(), 25612)
        self.assertEqual(c2["CE+0"]["expiry"], "05-Jan-2027")    # never the expiry day itself

    def test_parse_real_iifl_reply(self):
        body = {"status": "Ok", "result": [{"ltp": 25680.2, "averageTradedPrice": 25640.25, "tradedVolume": 1930175,
                                            "open": 25600, "bestBidPrice": 25680.1, "bestBidQuantity": 65,
                                            "bestAskPrice": 25683, "bestAskQuantity": 65,
                                            "tickTimestamp": "23-Dec-2026 15:45:00"}]}
        now = datetime(2026, 12, 23, 15, 45, 30).timestamp()
        q = fo.parse(body, now)
        self.assertEqual((q["bid"], q["ask"], q["vwap"]), (25680.1, 25683.0, 25640.25))
        self.assertAlmostEqual(q["age"], 30, delta=1)
        dead = {"status": "Ok", "result": [{"ltp": 0, "bestBidPrice": 0, "bestAskPrice": 0,
                                            "tickTimestamp": "01-Jan-0001 00:00:00"}]}
        self.assertIsNone(fo.parse(dead, now))

    def test_greeks(self):
        T = 5 / 365
        p = fo.bs_price(25600, 25600, T, .12, "CE")
        self.assertAlmostEqual(fo.implied_vol(p, 25600, 25600, T, "CE"), .12, places=3)
        self.assertAlmostEqual(fo.delta(25600, 25600, T, .12, "CE"), .5, delta=.02)


class TestEngines(Base):
    def test_disabled_engines_never_trade(self):
        self.run_until(T0, 600, fn=lambda t: setattr(self.m, "F", self.m.F + 3))
        self.assertEqual(self.fo_pos(), [])

    def test_option_momentum_long_call_then_intraday_exit(self):
        self.enable(1)
        self.m.vwap = 25550
        self.run_until(T0, 300, fn=lambda t: setattr(self.m, "F", self.m.F + 5))
        p = self.fo_pos()[0]
        self.assertEqual(p["name"], "Option momentum")
        self.assertEqual([(lg["type"], lg["side"]) for lg in p["struct"]], [("CE", 1)])
        self.assertEqual(p["struct"][0]["units"] % 65, 0)
        end = T0.replace(hour=15, minute=10)
        self.m.F = p["struct"][0]["strike"]                       # flat-ish
        self.tick(end)
        self.assertEqual(self.fo_pos(), [])
        self.assertEqual(self.s["closed"][-1]["reason"], "Intraday exit 15:10")

    def test_iron_fly_on_quiet_day_takes_profit_as_premium_decays(self):
        self.enable(2)
        self.run_until(T0, 240)
        p = self.fo_pos()[0]
        self.assertEqual(p["variant"], "Hedged short straddle (iron fly)")
        sides = sorted((lg["type"], lg["strike"], lg["side"]) for lg in p["struct"])
        self.assertEqual(sides, [("CE", 25600, -1), ("CE", 25900, 1), ("PE", 25300, 1), ("PE", 25600, -1)])
        self.assertLessEqual(p["pnl"], 0)                         # starts at minus the bid/ask spread
        self.m.vol = .04                                          # premium collapses
        self.tick(T0 + timedelta(minutes=10))
        self.assertEqual(self.fo_pos(), [])
        c = self.s["closed"][-1]
        self.assertEqual(c["reason"], "Profit target")
        self.assertGreater(c["pnl"], 0)

    def test_iron_fly_stop(self):
        self.enable(2)
        self.run_until(T0, 240)
        self.m.F += 700                                           # big move through the wing
        self.tick(T0 + timedelta(minutes=10))
        self.assertEqual(self.s["closed"][-1]["reason"], "Stop loss")
        self.assertLess(self.s["closed"][-1]["pnl"], 0)

    def test_bear_put_spread(self):
        self.enable(4)
        self.m.vwap = 25700
        self.run_until(T0, 300, fn=lambda t: setattr(self.m, "F", self.m.F - 5))
        p = self.fo_pos()[0]
        self.assertEqual(p["variant"], "Bear put spread")
        k = sorted((lg["strike"], lg["side"]) for lg in p["struct"])
        self.assertEqual(k[1][0] - k[0][0], 200)
        self.assertEqual([s for _, s in k], [-1, 1])              # short the lower put, long the higher

    def test_protected_future_long_with_put(self):
        self.enable(0)
        self.m.vwap = 25550
        self.run_until(T0, 300, fn=lambda t: setattr(self.m, "F", self.m.F + 5))
        p = self.fo_pos()[0]
        self.assertEqual(sorted((lg["type"], lg["side"]) for lg in p["struct"]), [("PE", 1), ("XX", 1)])

    def test_gamma_scalping_hedges_with_futures(self):
        self.enable(3)
        self.tick(T0)
        self.tick(T0 + timedelta(seconds=20))
        p = self.fo_pos()[0]
        self.assertEqual(p["name"], "Gamma scalping")
        self.m.F += 300
        self.tick(T0 + timedelta(seconds=40))
        fut = [lg for lg in self.fo_pos()[0]["struct"] if lg["type"] == "XX"][0]
        self.assertEqual(fut["side"], -1)                         # sold futures against long delta
        self.assertGreater(fut["units"], 0)
        self.assertGreaterEqual(self.fo_pos()[0]["hedges"], 1)

    def test_currency_momentum(self):
        self.enable(5)
        self.m.usd_vwap = 93.10
        self.run_until(T0, 360, fn=lambda t: setattr(self.m, "usd", self.m.usd + .002))
        p = self.fo_pos()[0]
        self.assertEqual((p["sym"], p["struct"][0]["side"], p["struct"][0]["mult"]), ("USDINR", 1, 1000))

    def test_pairs_enter_on_divergence_and_exit_on_convergence(self):
        self.enable(6)
        rnd = random.Random(1)
        t = T0
        for _ in range(40):
            self.eqpx["HDFCBANK"] = 1800 * (1 + rnd.uniform(-.0004, .0004))
            self.tick(t)
            t += timedelta(seconds=20)
        self.assertEqual(self.fo_pos(), [])
        self.eqpx["HDFCBANK"] = 1800 * 1.004                       # rich vs ICICIBANK
        self.tick(t)
        p = self.fo_pos()[0]
        self.assertEqual(p["pair"], "HDFCBANK/ICICIBANK")
        self.assertEqual({lg["sym"]: lg["side"] for lg in p["struct"]}, {"HDFCBANK": -1, "ICICIBANK": 1})
        for _ in range(3):
            t += timedelta(seconds=20)
            self.eqpx["HDFCBANK"] = 1800.0
            self.tick(t)
        self.assertEqual(self.fo_pos(), [])
        self.assertIn(self.s["closed"][-1]["reason"], ("Pair converged", "Profit target"))
        self.assertGreater(self.s["closed"][-1]["pnl"], 0)

    def test_equity_engine_unaffected_and_position_cap_counts_equity_only(self):
        self.enable(2)
        self.run_until(T0, 240)
        self.assertEqual(len(self.fo_pos()), 1)
        self.assertEqual(len([p for p in self.s["positions"] if p.get("kind") != "FO"]), 0)

    def test_engines_action_validation(self):
        with self.assertRaises(ValueError):
            a.action(self.s, "engines", {"enabled": [True]})
        with self.assertRaises(ValueError):
            a.action(self.s, "engines", {"enabled": [1, 0, 0, 0, 0, 0, 0]})
        a.action(self.s, "engines", {"enabled": [True] * 7})            # old 7-engine pages still work
        self.assertEqual(self.s["enabled"], [True] * 7 + [False])
        a.action(self.s, "engines", {"enabled": [True] * 8})
        self.assertEqual(self.s["enabled"], [True] * 8)

    def test_no_entries_when_paused_or_after_1430(self):
        self.enable(2)
        a.action(self.s, "pause", {})
        self.run_until(T0, 240)
        self.assertEqual(self.fo_pos(), [])
        a.action(self.s, "start", {})
        self.run_until(T0.replace(hour=14, minute=35), 120)
        self.assertEqual(self.fo_pos(), [])

    def test_risk_halt_exits_fo_positions(self):
        self.enable(2)
        self.run_until(T0, 240)
        pid = self.fo_pos()[0]["id"]
        a.action(self.s, "exit", {"id": pid})
        self.tick(T0 + timedelta(minutes=6))
        self.assertEqual(self.fo_pos(), [])
        self.assertEqual(self.s["closed"][-1]["reason"], "Requested / risk exit")


if __name__ == "__main__":
    unittest.main()
