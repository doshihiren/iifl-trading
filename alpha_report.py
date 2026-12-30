"""Awelion Alpha strategy report: which engine worked, every fill, and a go-live readiness check.

Pure functions over the paper ledger state. CLI (on the server):
    /root/iifl-alpha-runtime/venv/bin/python alpha_report.py
    /root/iifl-alpha-runtime/venv/bin/python alpha_report.py --brokerage 20 --fills
"""
import argparse
import json
import os
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
EQUITY = "Equity momentum"

# Approximate statutory charges (NSE, 2025-26 rates). Brokerage is per order and passed in separately.
RATES = {   # kind: (STT on sell, exchange txn, stamp on buy)
    "OPT": (.001, .0003503, .00003),
    "FUT": (.0002, .0000173, .00002),
    "CUR": (0.0, .0000035, .000001),
    "EQI": (.00025, .0000297, .00003),
    "COM": (.0001, .000021, .00002),          # MCX non-agri futures: CTT 0.01 % on sell
}
READY_RULES = {"min_trades": 15, "min_profit_factor": 1.3, "min_green_day_share": .5, "max_dd_pct": 1.0}


def _kind(f):
    if f.get("exchange") == "NSECURR":
        return "CUR"
    if f.get("exchange") == "MCXCOMM":
        return "COM"
    if f.get("exchange") == "NSEEQ" or f.get("type") == "EQ":
        return "EQI"
    return "FUT" if f.get("type") == "XX" else "OPT"


def fill_charges(f, brokerage):
    stt, txn, stamp = RATES[_kind(f)]
    value = f["qty"] * f["px"] * f.get("mult", 1)
    c = value * txn + value * 1e-6 + brokerage
    c += c * .18                                           # GST on brokerage + exchange + SEBI fees
    c += value * (stt if f["side"] == "SELL" else stamp)
    return c


def _ist(ts):
    try:
        return datetime.fromisoformat(ts).astimezone(IST)
    except (TypeError, ValueError):
        return None


def trades(state):
    """Closed trades normalised, newest last, each with its fills."""
    out = []
    for i, c in enumerate(state.get("closed", [])):
        fills = c.get("fills")
        if fills is None and c.get("kind") != "FO" and c.get("exit") is not None:
            fills = [{"ts": c.get("opened_at"), "sym": c["sym"], "side": "BUY", "qty": c["qty"], "px": c["entry"],
                      "exchange": "NSEEQ", "type": "EQ"},
                     {"ts": c.get("closed_at"), "sym": c["sym"], "side": "SELL", "qty": c["qty"], "px": c["exit"],
                      "exchange": "NSEEQ", "type": "EQ"}]
        o, cl = _ist(c.get("opened_at")), _ist(c.get("closed_at"))
        out.append({"n": i + 1, "id": c.get("id"), "strategy": c.get("name") or EQUITY, "variant": c.get("variant"),
                    "sym": c.get("sym"), "opened": o.strftime("%Y-%m-%d %H:%M") if o else "",
                    "closed": cl.strftime("%Y-%m-%d %H:%M") if cl else "", "day": cl.date().isoformat() if cl else "",
                    "hold_min": round((cl - o).total_seconds() / 60, 1) if o and cl else None,
                    "pnl": round(float(c.get("pnl") or 0), 2), "reason": c.get("reason"),
                    "legs": c.get("legs_closed") or c.get("legs"), "fills": fills or [], "leg_detail": c.get("leg_detail"),
                    "fills_known": fills is not None, "margin": float(c.get("margin") or 0),
                    "o_dt": o, "c_dt": cl})
    out.sort(key=lambda t: t["closed"])
    return out


def peak_margin(spans):
    """Highest margin in use at the same time. spans: [(start_dt, end_dt, margin)]."""
    ev = []
    for a, b, m in spans:
        if a and b and m:
            ev += [(a, 1, m), (b, 0, -m)]
    cur = peak = 0.0
    for _, _, m in sorted(ev, key=lambda e: (e[0], e[1])):
        cur += m
        peak = max(peak, cur)
    return round(peak, 2)


def _stats(ts, brokerage, capital, open_pos=(), now=None):
    n = len(ts)
    wins = [t["pnl"] for t in ts if t["pnl"] > 0]
    losses = [t["pnl"] for t in ts if t["pnl"] <= 0]
    charges = sum(t["charges"] for t in ts if t["charges"] is not None)
    unknown = sum(1 for t in ts if t["charges"] is None)
    gross = sum(t["pnl"] for t in ts)
    net = gross - charges
    curve, peak, dd = 0.0, 0.0, 0.0
    days = defaultdict(float)
    for t in ts:
        curve += t["net"]
        peak = max(peak, curve)
        dd = max(dd, peak - curve)
        days[t["day"]] += t["net"]
    holds = [t["hold_min"] for t in ts if t["hold_min"] is not None]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) else (float("inf") if wins else 0.0)
    margins = [t["margin"] for t in ts if t["margin"]]
    spans = [(t["o_dt"], t["c_dt"], t["margin"]) for t in ts] + \
        [(_ist(p.get("opened_at")), now, float(p.get("margin") or 0)) for p in open_pos]
    peak_m = peak_margin(spans)
    return {"trades": n, "wins": len(wins), "losses": len(losses), "win_rate": round(100 * len(wins) / n, 1) if n else 0,
            "gross": round(gross, 2), "charges": round(charges, 2), "charges_unknown": unknown, "net": round(net, 2),
            "avg_win": round(sum(wins) / len(wins), 2) if wins else 0, "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0,
            "profit_factor": round(pf, 2) if pf != float("inf") else None, "expectancy": round(net / n, 2) if n else 0,
            "best": max((t["pnl"] for t in ts), default=0), "worst": min((t["pnl"] for t in ts), default=0),
            "max_dd": round(dd, 2), "max_dd_pct": round(dd / capital * 100, 2) if capital else 0,
            "avg_hold_min": round(sum(holds) / len(holds), 1) if holds else None,
            "days": len(days), "green_days": sum(1 for v in days.values() if v > 0),
            "avg_margin": round(sum(margins) / len(margins), 2) if margins else 0, "peak_margin": peak_m,
            "return_on_margin": round(net / peak_m * 100, 1) if peak_m else None,
            "open_margin": round(sum(float(p.get("margin") or 0) for p in open_pos), 2),
            "by_day": {d: round(v, 2) for d, v in sorted(days.items())}}


def readiness(st):
    r = READY_RULES
    checks = [
        (st["trades"] >= r["min_trades"], f"{st['trades']} closed trades (need {r['min_trades']})"),
        (st["net"] > 0, f"net after est. charges ₹{st['net']:,.0f} (need > 0)"),
        ((st["profit_factor"] is None and st["wins"] > 0) or (st["profit_factor"] or 0) >= r["min_profit_factor"],
         f"profit factor {st['profit_factor'] if st['profit_factor'] is not None else '∞'} (need ≥ {r['min_profit_factor']})"),
        (st["days"] > 0 and st["green_days"] / st["days"] >= r["min_green_day_share"],
         f"{st['green_days']}/{st['days']} profitable days (need ≥ {int(r['min_green_day_share'] * 100)}%)"),
        (st["max_dd_pct"] <= r["max_dd_pct"], f"max drawdown {st['max_dd_pct']}% of capital (need ≤ {r['max_dd_pct']}%)"),
    ]
    passed = sum(1 for ok, _ in checks if ok)
    status = "READY" if passed == len(checks) else "PROMISING" if st["net"] > 0 and passed >= 3 else "NOT READY"
    return {"status": status, "passed": passed, "of": len(checks),
            "checks": [{"ok": ok, "text": text} for ok, text in checks]}


def build(state, brokerage=20.0):
    capital = float((state.get("settings") or {}).get("capital") or 1_000_000)
    ts = trades(state)
    for t in ts:
        t["charges"] = round(sum(fill_charges(f, brokerage) for f in t["fills"]), 2) if t["fills_known"] else None
        t["net"] = round(t["pnl"] - (t["charges"] or 0), 2)
    now = datetime.now(IST)
    groups = defaultdict(list)
    for t in ts:
        groups[t["strategy"]].append(t)
    open_pos = state.get("positions", [])
    names = [EQUITY] + [n for n in ("Protected futures", "Option momentum", "Long & hedged short straddle", "Gamma scalping",
                                    "Option spreads", "Currency trading", "Statistical arbitrage",
                                    "Commodity momentum (MCX)")]
    enabled = state.get("enabled") or []
    rows = []
    for idx, name in enumerate(names):
        mine = [p for p in open_pos if (p.get("name") or EQUITY) == name]
        st = _stats(groups.get(name, []), brokerage, capital, mine, now)
        st.update(strategy=name, engine=idx - 1, open=len(mine), open_pnl=round(sum(p.get("pnl", 0) for p in mine), 2),
                  enabled=True if idx == 0 else bool(enabled[idx - 1]) if idx - 1 < len(enabled) else False,
                  size=((state.get("settings") or {}).get("size") or {}).get("EQ" if idx == 0 else str(idx - 1), 1.0),
                  variants={v: _stats([t for t in groups.get(name, []) if t["variant"] == v], brokerage, capital)
                            for v in sorted({t["variant"] for t in groups.get(name, []) if t["variant"]})})
        st["readiness"] = readiness(st)
        rows.append(st)
    ranked = sorted([r for r in rows if r["trades"]], key=lambda r: r["net"], reverse=True)
    fills = []
    for t in ts:
        for f in t["fills"]:
            d = _ist(f.get("ts"))
            fills.append({"time": d.strftime("%Y-%m-%d %H:%M:%S") if d else "", "trade": t["n"], "strategy": t["strategy"],
                          "variant": t["variant"], "instrument": f["sym"], "side": f["side"], "qty": f["qty"],
                          "lots": f.get("lots"), "price": f["px"], "value": round(f["qty"] * f["px"] * f.get("mult", 1), 2),
                          "note": f.get("note", "")})
    fills.sort(key=lambda f: f["time"])
    total = _stats(ts, brokerage, capital, open_pos, now)
    for t in ts:
        t.pop("o_dt", None)
        t.pop("c_dt", None)
    lv = state.get("live") or {}
    live = {"armed": lv.get("armed", {}), "lots": lv.get("lots", {}), "max_loss_day": lv.get("max_loss_day"),
            "test": lv.get("test"), "halt": lv.get("halt"), "day_pnl": lv.get("day_pnl", 0), "env_ok": lv.get("env_ok"),
            "session": lv.get("session"), "funds": lv.get("funds"), "funds_at": lv.get("funds_at"),
            "positions": lv.get("positions", []), "closed": lv.get("closed", []), "orders": lv.get("orders", [])[-30:],
            "capable": {str(k): v for k, v in __import__("alpha_live").LIVE_CAPABLE.items()},
            "totals": {"trades": len(lv.get("closed", [])), "pnl": round(sum(c.get("pnl", 0) for c in lv.get("closed", [])), 2),
                       "net": round(sum(c.get("net", 0) for c in lv.get("closed", [])), 2)}}
    return {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "brokerage_per_order": brokerage,
            "capital": capital, "totals": total, "strategies": rows, "ranking": [r["strategy"] for r in ranked],
            "trades": ts, "fills": fills, "rules": READY_RULES, "live": live,
            "note": "Paper fills at real IIFL bid/ask. Charges are estimates (STT, exchange, SEBI, stamp, GST + brokerage per "
                    "order). Older derivatives trades closed before 30 Dec 2026 have no per-leg fills, so their charges are unknown. "
                    "Margin: option buys = premium paid (exact); spreads = net debit; iron fly = wing width − credit; "
                    "futures ≈ 12% of value; USDINR ≈ 3%; stock pairs ≈ 25% intraday; MCX gold ≈ 8%, silver ≈ 10%, natural gas ≈ 30% – estimates, IIFL's figure can differ."}


def text(rep):
    lines = [f"AWELION ALPHA – STRATEGY REPORT  (brokerage ₹{rep['brokerage_per_order']:.0f}/order, charges estimated)", ""]
    h = f"{'Strategy':<30}{'Trades':>7}{'Win%':>6}{'Gross ₹':>11}{'Charges':>9}{'Net ₹':>10}{'PF':>6}{'MaxDD ₹':>9}{'Days+':>7}" \
        f"{'Peak margin':>13}{'RoM%':>7}  Live check"
    lines += [h, "-" * len(h)]
    for r in rep["strategies"]:
        if not r["trades"] and not r["open"]:
            continue
        pf = "∞" if r["profit_factor"] is None and r["wins"] else f"{r['profit_factor'] or 0:.2f}"
        lines.append(f"{r['strategy']:<30}{r['trades']:>7}{r['win_rate']:>6.0f}{r['gross']:>11,.0f}{r['charges']:>9,.0f}"
                     f"{r['net']:>10,.0f}{pf:>6}{r['max_dd']:>9,.0f}{r['green_days']:>4}/{r['days']:<2}"
                     f"{r['peak_margin']:>13,.0f}{(r['return_on_margin'] if r['return_on_margin'] is not None else 0):>7.1f}"
                     f"  {r['readiness']['status']}"
                     + (f"  (+{r['charges_unknown']} w/o fills)" if r["charges_unknown"] else ""))
        for v, vs in r["variants"].items():
            lines.append(f"  └ {v:<26}{vs['trades']:>7}{vs['win_rate']:>6.0f}{vs['gross']:>11,.0f}{vs['charges']:>9,.0f}{vs['net']:>10,.0f}")
    t = rep["totals"]
    lines += ["-" * len(h), f"{'ALL':<30}{t['trades']:>7}{t['win_rate']:>6.0f}{t['gross']:>11,.0f}{t['charges']:>9,.0f}{t['net']:>10,.0f}"
              f"{'':>6}{t['max_dd']:>9,.0f}{t['green_days']:>4}/{t['days']:<2}{t['peak_margin']:>13,.0f}"
              f"{(t['return_on_margin'] or 0):>7.1f}", "Peak margin = most margin in use at the same time (estimated); "
              "RoM% = net profit ÷ peak margin.", ""]
    for r in rep["strategies"]:
        if r["trades"]:
            lines.append(f"{r['strategy']}: by day " + ", ".join(f"{d[5:]} {v:+,.0f}" for d, v in r["by_day"].items()))
            lines.append("   exits: " + ", ".join(f"{k} {v}" for k, v in sorted(_reasons(rep, r['strategy']).items(), key=lambda x: -x[1])))
    return "\n".join(lines)


def _reasons(rep, name):
    out = defaultdict(int)
    for t in rep["trades"]:
        if t["strategy"] == name:
            out[(t["reason"] or "?").split(";")[0][:28]] += 1
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.getenv("ALPHA_PAPER_DB", "/root/iifl-alpha-runtime/alpha-paper.sqlite3"))
    ap.add_argument("--brokerage", type=float, default=20.0)
    ap.add_argument("--fills", action="store_true", help="also print every fill")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    import alpha_paper
    rep = build(alpha_paper.access(a.db), a.brokerage)
    if a.json:
        print(json.dumps(rep, default=str))
        return 0
    print(text(rep))
    if a.fills:
        print("\nTime                Trade Strategy                      Instrument              Side    Qty      Price")
        for f in rep["fills"]:
            print(f"{f['time']:<20}{f['trade']:>5} {f['strategy'][:28]:<29} {f['instrument'][:22]:<23} {f['side']:<5}"
                  f"{f['qty']:>6} {f['price']:>10,.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
