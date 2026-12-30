import tempfile
import unittest
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
import alpha_paper as a

NOW=datetime(2026,12,22,10,0,tzinfo=ZoneInfo("Asia/Kolkata"))

def quote(px,vol,when=None,depth=10000):
    q=dict(ltp=px,volume=vol,best_bid=px-.02,best_ask=px+.02,best_bid_qty=depth,best_ask_qty=depth)
    if when:q["quote_ts"]=when.timestamp()
    return q

class Paper(unittest.TestCase):
    def setUp(self):
        self.s=a.seed()
    def ticks(self):
        a.action(self.s,"start",{})
        for i in range(4):
            t=NOW+timedelta(seconds=20*i)
            a.cycle(self.s,{"RELIANCE":quote(100+i*.05,10000+i*500,t)},t,True)
        self.assertEqual(len(self.s["positions"]),1)
        return self.s["positions"][0]
    def test_no_fictional_trades(self):
        self.assertEqual(a.snapshot(self.s)["equity"],1000000)
        self.assertFalse(self.s["positions"])
        self.assertFalse(self.s["closed"])
    def test_entry_target(self):
        p=self.ticks()
        t=NOW+timedelta(seconds=80)
        a.cycle(self.s,{"RELIANCE":quote(p["target_px"]+.1,13000,t)},t,True)
        self.assertFalse(self.s["positions"])
        self.assertGreater(self.s["closed"][0]["pnl"],0)
    def test_pause_and_request_exit(self):
        p=self.ticks()
        a.action(self.s,"exit_all",{"confirm":"EXIT_PAPER"})
        t=NOW+timedelta(seconds=80)
        a.cycle(self.s,{"RELIANCE":quote(p["entry"]-.15,13000,t)},t,True)
        self.assertFalse(self.s["running"])
        self.assertFalse(self.s["positions"])
        self.assertLess(self.s["closed"][0]["pnl"],0)
    def test_stale_quote_blocked(self):
        q=quote(100,1000,NOW-timedelta(seconds=600))
        self.assertFalse(a.valid_quote(q,[],NOW)[0])
    def test_low_depth_and_volume(self):
        self.assertFalse(a.valid_quote(quote(100,0,NOW),[],NOW)[0])
        self.assertFalse(a.valid_quote(quote(100,1000,NOW,0),[],NOW)[0])
    def test_fallback_requires_advancing_volume(self):
        q=quote(100,1000)
        self.assertFalse(a.valid_quote(q,[],NOW)[0])
        self.assertTrue(a.valid_quote(q,[{"volume":900}],NOW)[0])
    def test_market_closed(self):
        a.action(self.s,"start",{})
        a.cycle(self.s,{},NOW,False)
        self.assertEqual(self.s["worker_status"],"MARKET CLOSED — waiting")
        self.assertFalse(self.s["positions"])
    def test_no_live_and_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"paper.sqlite3"
            a.access(p,lambda s:a.action(s,"start",{}))
            self.assertTrue(a.access(p)["running"])
            with self.assertRaises(ValueError):
                a.access(p,lambda s:a.action(s,"live",{}))
    def test_partial_exit(self):
        p=self.ticks()
        old=p["qty"]
        a.action(self.s,"exit",{"id":p["id"]})
        t=NOW+timedelta(seconds=80)
        a.cycle(self.s,{"RELIANCE":quote(p["entry"],13000,t,depth=1)},t,True)
        self.assertEqual(p["qty"],old-1)
        self.assertEqual(self.s["closed"][0]["qty"],1)
        self.assertIn(p["id"],self.s["exit_requested"])

if __name__=="__main__":unittest.main()
