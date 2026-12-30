"""Awelion Alpha – derivatives / currency / pairs PAPER engines. No broker order calls.

Quotes come from the existing read-only IIFL market-data bridge (alpha_worker); every
leg fills at the real best bid (sell) or best ask (buy), marks at the price it could
be closed at, and lands in the same local paper ledger as equity momentum.

Engine index (matches the dashboard cards):
  0 Protected futures          NIFTY future + protective ATM option, momentum direction
  1 Option momentum            long ATM CE / PE on NIFTY momentum
  2 Long & hedged short straddle  quiet market: iron fly (short ATM straddle + ±300 wings);
                                  breakout: long ATM straddle
  3 Gamma scalping             long ATM straddle, delta hedged with NIFTY futures
  4 Option spreads             bull call / bear put spread (ATM, 200 points wide)
  5 Currency trading           USDINR future momentum
  6 Statistical arbitrage      bank-stock pairs, log-ratio z-score, market neutral
All derivatives positions are intraday: closed from 15:10.
"""
import math
from datetime import datetime

ENGINES = ("Protected futures", "Option momentum", "Long & hedged short straddle", "Gamma scalping",
           "Option spreads", "Currency trading", "Statistical arbitrage", "Commodity momentum (MCX)")
NSE_ENGINES = range(7)            # index 7 (MCX) is run by alpha_mcx in its own session
STEP = 50                       # NIFTY strike step
SPREAD_W, FLY_W = 200, 300      # spread width, iron-fly wing distance (points)
USD_MULT = 1000                 # USDINR contract = USD 1,000 per lot
PAIRS = (("HDFCBANK", "ICICIBANK"), ("AXISBANK", "ICICIBANK"), ("SBIN", "AXISBANK"))
RISK_PCT = {"Conservative": .006, "Balanced competition": .01, "Aggressive": .015}   # stop-loss per structure
MAX_FO_OPEN = 3                 # derivatives structures open at once (keeps total risk under the 5% drawdown cap)
MAX_PER_DAY = {0: 2, 1: 3, 2: 1, 3: 1, 4: 2, 5: 3, 6: 4}


# ------------------------------------------------------------------ contracts (no network here)
def _expiry(r):
    try:
        return datetime.strptime(str(r.get("expiry", ""))[:11], "%d-%b-%Y").date()
    except ValueError:
        return None


def select_contracts(fo_rows, cur_rows, today, fwd):
    """Pick the contracts to quote this cycle. Returns {key: meta}."""
    nifty = [r for r in fo_rows if str(r.get("underlyingInstrumentSymbol", "")).upper() == "NIFTY"]
    futs = sorted((r for r in nifty if r.get("instrumentType") == "FUTIDX" and (_expiry(r) or today) >= today),
                  key=_expiry)
    opts = [r for r in nifty if r.get("instrumentType") == "OPTIDX" and _expiry(r) and _expiry(r) > today]
    out = {}
    if futs:
        out["FUT"] = _meta(futs[0], "NSEFO")
    if opts:
        exp = min(_expiry(r) for r in opts)
        chain = {(int(float(r["strikePrice"])), r["optionType"]): r for r in opts if _expiry(r) == exp}
        if fwd:                                   # first cycle: only the future, to learn the price
            atm = int(round(fwd / STEP) * STEP)
            for k, t in ((0, "CE"), (0, "PE"), (SPREAD_W, "CE"), (-SPREAD_W, "PE"), (FLY_W, "CE"), (-FLY_W, "PE")):
                r = chain.get((atm + k, t))
                if r:
                    out[f"{t}{k:+d}"] = _meta(r, "NSEFO")
    usd = sorted((r for r in cur_rows if str(r.get("underlyingInstrumentSymbol", "")).upper() == "USDINR"
                  and r.get("instrumentType") == "FUTCURR" and (_expiry(r) or today) >= today), key=_expiry)
    if usd:
        out["USD"] = _meta(usd[0], "NSECURR")
    return out


def _meta(r, exchange):
    return {"iid": str(r["instrumentId"]), "exchange": exchange, "sym": r.get("tradingSymbol"),
            "strike": float(r["strikePrice"]) if r.get("strikePrice") else None, "type": r.get("optionType"),
            "expiry": str(r.get("expiry", ""))[:11], "lot": int(float(r.get("lotSize") or 1)),
            "tick": float(r.get("tickSize") or .05)}


def parse(body, now_ts):
    """IIFL marketquotes reply → quote dict, or None if not two-sided / not fresh."""
    res = (body or {}).get("result") if isinstance(body, dict) else None
    it = res[0] if isinstance(res, list) and res and isinstance(res[0], dict) else res if isinstance(res, dict) else {}
    try:
        q = {"ltp": float(it.get("ltp") or 0), "bid": float(it.get("bestBidPrice") or 0),
             "ask": float(it.get("bestAskPrice") or 0), "bid_qty": int(it.get("bestBidQuantity") or 0),
             "ask_qty": int(it.get("bestAskQuantity") or 0), "vwap": float(it.get("averageTradedPrice") or 0),
             "open": float(it.get("open") or 0), "volume": int(it.get("tradedVolume") or 0)}
    except (TypeError, ValueError):
        return None
    try:
        tick = datetime.strptime(str(it.get("tickTimestamp")), "%d-%b-%Y %H:%M:%S")
        q["age"] = now_ts - tick.timestamp()
    except ValueError:
        q["age"] = None
    if q["bid"] <= 0 or q["ask"] <= 0 or q["ask"] < q["bid"]:
        return None
    return q


# ------------------------------------------------------------------ option maths
def _ncdf(x):
    return .5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(F, K, T, vol, kind):
    if T <= 0 or vol <= 0:
        return max(0.0, F - K) if kind == "CE" else max(0.0, K - F)
    d1 = (math.log(F / K) + .5 * vol * vol * T) / (vol * math.sqrt(T))
    d2 = d1 - vol * math.sqrt(T)
    return F * _ncdf(d1) - K * _ncdf(d2) if kind == "CE" else K * _ncdf(-d2) - F * _ncdf(-d1)


def implied_vol(price, F, K, T, kind):
    lo, hi = .01, 3.0
    if T <= 0 or price <= bs_price(F, K, T, lo, kind):
        return lo
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(F, K, T, mid, kind) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def delta(F, K, T, vol, kind):
    if T <= 0:
        return (1.0 if F > K else 0.0) if kind == "CE" else (-1.0 if F < K else 0.0)
    d1 = (math.log(F / K) + .5 * vol * vol * T) / (vol * math.sqrt(T))
    return _ncdf(d1) if kind == "CE" else _ncdf(d1) - 1


def years_to(expiry_str, now):
    try:
        e = datetime.strptime(expiry_str + " 15:30", "%d-%b-%Y %H:%M").replace(tzinfo=now.tzinfo)
    except ValueError:
        return 0.0
    return max(0.0, (e - now).total_seconds() / (365 * 86400))


# ------------------------------------------------------------------ fills & marks
def _ok(q, max_spread_pct, max_age=150):
    if not q:
        return False
    if q.get("age") is not None and q["age"] > max_age:
        return False
    mid = (q["bid"] + q["ask"]) / 2
    return (q["ask"] - q["bid"]) / mid * 100 <= max_spread_pct


def _fill(q, side, units, lot, tick):
    """Buy at ask, sell at bid; one extra tick per lot beyond the displayed top quantity."""
    top = q["ask_qty"] if side > 0 else q["bid_qty"]
    short = max(0, math.ceil((units - top) / max(1, lot))) if top else units // max(1, lot)
    px = q["ask"] + short * tick if side > 0 else q["bid"] - short * tick
    return round(px, 4)


def _exit_px(q, side):
    return q["bid"] if side > 0 else q["ask"]


def leg(key, meta, side, units, px, mult=1):
    return {"key": key, "sym": meta["sym"], "exchange": meta["exchange"], "iid": meta["iid"], "side": side,
            "units": units, "entry": px, "mark": px, "mult": mult, "lot": meta["lot"], "tick": meta["tick"],
            "type": meta.get("type"), "strike": meta.get("strike"), "expiry": meta.get("expiry")}


def mark(pos, quotes):
    """Re-mark every leg at its exit price. Returns False if any leg lacks a usable quote."""
    ok = True
    for lg in pos["struct"]:
        q = quotes.get(lg["iid"])
        if q and q["bid"] > 0:
            lg["mark"] = _exit_px(q, lg["side"])
        else:
            ok = False
    pos["pnl"] = round(pos.get("realized", 0) + sum(
        (lg["mark"] - lg["entry"]) * lg["side"] * lg["units"] * lg["mult"] for lg in pos["struct"]), 2)
    pos["peak"] = max(pos.get("peak", 0), pos["pnl"])
    return ok


def _fill_rec(ts, lg, side, units, px, note=""):
    return {"ts": ts, "sym": lg["sym"], "side": "BUY" if side > 0 else "SELL", "qty": units,
            "lots": units // lg["lot"] if lg["lot"] > 1 and lg["exchange"] != "NSEEQ" else None, "px": round(px, 4),
            "mult": lg["mult"], "exchange": lg["exchange"], "type": lg["type"], "note": note}


def legs_text(struct):
    parts = []
    for lg in struct:
        if not lg["units"]:
            continue
        n = lg["units"] // lg["lot"] if lg["lot"] > 1 else lg["units"]
        what = "lots" if lg["exchange"] != "NSEEQ" else "sh"
        parts.append(f"{'Long' if lg['side'] > 0 else 'Short'} {n} {what} {lg['sym']}")
    return " + ".join(parts)


# ------------------------------------------------------------------ signals
def momentum(samples, now_ts, window=180, need=.0012):
    """+1 / -1 / 0 from futures samples [(ts, ltp, vwap)]: move over ~window s and side of VWAP."""
    old = [s for s in samples if now_ts - s[0] >= window]
    if not old or len(samples) < 4:
        return 0, 0.0
    ref = old[-1][1]
    ts, ltp, vwap = samples[-1]
    r = ltp / ref - 1
    if r >= need and (not vwap or ltp > vwap):
        return 1, r
    if r <= -need and (not vwap or ltp < vwap):
        return -1, r
    return 0, r


def zscore(xs):
    if len(xs) < 30:
        return None
    m = sum(xs) / len(xs)
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))
    return (xs[-1] - m) / sd if sd > 1e-9 else None


# ------------------------------------------------------------------ the cycle
def new_state():
    return {"day": None, "fwd": None, "fut": [], "usd": [], "pairs": {}, "entries": {}, "day_open": None,
            "contracts": {}, "notes": {}}


def cycle(s, ctx):
    """ctx: now (aware IST), t "HH:MM", quotes {iid: q}, eq_quotes {SYM: alpha equity quote},
    contracts {key: meta}, can_enter bool, event(title, detail, color), new_id(), equity(), free(),
    size_factor float, profile str."""
    fo = s.setdefault("fo", new_state())
    now, t, Q = ctx["now"], ctx["t"], ctx["quotes"]
    day = now.date().isoformat()
    if fo["day"] != day:
        fo.update(day=day, fut=[], usd=[], pairs={}, entries={}, day_open=None)
    C = ctx["contracts"]
    fo["contracts"] = {k: v["sym"] for k, v in C.items()}
    ts = now.timestamp()
    fq = Q.get(C["FUT"]["iid"]) if "FUT" in C else None
    if fq:
        fo["fut"] = (fo["fut"] + [(ts, fq["ltp"], fq["vwap"])])[-60:]
        fo["day_open"] = fo["day_open"] or fq["open"] or fq["ltp"]
    # synthetic forward from ATM put-call parity: F = K + C − P (for the next cycle's ATM)
    ce, pe = C.get("CE+0"), C.get("PE+0")
    if ce and pe and Q.get(ce["iid"]) and Q.get(pe["iid"]):
        c, p = Q[ce["iid"]], Q[pe["iid"]]
        fo["fwd"] = round(ce["strike"] + (c["bid"] + c["ask"]) / 2 - (p["bid"] + p["ask"]) / 2, 2)
    elif fq and not fo["fwd"]:
        fo["fwd"] = fq["ltp"]
    uq = Q.get(C["USD"]["iid"]) if "USD" in C else None
    if uq:
        fo["usd"] = (fo["usd"] + [(ts, uq["ltp"], uq["vwap"])])[-60:]
    for a, b in PAIRS:
        qa, qb = ctx["eq_quotes"].get(a), ctx["eq_quotes"].get(b)
        if qa and qb:
            key = f"{a}/{b}"
            fo["pairs"][key] = (fo["pairs"].get(key, []) + [math.log(qa["ltp"] / qb["ltp"])])[-90:]

    ctx["state"] = s
    ctx["allq"] = {**Q, **{f"EQ:{k}": _eq_as_fo(v) for k, v in ctx["eq_quotes"].items()}}
    if s.get("live"):
        import alpha_live
        alpha_live.remember_quotes(s, Q)
    positions = [p for p in s["positions"] if p.get("kind") == "FO"]
    # ---- manage open structures
    for p in positions:
        if not mark(p, ctx["allq"]):
            continue
        p["quote_at"] = ctx["stamp"]
        if p["engine"] == 3:
            _gamma_hedge(p, C, Q, now, ctx)
        reason = None
        if p["id"] in s["exit_requested"]:
            reason = "Requested / risk exit"
        elif t >= "15:10":
            reason = "Intraday exit 15:10"
        elif p["pnl"] <= p["stop"]:
            reason = "Stop loss"
        elif p["pnl"] >= p["target"]:
            reason = "Profit target"
        elif p["engine"] == 6:
            z = zscore(fo["pairs"].get(p["pair"], []))
            if z is not None and abs(z) <= .3:
                reason = "Pair converged"
            elif z is not None and abs(z) >= 3.5:
                reason = "Pair diverged further – stop"
        elif p.get("trail") and p["peak"] >= p["target"] * .5 and p["pnl"] <= p["peak"] * .5:
            reason = "Profit trailing"
        if reason:
            _close(s, p, reason, ctx)

    # ---- new entries
    if not ctx["can_enter"] or not ("09:30" <= t <= "14:30"):
        fo["notes"] = {i: ("waiting for entry hours 09:30–14:30" if ctx["can_enter"] else "entries paused")
                       for i, on in enumerate(s["enabled"]) if on and i in NSE_ENGINES}
        return
    open_by = {p["engine"] for p in s["positions"] if p.get("kind") == "FO"}
    room = MAX_FO_OPEN - sum(1 for p in s["positions"] if p.get("kind") == "FO")
    direction, mom = momentum(fo["fut"], ts)
    notes = {}
    for i, on in enumerate(s["enabled"]):
        if not on or i not in NSE_ENGINES:
            continue
        if i in open_by:
            notes[i] = "position open"
            continue
        if room <= 0:
            notes[i] = f"{MAX_FO_OPEN} derivatives positions already open"
            continue
        if fo["entries"].get(str(i), 0) >= MAX_PER_DAY[i]:
            notes[i] = f"{MAX_PER_DAY[i]} entries used today"
            continue
        try:
            ctx["mult"] = float(((s.get("settings") or {}).get("size") or {}).get(str(i), 1.0))
            notes[i] = ENTRY[i](s, fo, C, Q, ctx, direction, mom) or "entered"
            if notes[i] == "entered":
                room -= 1
        except KeyError:
            notes[i] = "waiting for contract quotes"
    fo["notes"] = notes


def _eq_as_fo(q):
    return {"bid": q["best_bid"], "ask": q["best_ask"], "bid_qty": q["best_bid_qty"], "ask_qty": q["best_ask_qty"],
            "ltp": q["ltp"]}


def _budget(ctx):
    return ctx["equity"]() * RISK_PCT.get(ctx["profile"], .003) * ctx["size_factor"]


def _open(s, ctx, engine, sym, struct, stop, target, margin, extra=None, trail=False):
    fo = s["fo"]
    if margin > ctx["free"]() * .9:
        return "not enough free paper capital"
    pid = ctx["new_id"]()
    p = {"id": pid, "kind": "FO", "engine": engine, "sym": sym, "name": ENGINES[engine], "struct": struct,
         "legs": legs_text(struct), "qty": sum(lg["units"] for lg in struct), "entry": 0, "mark": 0,
         "margin": round(margin, 2), "pnl": 0.0, "stop": -round(abs(stop), 2), "target": round(target, 2),
         "peak": 0.0, "realized": 0.0, "trail": trail, "opened_at": ctx["stamp"], "quote_at": ctx["stamp"],
         "fills": [_fill_rec(ctx["stamp"], lg, lg["side"], lg["units"], lg["entry"], "entry")
                   for lg in struct if lg["units"]], **(extra or {})}
    mark(p, ctx["allq"])
    s["positions"].append(p)
    fo["entries"][str(engine)] = fo["entries"].get(str(engine), 0) + 1
    ctx["event"](f"{sym} · {ENGINES[engine]}", f"Paper entry: {p['legs']}; stop {p['stop']:,.0f}, target "
                 f"{p['target']:,.0f}, margin {margin:,.0f}", "green")
    import alpha_live
    if engine in alpha_live.LIVE_CAPABLE:
        alpha_live.on_paper_open(s, p, ctx)
    return None


def _close(s, p, reason, ctx):
    p["legs_closed"] = legs_text(p["struct"])
    p.setdefault("fills", [])
    p["leg_detail"] = []
    for lg in p["struct"]:
        if lg["units"]:
            p["fills"].append(_fill_rec(ctx["stamp"], lg, -lg["side"], lg["units"], lg["mark"], "exit"))
            p["leg_detail"].append({"sym": lg["sym"], "side": "Long" if lg["side"] > 0 else "Short", "qty": lg["units"],
                                    "entry": round(lg["entry"], 2), "exit": round(lg["mark"], 2),
                                    "pnl": round((lg["mark"] - lg["entry"]) * lg["side"] * lg["units"] * lg["mult"], 2)})
    s["positions"].remove(p)
    s["exit_requested"] = [x for x in s["exit_requested"] if x != p["id"]]
    if p.get("live_twin"):
        import alpha_live
        alpha_live.on_paper_close(s, p, reason, ctx)
    rec = {k: v for k, v in p.items() if k != "struct"}
    rec.update(exit=None, reason=reason, closed_at=ctx["stamp"], pnl=round(p["pnl"], 2))
    s["closed"].append(rec)
    ctx["event"](f"{p['sym']} · {p['name']} closed", f"{reason}; paper P&L {p['pnl']:+,.0f} at executable prices",
                 "green" if p["pnl"] >= 0 else "red")


def _q(C, Q, key, spread=3.0):
    q = Q.get(C[key]["iid"])
    if not _ok(q, spread):
        raise KeyError(key)
    return C[key], q


def _lots(per_lot_risk, ctx, cap=4):
    """Lots for one structure: risk budget × the engine's size multiplier (dashboard setting)."""
    m = ctx.get("mult", 1.0)
    b = _budget(ctx) * m
    if per_lot_risk <= 0 or per_lot_risk > b * 1.2:
        return 0
    return max(1, min(max(1, int(round(cap * m))), int(b // per_lot_risk) or 1))


def _opt_leg(C, Q, key, side, lots):
    m, q = _q(C, Q, key)
    units = lots * m["lot"]
    return leg(m["iid"], m, side, units, _fill(q, side, units, m["lot"], m["tick"])), q


# ---- engine 0: protected futures
def _protected_futures(s, fo, C, Q, ctx, d, mom):
    if not d:
        return f"no NIFTY momentum ({mom * 100:+.2f}% / 3 min)"
    fm, fq = _q(C, Q, "FUT", .05)
    okey = "PE+0" if d > 0 else "CE+0"
    om, oq = _q(C, Q, okey)
    prem = oq["ask"] * fm["lot"]
    per_lot_risk = prem * .6
    lots = _lots(per_lot_risk, ctx, cap=2)
    if not lots:
        return "risk per lot above budget"
    u = lots * fm["lot"]
    fut = leg(fm["iid"], fm, d, u, _fill(fq, d, u, fm["lot"], fm["tick"]))
    opt = leg(om["iid"], om, 1, u, _fill(oq, 1, u, om["lot"], om["tick"]))
    margin = fut["entry"] * u * .12 + opt["entry"] * u
    return _open(s, ctx, 0, "NIFTY", [fut, opt], per_lot_risk * lots, per_lot_risk * lots * 2, margin, trail=True)


# ---- engine 1: option momentum
def _option_momentum(s, fo, C, Q, ctx, d, mom):
    if not d:
        return f"no NIFTY momentum ({mom * 100:+.2f}% / 3 min)"
    key = "CE+0" if d > 0 else "PE+0"
    m, q = _q(C, Q, key)
    per_lot_risk = q["ask"] * m["lot"] * .25
    lots = _lots(per_lot_risk, ctx, cap=3)
    if not lots:
        return "risk per lot above budget"
    lg, _ = _opt_leg(C, Q, key, 1, lots)
    debit = lg["entry"] * lg["units"]
    return _open(s, ctx, 1, "NIFTY", [lg], debit * .25, debit * .40, debit, trail=True)


# ---- engine 2: iron fly (quiet) or long straddle (breakout)
def _straddle(s, fo, C, Q, ctx, d, mom):
    fm, fq = _q(C, Q, "FUT", .05)
    move = fq["ltp"] / (fo["day_open"] or fq["ltp"]) - 1
    if abs(move) < .003 and not d and ctx["t"] <= "13:30":
        ce, cq = _q(C, Q, "CE+0")
        pe, pq = _q(C, Q, "PE+0")
        wc, wcq = _q(C, Q, f"CE{FLY_W:+d}")
        wp, wpq = _q(C, Q, f"PE{-FLY_W:+d}")
        credit_pts = cq["bid"] + pq["bid"] - wcq["ask"] - wpq["ask"]
        if credit_pts <= 20:
            return "iron fly credit too small"
        per_lot_stop = min(credit_pts * .35, (FLY_W - credit_pts) * .5) * ce["lot"]
        lots = _lots(per_lot_stop, ctx, cap=3)
        if not lots:
            return "risk per lot above budget"
        struct = [_opt_leg(C, Q, k, sd, lots)[0] for k, sd in (("CE+0", -1), ("PE+0", -1),
                                                               (f"CE{FLY_W:+d}", 1), (f"PE{-FLY_W:+d}", 1))]
        u = lots * ce["lot"]
        credit = sum(-lg["side"] * lg["entry"] for lg in struct) * u
        margin = FLY_W * u - credit
        return _open(s, ctx, 2, "NIFTY", struct, min(credit * .35, margin * .5), credit * .30, margin,
                     extra={"variant": "Hedged short straddle (iron fly)"})
    if abs(move) >= .005 and d:
        ce, cq = _q(C, Q, "CE+0")
        _, pq = _q(C, Q, "PE+0")
        per_lot = (cq["ask"] + pq["ask"]) * ce["lot"] * .15
        lots = _lots(per_lot, ctx, cap=2)
        if not lots:
            return "risk per lot above budget"
        struct = [_opt_leg(C, Q, k, 1, lots)[0] for k in ("CE+0", "PE+0")]
        debit = sum(lg["entry"] * lg["units"] for lg in struct)
        return _open(s, ctx, 2, "NIFTY", struct, debit * .15, debit * .20, debit,
                     extra={"variant": "Long straddle (breakout)"}, trail=True)
    return f"day move {move * 100:+.2f}% – waiting for quiet (<0.30%) or breakout (≥0.50% with momentum)"


# ---- engine 3: gamma scalping
def _gamma(s, fo, C, Q, ctx, d, mom):
    if ctx["t"] > "12:30":
        return "gamma scalp entries only until 12:30"
    ce, cq = _q(C, Q, "CE+0")
    _, pq = _q(C, Q, "PE+0")
    fm, fq = _q(C, Q, "FUT", .05)
    per_lot = (cq["ask"] + pq["ask"]) * ce["lot"] * .2
    lots = _lots(per_lot, ctx, cap=2)
    if not lots:
        return "risk per lot above budget"
    struct = [_opt_leg(C, Q, k, 1, lots)[0] for k in ("CE+0", "PE+0")]
    struct.append(leg(fm["iid"], fm, 1, 0, fq["ltp"]))        # hedge leg, starts flat
    debit = sum(lg["entry"] * lg["units"] for lg in struct)
    return _open(s, ctx, 3, "NIFTY", struct, debit * .2, debit * .25, debit + fq["ltp"] * fm["lot"] * .12,
                 extra={"hedges": 0})


def _gamma_hedge(p, C, Q, now, ctx):
    fut = next((lg for lg in p["struct"] if lg["type"] == "XX"), None)
    opts = [lg for lg in p["struct"] if lg["type"] in ("CE", "PE")]
    fq = Q.get(fut["iid"]) if fut else None
    if not fut or not fq or not all(Q.get(o["iid"]) for o in opts):
        return
    F = (fq["bid"] + fq["ask"]) / 2
    net = 0.0
    for o in opts:
        q = Q[o["iid"]]
        T = years_to(o["expiry"], now)
        vol = implied_vol((q["bid"] + q["ask"]) / 2, F, o["strike"], T, o["type"])
        net += delta(F, o["strike"], T, vol, o["type"]) * o["units"]
    net += fut["side"] * fut["units"]
    lot = fut["lot"]
    want = -int(round(net / lot))            # futures lots to add (signed) to get back near flat
    if abs(net) < .5 * lot or want == 0:
        return
    side = 1 if want > 0 else -1
    units = abs(want) * lot
    px = _fill(fq, side, units, lot, fut["tick"])
    _adjust(p, fut, side * units, px)
    p.setdefault("fills", []).append(_fill_rec(ctx["stamp"], fut, side, units, px, "delta hedge"))
    p["hedges"] = p.get("hedges", 0) + 1
    p["legs"] = legs_text(p["struct"])
    ctx["event"]("NIFTY · Gamma hedge", f"{'Bought' if side > 0 else 'Sold'} {abs(want)} fut lot(s) @ {px:.1f}; "
                 f"delta was {net / lot:+.2f} lots", "muted")
    if p.get("live_twin"):
        import alpha_live
        alpha_live.on_paper_hedge(ctx["state"], p, ctx)


def _adjust(p, lg, signed_units, px):
    """Change a leg's signed position; realise P&L on any part that is closed."""
    cur = lg["side"] * lg["units"]
    new = cur + signed_units
    if cur and (cur > 0) != (signed_units > 0):               # reducing / flipping
        closed = min(abs(cur), abs(signed_units))
        p["realized"] = p.get("realized", 0) + (px - lg["entry"]) * closed * (1 if cur > 0 else -1) * lg["mult"]
        if abs(signed_units) > abs(cur):
            lg["entry"] = px
    elif new:
        lg["entry"] = (lg["entry"] * abs(cur) + px * abs(signed_units)) / abs(new)
    lg["side"] = 1 if new >= 0 else -1
    lg["units"] = abs(new)
    lg["mark"] = px


# ---- engine 4: option spreads
def _spread(s, fo, C, Q, ctx, d, mom):
    if not d:
        return f"no NIFTY momentum ({mom * 100:+.2f}% / 3 min)"
    buy, sell = ("CE+0", f"CE{SPREAD_W:+d}") if d > 0 else ("PE+0", f"PE{-SPREAD_W:+d}")
    bm, bq = _q(C, Q, buy)
    _, sq = _q(C, Q, sell)
    debit_pts = bq["ask"] - sq["bid"]
    if not 10 < debit_pts < SPREAD_W * .7:
        return "spread price not attractive"
    per_lot = debit_pts * .5 * bm["lot"]
    lots = _lots(per_lot, ctx, cap=4)
    if not lots:
        return "risk per lot above budget"
    struct = [_opt_leg(C, Q, buy, 1, lots)[0], _opt_leg(C, Q, sell, -1, lots)[0]]
    u = lots * bm["lot"]
    debit = (struct[0]["entry"] - struct[1]["entry"]) * u
    max_profit = SPREAD_W * u - debit
    return _open(s, ctx, 4, "NIFTY", struct, debit * .5, max_profit * .6, debit,
                 extra={"variant": "Bull call spread" if d > 0 else "Bear put spread"})


# ---- engine 5: currency
def _currency(s, fo, C, Q, ctx, d, mom):
    m, q = _q(C, Q, "USD", .05)
    cd, cm = momentum(fo["usd"], ctx["now"].timestamp(), window=300, need=.0003)
    if not cd:
        return f"no USDINR momentum ({cm * 100:+.3f}% / 5 min)"
    per_lot = q["ltp"] * .0008 * USD_MULT
    lots = _lots(per_lot, ctx, cap=20)
    if not lots:
        return "risk per lot above budget"
    lg = leg(m["iid"], m, cd, lots, _fill(q, cd, lots, 1, m["tick"]), mult=USD_MULT)
    return _open(s, ctx, 5, "USDINR", [lg], per_lot * lots, per_lot * lots * 1.8,
                 lg["entry"] * USD_MULT * lots * .03, trail=True)


# ---- engine 6: statistical arbitrage
def _pairs(s, fo, C, Q, ctx, d, mom):
    best = None
    for a, b in PAIRS:
        z = zscore(fo["pairs"].get(f"{a}/{b}", []))
        if z is not None and abs(z) >= 2.0 and (best is None or abs(z) > abs(best[2])):
            best = (a, b, z)
    if not best:
        n = min((len(v) for v in fo["pairs"].values()), default=0)
        return "warming up pair history" if n < 30 else "no pair beyond 2.0 z"
    a, b, z = best
    qa, qb = ctx["eq_quotes"][a], ctx["eq_quotes"][b]
    notional = min(150000 * ctx.get("mult", 1.0), _budget(ctx) * ctx.get("mult", 1.0) * 40)
    sa, sb = (-1, 1) if z > 0 else (1, -1)                    # ratio rich → short a, long b
    ua, ub = int(notional // qa["ltp"]), int(notional // qb["ltp"])
    if ua < 1 or ub < 1:
        return "pair size too small"
    ma = {"iid": f"EQ:{a}", "exchange": "NSEEQ", "sym": a, "lot": 1, "tick": .05, "type": "EQ"}
    mb = {"iid": f"EQ:{b}", "exchange": "NSEEQ", "sym": b, "lot": 1, "tick": .05, "type": "EQ"}
    la = leg(ma["iid"], ma, sa, ua, qa["best_ask"] if sa > 0 else qa["best_bid"])
    lb = leg(mb["iid"], mb, sb, ub, qb["best_ask"] if sb > 0 else qb["best_bid"])
    risk_rs = notional * .006
    return _open(s, ctx, 6, f"{a}/{b}", [la, lb], risk_rs, notional * .008, (la["entry"] * ua + lb["entry"] * ub) * .25,
                 extra={"pair": f"{a}/{b}", "z_entry": round(z, 2)})


ENTRY = {0: _protected_futures, 1: _option_momentum, 2: _straddle, 3: _gamma, 4: _spread, 5: _currency, 6: _pairs}
