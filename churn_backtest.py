"""Churn backtest on real SBC 1-minute candles (sell held shares on a bounce, buy back on the dip).

Run on the server (reads candles already stored, fetches missing days from IIFL):
    venv/bin/python churn_backtest.py --days 30
    venv/bin/python churn_backtest.py --days 30 --qty 200 --levels 5 --top 15

Model (per day, same rules as swing_bot churn):
  * low = lowest price since the day's start or the last buy-back
  * SELL qty when price >= low * (1 + bounce%) and, if sells are open, >= highest open sell * (1 + step%)
  * BUY BACK each sell at sell * (1 - target%), or at sell * (1 + stop%), or everything at 15:10
  * no new sells after 14:45, at most `levels` open, at most float% of held shares out
Each 1-minute candle is walked open → low → high → close (or open → high → low → close for a
falling candle). Sells fill one tick below the trigger, stops one tick above. The order-book
"breakout" filter cannot be tested from candles, so the live bot will skip some of these sells.
Nothing here sends orders.
"""

import argparse
import itertools
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lab_backtest import leg_charges  # noqa: E402

TICK = 0.01


def _hhmm(ts):
    return ts[11:16]


def run_day(rows, P, held, brokerage=0.0):
    """rows: one day's candles in time order. Returns list of closed trades
    (sell_px, cover_px, qty, reason)."""
    legs, done = [], []
    low = None
    cap = int(held * P["float_pct"] / 100)

    def out():
        return sum(q for _, q, _, _ in legs)

    def cover(i, px, why):
        nonlocal low
        s, q, _, _ = legs.pop(i)
        done.append((s, px, q, why))
        low = px

    def up(a, b, hhmm):
        nonlocal low
        while True:
            can_sell = hhmm <= P["last_sell"] and len(legs) < P["levels"] and out() + P["qty"] <= cap
            thr = None
            if can_sell:
                thr = low * (1 + P["bounce"] / 100)
                if legs:
                    thr = max(thr, max(s for s, _, _, _ in legs) * (1 + P["step"] / 100))
                thr = max(thr, a)
                if thr > b + 1e-9:
                    thr = None
            stops = [(st, i) for i, (_, _, _, st) in enumerate(legs) if a - 1e-9 <= st <= b + 1e-9]
            nstop = min(stops) if stops else None
            if thr is None and nstop is None:
                return
            if nstop is not None and (thr is None or nstop[0] <= thr):
                cover(nstop[1], round(nstop[0] + TICK, 2), "STOP")
                continue
            px = round(thr - TICK, 2)
            legs.append((px, P["qty"], round(px * (1 - P["target"] / 100), 2), round(px * (1 + P["stop"] / 100), 2)))
            a = thr

    def down(a, b):
        nonlocal low
        hit = sorted(((t, i) for i, (_, _, t, _) in enumerate(legs) if b - 1e-9 <= t <= a + 1e-9), reverse=True)
        for t, i in hit:
            for j, leg in enumerate(legs):
                if leg[2] == t:
                    cover(j, t, "TARGET")
                    break
        low = min(low, b)

    for r in rows:
        hhmm = _hhmm(r["ts"])
        if hhmm < "09:20":
            low = r["low"] if low is None else min(low, r["low"])
            continue
        if low is None:
            low = r["open"]
        if hhmm >= P["cover"]:
            while legs:
                cover(0, round(r["open"] + TICK, 2), "EOD")
            continue
        o, h, l, c = r["open"], r["high"], r["low"], r["close"]
        path = [o, l, h, c] if c >= o else [o, h, l, c]
        for x, y in zip(path, path[1:]):
            if y > x:
                up(x, y, hhmm)
            elif y < x:
                down(x, y)
    if legs and rows:
        last = rows[-1]["close"]
        while legs:
            cover(0, round(last + TICK, 2), "EOD")
    return done


def score(trades, brokerage=0.0):
    gross = sum((s - c) * q for s, c, q, _ in trades)
    deliv = sum(leg_charges(s * q, "SELL", "DELIVERY", brokerage) + leg_charges(c * q, "BUY", "DELIVERY", brokerage)
                for s, c, q, _ in trades)
    intra = sum(leg_charges(s * q, "SELL", "INTRADAY", brokerage) + leg_charges(c * q, "BUY", "INTRADAY", brokerage)
                for s, c, q, _ in trades)
    return gross, gross - deliv, gross - intra


def load_days(days, instrument_id="6792", exchange="NSEEQ"):
    import candles
    import db
    db.init_db()
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=int(days * 1.6) + 7)
    rows = candles.load(instrument_id, start, end)
    have = {r["ts"][:10] for r in rows}
    want = candles.trading_days(start, end)
    missing = [d for d in want if d.isoformat() not in have]
    if missing:
        import networking
        networking.force_ipv6()
        print(f"fetching {len(missing)} missing day(s) from IIFL…", file=sys.stderr)
        for d in missing:
            try:
                candles.store(instrument_id, candles.iifl_fetch(instrument_id, exchange, d, d))
            except Exception as e:  # noqa: BLE001
                print(f"  {d}: {e}", file=sys.stderr)
        rows = candles.load(instrument_id, start, end)
    by_day = {}
    for r in rows:
        by_day.setdefault(r["ts"][:10], []).append(r)
    keep = sorted(by_day)[-days:]
    return {d: by_day[d] for d in keep}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--qty", type=int, default=100)
    ap.add_argument("--levels", type=int, default=5)
    ap.add_argument("--held", type=int, default=11853)
    ap.add_argument("--float-pct", type=float, default=25.0)
    ap.add_argument("--brokerage", type=float, default=0.0, help="₹ per order")
    ap.add_argument("--top", type=int, default=12)
    a = ap.parse_args(argv)
    data = load_days(a.days)
    if not data:
        print("No candles available – log in to IIFL on the dashboard and try again.")
        return 1
    days = sorted(data)
    print(f"{len(days)} trading days {days[0]} → {days[-1]} · {sum(len(v) for v in data.values()):,} candles · "
          f"qty {a.qty} · up to {a.levels} levels · float {a.float_pct}% of {a.held:,}\n")
    grid = itertools.product([0.3, 0.5, 0.8, 1.0], [0.3, 0.5, 0.8], [0.3, 0.5, 0.8, 1.0], [1.0, 2.0])
    results = []
    for bounce, step, target, stop in grid:
        P = {"bounce": bounce, "step": step, "target": target, "stop": stop, "qty": a.qty, "levels": a.levels,
             "float_pct": a.float_pct, "last_sell": "14:45", "cover": "15:10"}
        per_day, all_t = [], []
        for d in days:
            t = run_day(data[d], P, a.held)
            all_t += t
            per_day.append(score(t, a.brokerage)[1])
        g, nd, ni = score(all_t, a.brokerage)
        results.append({"P": P, "n": len(all_t), "wins": sum(1 for s, c, _, _ in all_t if s > c),
                        "stops": sum(1 for *_, w in all_t if w == "STOP"), "eod": sum(1 for *_, w in all_t if w == "EOD"),
                        "gross": g, "net_d": nd, "net_i": ni, "worst": min(per_day), "pos_days": sum(1 for x in per_day if x > 0)})
    results.sort(key=lambda r: r["net_d"], reverse=True)
    hdr = f"{'bounce':>6} {'step':>5} {'target':>6} {'stop':>5} | {'trades':>6} {'win%':>5} {'stops':>5} {'EOD':>4} | " \
          f"{'gross ₹':>9} {'net deliv ₹':>11} {'net intra ₹':>11} {'worst day':>9} {'+days':>6}"
    print(hdr)
    print("-" * len(hdr))
    for r in results[:a.top]:
        P = r["P"]
        print(f"{P['bounce']:>6} {P['step']:>5} {P['target']:>6} {P['stop']:>5} | {r['n']:>6} "
              f"{(100 * r['wins'] / r['n'] if r['n'] else 0):>5.0f} {r['stops']:>5} {r['eod']:>4} | "
              f"{r['gross']:>9,.0f} {r['net_d']:>11,.0f} {r['net_i']:>11,.0f} {r['worst']:>9,.0f} "
              f"{r['pos_days']:>3}/{len(days)}")
    cur = next(r for r in results if (r["P"]["bounce"], r["P"]["step"], r["P"]["target"], r["P"]["stop"]) == (0.5, 0.5, 0.5, 2.0))
    print(f"\ncurrent default (0.5/0.5/0.5/2.0): {cur['n']} trades, net (delivery charges) ₹{cur['net_d']:,.0f}, "
          f"net (intraday charges) ₹{cur['net_i']:,.0f}, rank {results.index(cur) + 1}/{len(results)}")
    print("net deliv = charges as two delivery trades (safe side); net intra = if IIFL treats the same-day "
          "sell + buy-back as intraday (check one contract note).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
