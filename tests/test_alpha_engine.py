import tempfile
import unittest
from pathlib import Path
import alpha_engine as engine


class AlphaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'isolated.db'
    def tearDown(self):
        self.temp.cleanup()
    def test_persist_and_exit(self):
        s = engine.access(self.path)
        self.assertEqual(s['equity'], 1248560)
        before = s['equity']
        engine.access(self.path, 'exit', {'id':1})
        s = engine.access(self.path)
        self.assertEqual(s['equity'], before)
        self.assertEqual(len(s['positions']), 2)
        self.assertEqual(len(s['closed']), 1)
    def test_exit_all_confirmation(self):
        with self.assertRaises(ValueError):
            engine.access(self.path, 'exit_all')
        s = engine.access(self.path, 'exit_all', {'confirm':'EXIT_DEMO'})
        self.assertEqual(s['positions'], [])
        self.assertFalse(s['running'])
    def test_live_blocked(self):
        with self.assertRaises(ValueError):
            engine.access(self.path, 'live', {'on':True})
    def test_invalid_settings_atomic(self):
        before = engine.access(self.path)
        with self.assertRaises(ValueError):
            engine.access(self.path, 'settings', {**engine.DEFAULTS, 'dd':float('nan')})
        self.assertEqual(engine.access(self.path)['revision'], before['revision'])
    def test_replay_and_target(self):
        engine.access(self.path, 'start')
        for i in range(3):
            s=engine.access(self.path,'step')
        self.assertTrue(s['closed'])
        self.assertIn('Target reached', [p['reason'] for p in s['closed']])
    def test_drawdown_exit(self):
        s=engine.access(self.path,'settings',{**engine.DEFAULTS,'dd':2})
        self.assertFalse(s['running'])
        self.assertFalse(s['positions'])
    def test_liquidity_rejects_zero(self):
        self.assertEqual(engine.liquidity({'ltp':100,'volume':0})['status'],'BLOCKED')
        self.assertEqual(engine.liquidity(dict(ltp=100,volume=10,best_bid=99,best_ask=101,best_bid_qty=10,best_ask_qty=10))['status'],'BLOCKED')
        self.assertEqual(engine.liquidity(dict(ltp=100,volume=10,best_bid=99.95,best_ask=100.05,best_bid_qty=10,best_ask_qty=10))['status'],'QUOTE CHECK PASSED')
    def test_reset_requires_confirmation(self):
        with self.assertRaises(ValueError):
            engine.access(self.path,'reset',{})
        self.assertEqual(engine.access(self.path,'reset',{'confirm':'RESET_DEMO'})['mode'],'DEMO')


if __name__ == '__main__':
    unittest.main()
