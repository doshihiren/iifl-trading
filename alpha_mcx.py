"""Awelion Alpha – MCX commodity momentum (gold, silver, natural gas). PAPER only. No broker order calls.

Trades the nearest liquid futures of GOLDM (Gold Mini, 100 g), SILVERMIC (Silver Micro, 1 kg) and NATGASMINI
(Natural Gas Mini, 250 mmBtu) on IIFL exchange MCXCOMM. Momentum over 5 minutes on the right side of the
day's average price → long or short futures; stop-loss, target and trailing profit; flat by 23:00 (no
overnight). Each leg fills at the real best bid/ask; profit per ₹1 move = lot size ÷ quoted unit
(GOLDM 100 g ÷ 10 g = 10; SILVERMIC 1; NATGASMINI 250).
"""
import re
from datetime import datetime

import alpha_fo as fo

ENGINE = 7
NAME = "Commodity momentum (MCX)"
EXCHANGE = "MCXCOMM"
COMMOD = {   # 5-min move needed, stop as % of price, margin as % of value (estimate), max lots
    "GOLDM": {"label": "Gold", "need": .0010, "stop": .0025, "margin": .08, "cap": 2},
    "SILVERMIC": {"label": "Silver", "need": .0015, "stop": .0040, "margin": .10, "cap": 8},
    "NATGASMINI": {"label": "Natural gas", "need": .0030, "stop": .0080, "margin": .30, "cap": 6},
}
MAX_OPEN = 2
MAX_PER_DAY = 3
HOURS = ("09:00", "23:30")            # MCX session the worker watches
ENTRY = ("09:30", "22:30")
FLAT_BY = "23:00"
ROLL_DAYS = 3                         # use the next contract when the nearest expires within this many days


def session_open(now, is_trading_day):
    return is_trading_day(now) and HOURS[0] <= now.strftime("%H:%M") < HOURS[1]


def multiplier(r):
    """Profit per ₹1 price move per lot: lotSize ÷ quantity in the quote unit ('10 GRMS' → 10)."""
    m = re.match(r"\s*([\d.]+)", str(r.get("quantityUnit") or "1"))
    unit = float(m.group(1)) if m else 1.0
    return float(r.get("lotSize") or 1) / (unit or 1.0)


def select(rows, today):
    out = {}
    for sym in COMMOD:
        futs = [r for r in rows if str(r.get("underlyingInstrumentSymbol", "")).upper() == sym
                and r.get("instrumentType") == "FUTCOM" and fo._expiry(r)]
        futs = sorted((r for r in futs if (fo._expiry(r) - today).days >= ROLL_DAYS), key=fo._expiry) or \
            sorted((r for r in futs if fo._expiry(r) >= today), key=fo._expiry)
        if futs:
            r = futs[0]
            out[sym] = {"iid": str(r["instrumentId"]), "exchange": EXCHANGE, "sym": r.get("tradingSymbol"),
                        "strike": None, "type": "XX", "expiry": str(r.get("expiry", ""))[:11], "lot": 1,
                        "tick": float(r.get("tickSize") or 1), "mult": multiplier(r), "commodity": sym}
    return out


def new_state():
    return {"day": None, "samples": {}, "entries": {}, "notes": {}, "contracts": {}, "status": None}


def cycle(s, ctx):
    """ctx: now, t, quotes {iid: q}, contracts {SYM: meta}, stamp, can_enter, event, new_id, equity, free,
    profile, size_factor."""
    m = s.setdefault("mcx", new_state())
    s.setdefault("fo", fo.new_state())
    now, t, Q, C = ctx["now"], ctx["t"], ctx["quotes"], ctx["contracts"]
    day = now.date().isoformat()
    if m["day"] != day:
        m.update(day=day, samples={}, entries={})
    m["contracts"] = {k: v["sym"] for k, v in C.items()}
    ts = now.timestamp()
    for sym, meta in C.items():
        q = Q.get(meta["iid"])
        if q:
            m["samples"][sym] = (m["samples"].get(sym, []) + [(ts, q["ltp"], q["vwap"])])[-60:]
    ctx["allq"] = dict(Q)
    ctx["state"] = s
    mine = [p for p in s["positions"] if p.get("kind") == "MCX"]
    for p in mine:
        if not fo.mark(p, Q):
            continue
        p["quote_at"] = ctx["stamp"]
        reason = None
        if p["id"] in s["exit_requested"]:
            reason = "Requested / risk exit"
        elif t >= FLAT_BY:
            reason = f"MCX intraday exit {FLAT_BY}"
        elif p["pnl"] <= p["stop"]:
            reason = "Stop loss"
        elif p["pnl"] >= p["target"]:
            reason = "Profit target"
        elif p["peak"] >= p["target"] * .5 and p["pnl"] <= p["peak"] * .5:
            reason = "Profit trailing"
        if reason:
            fo._close(s, p, reason, ctx)
    enabled = (s.get("enabled") or []) + [False] * 8
    if not enabled[ENGINE]:
        m["notes"] = {}
        return
    if not ctx["can_enter"] or not (ENTRY[0] <= t <= ENTRY[1]):
        m["notes"] = {sym: ("waiting for MCX entry hours 09:30–22:30" if ctx["can_enter"] else "entries paused")
                      for sym in COMMOD}
        return
    open_syms = {p["commodity"] for p in s["positions"] if p.get("kind") == "MCX"}
    room = MAX_OPEN - len(open_syms)
    ctx["mult"] = float(((s.get("settings") or {}).get("size") or {}).get(str(ENGINE), 1.0))
    notes = {}
    for sym, cfg in COMMOD.items():
        meta = C.get(sym)
        if not meta:
            notes[sym] = "no contract"
            continue
        if sym in open_syms:
            notes[sym] = "position open"
            continue
        if room <= 0:
            notes[sym] = f"{MAX_OPEN} commodity positions already open"
            continue
        if m["entries"].get(sym, 0) >= MAX_PER_DAY:
            notes[sym] = f"{MAX_PER_DAY} entries used today"
            continue
        q = Q.get(meta["iid"])
        if not fo._ok(q, .15):
            notes[sym] = "no fresh two-sided quote"
            continue
        d, mv = fo.momentum(m["samples"].get(sym, []), ts, window=300, need=cfg["need"])
        if not d:
            notes[sym] = f"{cfg['label']} {mv * 100:+.2f}% / 5 min (need ±{cfg['need'] * 100:.2f}%)"
            continue
        per_lot = q["ltp"] * meta["mult"] * cfg["stop"]
        lots = fo._lots(per_lot, ctx, cap=cfg["cap"])
        if not lots:
            notes[sym] = "risk per lot above budget"
            continue
        px = q["ask"] if d > 0 else q["bid"]
        lg = fo.leg(meta["iid"], meta, d, lots, px, mult=meta["mult"])
        margin = px * meta["mult"] * lots * cfg["margin"]
        why = fo._open(s, ctx, ENGINE, cfg["label"], [lg], per_lot * lots, per_lot * lots * 1.8, margin,
                       extra={"commodity": sym, "kind": "MCX", "variant": f"{cfg['label']} {'long' if d > 0 else 'short'}"},
                       trail=True)
        if why:
            notes[sym] = why
            continue
        m["entries"][sym] = m["entries"].get(sym, 0) + 1
        room -= 1
        notes[sym] = "entered"
    m["notes"] = notes
