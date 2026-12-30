"""Awelion Alpha – LIVE execution for selected strategies (REAL IIFL ORDERS).

Only engines in LIVE_CAPABLE can go live; today that is engine 1, Option momentum (long ATM call or
put, so the most a trade can lose is the premium paid).

How it works
  * The paper engine keeps making every decision. When an armed engine opens a paper position, a live
    twin is created here with an ENTRY order; when the paper position closes (target, stop, trailing,
    15:10, requested exit) the live twin gets an EXIT order. Paper results stay the competition record.
  * Orders are marketable LIMIT orders (buy at ask + a small buffer, sell at bid − buffer), product
    INTRADAY, each with a unique orderTag that is saved BEFORE sending, so a restart can never send it
    twice and an unclear reply is resolved from the IIFL order book.
  * A live position is OPEN only after IIFL reports a fill; its entry/exit prices are IIFL's average
    traded prices. Unfilled entries are cancelled after 30 s, stuck exits are cancelled and re-sent.
  * Hard limits: max lots per entry, one live position at a time, daily live loss limit (then live
    entries stop; exits continue), no entries without a passed test order, the .env switches
    LIVE_TRADING=true and IIFL_TRADING_IP_AUTHORIZED=true for the worker, and a valid IIFL session.

Network calls happen OUTSIDE the paper-ledger lock: plan (locked) → send (network) → record (locked)
→ read order book (network) → reconcile (locked).

CLI (server):
  python alpha_live.py --status
  python alpha_live.py --test        # 1-lot far-away LIMIT buy of a cheap NIFTY option, then cancel
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
LIVE_CAPABLE = {1: "Option momentum"}
MAX_LIVE_OPEN = 1
ENTRY_TTL, EXIT_TTL, UNKNOWN_TTL = 30, 20, 90
MAX_EXIT_ATTEMPTS = 5
PRODUCT = "INTRADAY"
ACTIVE = ("NEW", "SENDING", "WORKING", "UNKNOWN", "CANCEL_REQ")


def default():
    return {"armed": {}, "lots": {}, "max_loss_day": 2000.0, "test": {"ok": False, "at": None, "detail": ""},
            "halt": None, "day": None, "day_pnl": 0.0, "positions": [], "closed": [], "orders": [], "quotes": {},
            "funds": None, "funds_at": None, "env_ok": None, "session": None, "seq": 0}


def L(s):
    live = s.setdefault("live", default())
    for k, v in default().items():
        live.setdefault(k, v)
    return live


def _ts(now):
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def _age(ts, now):
    try:
        return now.timestamp() - datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return 0


def _tick(px, tick, up):
    n = px / tick
    return round((math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)) * tick, 2)


def buy_limit(ask, tick):
    return _tick(ask + max(2 * tick, ask * .005), tick, True)


def sell_limit(bid, tick):
    return max(tick, _tick(bid - max(2 * tick, bid * .005), tick, False))


def event(s, title, detail, color="muted"):
    import alpha_engine
    alpha_engine.event(s, "LIVE · " + title, detail, color)


# ------------------------------------------------------------------ gates
def entry_block(s, engine):
    """Why a NEW live entry for this engine is not allowed right now (None = allowed)."""
    lv = L(s)
    if engine not in LIVE_CAPABLE:
        return "no live module for this strategy"
    if not lv["armed"].get(str(engine)):
        return "not switched to LIVE"
    if not lv["test"].get("ok"):
        return "test order not passed"
    if lv["halt"]:
        return "live halted: " + lv["halt"]
    if lv["env_ok"] is False:
        return "LIVE_TRADING / IIFL_TRADING_IP_AUTHORIZED not true for the Alpha worker"
    if lv["session"] == "EXPIRED":
        return "IIFL session expired"
    if lv["day_pnl"] <= -abs(lv["max_loss_day"]):
        return "daily live loss limit reached"
    if sum(1 for p in lv["positions"] if p["state"] not in ("CLOSED", "FAILED")) >= MAX_LIVE_OPEN:
        return "a live position is already open"
    return None


# ------------------------------------------------------------------ called from the paper engine (locked)
def on_paper_open(s, p, ctx):
    """Create the live twin of a paper position if its engine is armed."""
    lv = L(s)
    why = entry_block(s, p["engine"])
    if why:
        if lv["armed"].get(str(p["engine"])):
            event(s, "entry skipped", f"{p['name']}: {why} (paper trade still taken)", "amber")
        return
    lg = next(x for x in p["struct"] if x["units"])
    q = ctx["quotes"].get(lg["iid"])
    if not q:
        return
    lots = int(lv["lots"].get(str(p["engine"]), 1))
    units = lots * lg["lot"]
    lv["seq"] += 1
    pos = {"id": p["id"], "engine": p["engine"], "name": p["name"], "sym": lg["sym"], "iid": lg["iid"],
           "exchange": lg["exchange"], "lot": lg["lot"], "tick": lg["tick"], "want": units, "qty": 0, "entry": None,
           "exit_qty": 0, "exit_value": 0.0, "state": "ENTRY_PENDING", "opened_at": ctx["stamp"], "closed_at": None,
           "reason": None, "orders": [], "paper_entry": lg["entry"]}
    lv["positions"].append(pos)
    _new_order(lv, pos, "ENTRY", "BUY", units, buy_limit(q["ask"], lg["tick"]), ctx["stamp"])
    p["live_twin"] = True
    event(s, "entry order queued", f"{p['name']}: BUY {lots} lot(s) {lg['sym']} limit ≤ {lv['orders'][-1]['limit']:.2f}",
          "green")


def on_paper_close(s, p, reason, ctx):
    lv = L(s)
    pos = next((x for x in lv["positions"] if x["id"] == p["id"] and x["state"] not in ("CLOSED", "FAILED")), None)
    if not pos:
        return
    pos["reason"] = reason
    _request_exit(lv, s, pos, ctx["stamp"], ctx["quotes"])


def remember_quotes(s, quotes):
    lv = L(s)
    for pos in lv["positions"]:
        q = quotes.get(pos["iid"])
        if q:
            lv["quotes"][pos["iid"]] = [q["bid"], q["ask"]]


def _new_order(lv, pos, kind, side, qty, limit, stamp, attempt=1):
    tag = f"AL{pos['id']}{'N' if kind == 'ENTRY' else 'X'}{attempt}"      # unique per order, saved before sending
    lv["orders"].append({"tag": tag, "pos_id": pos["id"], "kind": kind, "side": side, "qty": int(qty), "limit": limit,
                         "status": "NEW", "broker_id": None, "filled": 0, "avg": None, "applied": 0,
                         "applied_value": 0.0, "created": stamp, "sent_at": None, "msg": "", "attempt": attempt})
    pos["orders"].append(tag)


def _request_exit(lv, s, pos, stamp, quotes=None):
    working = [o for o in lv["orders"] if o["pos_id"] == pos["id"] and o["status"] in ACTIVE]
    for o in working:
        if o["kind"] == "ENTRY":
            o["status"] = "CANCEL_REQ" if o["status"] in ("WORKING", "UNKNOWN") else o["status"]
            if o["status"] == "NEW":
                o["status"], o["msg"] = "CANCELLED", "paper twin closed before sending"
    if pos["qty"] <= 0:
        if not any(o["status"] in ACTIVE for o in lv["orders"] if o["pos_id"] == pos["id"]):
            pos["state"], pos["closed_at"] = "FAILED", stamp
        else:
            pos["state"] = "CANCELLING"
        return
    if any(o["kind"] == "EXIT" and o["status"] in ACTIVE for o in working):
        return
    q = (quotes or {}).get(pos["iid"])
    bid = q["bid"] if q else (lv["quotes"].get(pos["iid"]) or [pos["entry"]])[0]
    attempt = 1 + sum(1 for o in lv["orders"] if o["pos_id"] == pos["id"] and o["kind"] == "EXIT")
    _new_order(lv, pos, "EXIT", "SELL", pos["qty"], sell_limit(bid, pos["tick"]), stamp, attempt)
    pos["state"] = "EXIT_PENDING"
    event(s, "exit order queued", f"SELL {pos['qty']} {pos['sym']} ({pos['reason'] or 'exit'})", "muted")


# ------------------------------------------------------------------ worker side
def plan(s, now):
    """Locked: daily reset, safety sweeps, and pick NEW orders to send (marked SENDING first)."""
    lv = L(s)
    day = now.astimezone(IST).date().isoformat()
    if lv["day"] != day:
        lv.update(day=day, day_pnl=0.0)
        if lv["halt"] and lv["halt"].startswith("daily"):
            lv["halt"] = None
    stamp = _ts(now)
    t = now.astimezone(IST).strftime("%H:%M")
    paper_ids = {p["id"] for p in s.get("positions", [])}
    for pos in lv["positions"]:
        if pos["state"] == "OPEN" and (pos["id"] not in paper_ids or t >= "15:15"):
            pos["reason"] = pos["reason"] or ("15:15 safety exit" if t >= "15:15" else "paper twin missing")
            _request_exit(lv, s, pos, stamp)
    send = []
    for o in lv["orders"]:
        if o["status"] == "NEW":
            o["status"], o["sent_at"] = "SENDING", stamp
            send.append(dict(o))
    return send


def payload(o, pos):
    return [{"instrumentId": str(pos["iid"]), "exchange": pos["exchange"], "transactionType": o["side"],
             "quantity": str(int(o["qty"])), "orderComplexity": "REGULAR", "product": PRODUCT, "orderType": "LIMIT",
             "price": f"{o['limit']:.2f}", "validity": "DAY", "orderTag": o["tag"]}]


def record_send(s, tag, res, now):
    lv = L(s)
    o = next((x for x in lv["orders"] if x["tag"] == tag), None)
    if not o:
        return
    out = res.get("outcome")
    o["msg"] = str(res.get("message") or "")[:200]
    if out == "ACCEPTED":
        o["status"], o["broker_id"] = "WORKING", res.get("broker_order_id")
    elif out == "UNKNOWN":
        o["status"] = "UNKNOWN"
    elif out == "SESSION":
        lv["session"] = "EXPIRED"
        o["status"] = "NEW" if o["kind"] == "EXIT" else "REJECTED"
        o["msg"] = "IIFL session expired – " + o["msg"]
        _after_dead_order(lv, s, o, now)
    else:
        o["status"] = "REJECTED"
        event(s, "order rejected", f"{o['side']} {o['qty']} ({o['tag']}): {o['msg']}", "red")
        _after_dead_order(lv, s, o, now)


def needs_book(s):
    return any(o["status"] in ("WORKING", "UNKNOWN", "SENDING", "CANCEL_REQ") for o in L(s)["orders"])


def reconcile(s, book, now):
    """Locked: apply the IIFL order book. Returns broker order ids to cancel (outside the lock)."""
    lv = L(s)
    by_id = {r["broker_order_id"]: r for r in book if r.get("broker_order_id")}
    by_tag = {r["tag"]: r for r in book if r.get("tag")}
    cancels = []
    for o in lv["orders"]:
        if o["status"] not in ("WORKING", "UNKNOWN", "SENDING", "CANCEL_REQ"):
            continue
        r = by_id.get(o["broker_id"] or "") or by_tag.get(o["tag"])
        if not r:
            if o["status"] in ("UNKNOWN", "SENDING") and _age(o["sent_at"], now) > UNKNOWN_TTL:
                o["status"] = "UNCONFIRMED"
                lv["halt"] = f"order {o['tag']} not found at IIFL – check the IIFL app"
                event(s, "HALT", lv["halt"], "red")
            continue
        o["broker_id"] = o["broker_id"] or r["broker_order_id"]
        if o["status"] in ("UNKNOWN", "SENDING"):
            o["status"] = "WORKING"
        _apply_fill(lv, s, o, int(r.get("filled_qty") or 0), r.get("avg_price"), now)
        st = r.get("status")
        if st == "COMPLETE" or (o["filled"] >= o["qty"]):
            o["status"] = "COMPLETE"
        elif st in ("CANCELLED", "REJECTED"):
            o["status"] = st
            if st == "REJECTED":
                o["msg"] = r.get("reject_reason") or o["msg"]
                event(s, "order rejected", f"{o['side']} {o['qty']} ({o['tag']}): {o['msg']}", "red")
        else:
            ttl = ENTRY_TTL if o["kind"] == "ENTRY" else EXIT_TTL
            if o["status"] == "CANCEL_REQ" or _age(o["sent_at"], now) > ttl:
                cancels.append(o["broker_id"])
                o["status"] = "CANCEL_REQ"
        if o["status"] in ("COMPLETE", "CANCELLED", "REJECTED"):
            _after_dead_order(lv, s, o, now)
    return [c for c in cancels if c]


def _apply_fill(lv, s, o, filled, avg, now):
    if filled <= o["applied"] or not avg:
        return
    pos = next(p for p in lv["positions"] if p["id"] == o["pos_id"])
    delta = filled - o["applied"]
    value_now = filled * float(avg)
    dval = value_now - o["applied_value"]
    o["applied"], o["applied_value"], o["filled"], o["avg"] = filled, value_now, filled, float(avg)
    if o["kind"] == "ENTRY":
        pos["entry"] = value_now / filled if not pos["qty"] else (pos["entry"] * pos["qty"] + dval) / (pos["qty"] + delta)
        pos["qty"] += delta
        event(s, "BOUGHT", f"{delta} {pos['sym']} @ {dval / delta:.2f} (IIFL fill, order {o['broker_id']})", "green")
    else:
        pos["qty"] -= delta
        pos["exit_qty"] += delta
        pos["exit_value"] += dval
        event(s, "SOLD", f"{delta} {pos['sym']} @ {dval / delta:.2f} (IIFL fill, order {o['broker_id']})", "green")
        if pos["qty"] <= 0:
            _close(lv, s, pos, now)


def _after_dead_order(lv, s, o, now):
    """An order finished (filled, cancelled or rejected): move its position to the next state."""
    pos = next((p for p in lv["positions"] if p["id"] == o["pos_id"]), None)
    if not pos or pos["state"] in ("CLOSED", "FAILED"):
        return
    still = any(x["status"] in ACTIVE for x in lv["orders"] if x["pos_id"] == pos["id"])
    if o["kind"] == "ENTRY" and not still:
        if pos["qty"] > 0:
            pos["state"] = "OPEN"
            if pos["state"] == "OPEN" and pos.get("reason"):              # paper already closed meanwhile
                _request_exit(lv, s, pos, _ts(now))
        else:
            pos["state"], pos["closed_at"] = "FAILED", _ts(now)
            event(s, "entry not filled", f"{pos['sym']}: no live position opened ({o['status'].lower()})", "amber")
        if pos["state"] == "OPEN" and not pos.get("reason"):
            event(s, "position open", f"{pos['qty']} {pos['sym']} @ {pos['entry']:.2f}", "green")
    elif o["kind"] == "EXIT" and pos["qty"] > 0 and not still:
        if o["attempt"] >= MAX_EXIT_ATTEMPTS:
            lv["halt"] = f"could not exit {pos['sym']} after {MAX_EXIT_ATTEMPTS} tries – exit it in the IIFL app"
            event(s, "HALT", lv["halt"], "red")
            pos["state"] = "CHECK_IIFL"
            return
        _request_exit(lv, s, pos, _ts(now))
    elif pos["state"] == "CANCELLING" and not still:
        if pos["qty"] > 0:
            _request_exit(lv, s, pos, _ts(now))
        else:
            pos["state"], pos["closed_at"] = "FAILED", _ts(now)


def _close(lv, s, pos, now):
    from alpha_report import fill_charges
    qty = pos["exit_qty"]
    entry_val = pos["entry"] * qty
    pnl = pos["exit_value"] - entry_val
    ch = fill_charges({"qty": qty, "px": pos["entry"], "side": "BUY", "exchange": pos["exchange"], "type": "CE"}, 20) + \
        fill_charges({"qty": qty, "px": pos["exit_value"] / qty, "side": "SELL", "exchange": pos["exchange"], "type": "CE"}, 20)
    pos.update(state="CLOSED", closed_at=_ts(now), pnl=round(pnl, 2), charges=round(ch, 2), net=round(pnl - ch, 2),
               exit=round(pos["exit_value"] / qty, 2))
    lv["closed"].append({k: v for k, v in pos.items()})
    lv["day_pnl"] = round(lv["day_pnl"] + pnl - ch, 2)
    event(s, "trade closed", f"{pos['sym']} {qty} · {pos['entry']:.2f} → {pos['exit']:.2f} · P&L {pnl:+,.0f} "
                             f"(net {pnl - ch:+,.0f} after est. charges)", "green" if pnl >= 0 else "red")
    if lv["day_pnl"] <= -abs(lv["max_loss_day"]) and not lv["halt"]:
        lv["halt"] = f"daily live loss limit ₹{lv['max_loss_day']:,.0f} reached"
        event(s, "HALT", lv["halt"] + " – live entries stopped until tomorrow", "red")
    lv["positions"] = [p for p in lv["positions"] if p["state"] not in ("CLOSED", "FAILED")
                       or _age(p["closed_at"], now) < 86400]


# ------------------------------------------------------------------ dashboard actions (locked)
def action(s, name, body, readiness=None):
    lv = L(s)
    if name == "live_arm":
        engine = int(body.get("engine", -1))
        if engine not in LIVE_CAPABLE:
            raise ValueError("No live module for this strategy yet")
        if body.get("confirm") != "GO LIVE":
            raise ValueError("Type GO LIVE to confirm")
        if not lv["test"].get("ok"):
            raise ValueError("Run and pass the live test order first (alpha_live.py --test)")
        lots = int(body.get("lots", 1))
        loss = float(body.get("max_loss", lv["max_loss_day"]))
        if not 1 <= lots <= 5 or not 500 <= loss <= 50000:
            raise ValueError("Lots 1–5 and daily loss limit ₹500–₹50,000")
        if readiness != "READY" and body.get("override") != "I ACCEPT THE RISK":
            raise ValueError("Strategy has not passed its go-live check – type I ACCEPT THE RISK to override")
        lv["armed"][str(engine)] = True
        lv["lots"][str(engine)] = lots
        lv["max_loss_day"] = loss
        event(s, "SWITCHED TO LIVE", f"{LIVE_CAPABLE[engine]}: {lots} lot(s) per trade, daily loss limit ₹{loss:,.0f}"
              + ("" if readiness == "READY" else " · go-live check overridden"), "red")
    elif name == "live_disarm":
        engine = str(int(body.get("engine", -1)))
        lv["armed"][engine] = False
        event(s, "back to paper", f"{LIVE_CAPABLE.get(int(engine), engine)}: no new live entries; open live trades "
                                  f"are still managed to exit", "muted")
    elif name == "live_exit_all":
        if body.get("confirm") != "EXIT_LIVE":
            raise ValueError("Confirmation required")
        now = datetime.now(timezone.utc)
        for pos in lv["positions"]:
            if pos["state"] in ("OPEN", "ENTRY_PENDING"):
                pos["reason"] = "Manual live exit"
                _request_exit(lv, s, pos, _ts(now))
        for k in lv["armed"]:
            lv["armed"][k] = False
        event(s, "EXIT ALL", "All live positions are being sold and every strategy is back to paper", "red")
    elif name == "live_clear_halt":
        if any(p["state"] == "CHECK_IIFL" for p in lv["positions"]) and body.get("confirm") != "CHECKED IIFL":
            raise ValueError("Check the IIFL app first, then type CHECKED IIFL")
        for p in lv["positions"]:
            if p["state"] == "CHECK_IIFL":
                p["state"], p["closed_at"] = "FAILED", datetime.now(timezone.utc).isoformat(timespec="seconds")
        for o in lv["orders"]:
            if o["status"] == "UNCONFIRMED":
                o["status"] = "CANCELLED"
        lv["halt"] = None
        event(s, "halt cleared", "Live checks resumed", "muted")
    else:
        raise ValueError("Unknown live action")


# ------------------------------------------------------------------ worker entry point (network)
def execute(db_path, broker=None, now=None, _again=True):
    import alpha_paper
    import config
    if broker is None:
        import broker as broker_mod
        broker = broker_mod
    now = now or datetime.now(IST)
    env_ok = bool(config.LIVE_TRADING and config.IIFL_TRADING_IP_AUTHORIZED)
    sends = []

    def _plan(s):
        L(s)["env_ok"] = env_ok
        sends.extend(plan(s, now))
    alpha_paper.access(db_path, _plan)
    state = alpha_paper.access(db_path)
    positions = {p["id"]: p for p in L(state)["positions"]}
    results = []
    for o in sends:
        if not env_ok:
            res = {"outcome": "REJECTED", "message": "LIVE_TRADING / IIFL_TRADING_IP_AUTHORIZED not true – not sent"}
        else:
            res = broker.place_order(payload(o, positions[o["pos_id"]]))
        results.append((o["tag"], res))
    if results:
        alpha_paper.access(db_path, lambda s: [record_send(s, t, r, now) for t, r in results])
    cur = alpha_paper.access(db_path)
    if needs_book(cur):
        try:
            book = broker.order_book()
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "SessionExpired":
                alpha_paper.access(db_path, lambda s: L(s).update(session="EXPIRED"))
            return
        cancels = []

        def _rec(s):
            L(s)["session"] = "OK"
            cancels.extend(reconcile(s, book, now))
        alpha_paper.access(db_path, _rec)
        for bid in cancels:
            try:
                broker.cancel_order(bid)
            except Exception:  # noqa: BLE001
                pass
        if _again and any(o["status"] == "NEW" for o in L(alpha_paper.access(db_path))["orders"]):
            execute(db_path, broker, now, _again=False)          # re-priced exit goes out this cycle, not the next
    elif any(L(cur)["armed"].values()):
        try:                                         # cheap session check so an expiry is seen before entries
            broker.check_session()
            ok = "OK"
        except Exception as exc:  # noqa: BLE001
            ok = "EXPIRED" if type(exc).__name__ == "SessionExpired" else L(cur)["session"]
        alpha_paper.access(db_path, lambda s: L(s).update(session=ok))


def refresh_funds(db_path, broker=None):
    """IIFL /v1/limits snapshot for the dashboard (numbers only)."""
    import alpha_paper
    if broker is None:
        import broker as broker_mod
        broker = broker_mod
    try:
        body = broker._get("/v1/limits")
    except Exception as exc:  # noqa: BLE001
        alpha_paper.access(db_path, lambda s: L(s).update(funds={"error": type(exc).__name__}))
        return
    res = body.get("result") if isinstance(body, dict) else None
    row = res[0] if isinstance(res, list) and res else res if isinstance(res, dict) else {}
    nums = {}
    for k, v in (row or {}).items():
        try:
            nums[k] = round(float(v), 2)
        except (TypeError, ValueError):
            continue
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    alpha_paper.access(db_path, lambda s: L(s).update(funds=nums, funds_at=stamp))


# ------------------------------------------------------------------ CLI
def run_test(db_path):
    """Place a 1-lot BUY LIMIT order at the lowest price (₹0.05) on a far OTM NIFTY option that trades above
    ₹1, confirm IIFL accepted it and shows it in the order book with our tag, then cancel it."""
    import alpha_fo
    import alpha_paper
    import broker
    import config
    import instruments
    from market_data import market_quote
    from networking import force_ipv6
    force_ipv6()
    if not (config.LIVE_TRADING and config.IIFL_TRADING_IP_AUTHORIZED):
        print("LIVE_TRADING and IIFL_TRADING_IP_AUTHORIZED must both be true for this test (see deploy notes).")
        return 1
    now = datetime.now(IST)
    if not ("09:20" <= now.strftime("%H:%M") <= "15:00") or now.weekday() >= 5:
        print(f"Not sent: run the test on a trading day between 09:20 and 15:00 IST (now {now:%a %H:%M}). "
              "After about 15:15 IIFL blocks new intraday orders (RMS: Auto Square Off Block).")
        return 1
    rows = [r for r in instruments.get_contracts("NSEFO") if str(r.get("underlyingInstrumentSymbol", "")).upper() == "NIFTY"]
    st = alpha_paper.access(db_path)
    fwd = (st.get("fo") or {}).get("fwd") or 26000
    opts = [r for r in rows if r.get("instrumentType") == "OPTIDX" and alpha_fo._expiry(r) and alpha_fo._expiry(r) > now.date()]
    exp = min(alpha_fo._expiry(r) for r in opts)
    far = sorted((r for r in opts if alpha_fo._expiry(r) == exp and r["optionType"] == "CE"
                  and float(r["strikePrice"]) >= fwd + 600), key=lambda r: float(r["strikePrice"]))
    chosen = None
    for r in far[:10]:
        stc, body = market_quote(r["instrumentId"], exchange="NSEFO")
        q = alpha_fo.parse(body, now.timestamp()) if stc == 200 else None
        if q and q["bid"] >= 1.0:
            chosen = (r, q)
            break
    if not chosen:
        print("No suitable far OTM option with a bid ≥ ₹1 found (market closed?). Run during market hours.")
        return 1
    r, q = chosen
    lot = int(float(r["lotSize"]))
    tag = f"ALTEST{now.strftime('%H%M%S')}"
    pl = [{"instrumentId": str(r["instrumentId"]), "exchange": "NSEFO", "transactionType": "BUY", "quantity": str(lot),
           "orderComplexity": "REGULAR", "product": PRODUCT, "orderType": "LIMIT", "price": "0.05", "validity": "DAY",
           "orderTag": tag}]
    print(f"Test: BUY {lot} {r['tradingSymbol']} LIMIT ₹0.05 (market bid {q['bid']}, ask {q['ask']}) – will not fill; "
          f"cancelled right after.")
    res = broker.place_order(pl)
    print("place:", res.get("outcome"), res.get("broker_order_id"), res.get("message"))
    ok, detail = False, f"{res.get('outcome')}: {res.get('message')}"
    if res.get("outcome") in ("ACCEPTED", "UNKNOWN"):
        import time
        time.sleep(2)
        row = next((x for x in broker.order_book() if x["broker_order_id"] == (res.get("broker_order_id") or "")
                    or x["tag"] == tag), None)
        print("order book:", json.dumps(row))
        if row and row["status"] in ("OPEN", "PARTIAL"):
            st_c, body_c = broker.cancel_order(row["broker_order_id"])
            print("cancel:", st_c, json.dumps(body_c)[:300])
            time.sleep(2)
            row2 = next((x for x in broker.order_book() if x["broker_order_id"] == row["broker_order_id"]), None)
            print("after cancel:", json.dumps(row2))
            ok = bool(row2 and row2["status"] == "CANCELLED" and not row2["filled_qty"])
            detail = f"order {row['broker_order_id']} accepted, tag {'seen' if row['tag'] == tag else 'NOT returned'}, " \
                     f"cancelled={ok}"
        elif row:
            detail = f"order status {row['status']} ({row.get('reject_reason')})"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    alpha_paper.access(db_path, lambda s: L(s).update(test={"ok": ok, "at": stamp, "detail": detail}))
    print("TEST PASSED" if ok else "TEST FAILED", "–", detail)
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.getenv("ALPHA_PAPER_DB", "/root/iifl-alpha-runtime/alpha-paper.sqlite3"))
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    if a.test:
        return run_test(a.db)
    import alpha_paper
    lv = L(alpha_paper.access(a.db))
    print(json.dumps({k: lv[k] for k in ("armed", "lots", "max_loss_day", "test", "halt", "day_pnl", "env_ok", "session",
                                         "funds", "funds_at")}, indent=1, default=str))
    for p in lv["positions"]:
        print("position:", json.dumps({k: p.get(k) for k in ("id", "sym", "state", "want", "qty", "entry", "exit", "pnl")}))
    for o in lv["orders"][-10:]:
        print("order:", json.dumps({k: o.get(k) for k in ("tag", "kind", "side", "qty", "limit", "status", "broker_id",
                                                           "filled", "avg", "msg")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
