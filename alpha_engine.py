"""Isolated competition prototype state. No broker order imports or execution."""
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ENGINE_COUNT = 7
DEFAULTS = dict(capital=1000000, sessions=9, dd=5.0, loss=1.5,
                profile="Balanced competition", overnight=True, dynamic=True, trailing=True)


def seed():
    return {"mode": "DEMO", "running": False, "settings": dict(DEFAULTS),
            "enabled": [True] * ENGINE_COUNT, "positions": [
              dict(id=1, sym="BANKNIFTY", name="Protected futures", legs="Long FUT + long PE", pnl=18200, margin=190000, stop=-7500, target=24000, peak=18200),
              dict(id=2, sym="NIFTY", name="Gamma scalping", legs="Long CE + PE + FUT hedge", pnl=12450, margin=135960, stop=-6000, target=18000, peak=12450),
              dict(id=3, sym="RELIANCE", name="Bull call spread", legs="Long CE + short CE", pnl=7770, margin=80000, stop=-4000, target=12000, peak=7770)],
            "closed": [], "activity": [], "step": 0, "initial_other_pnl": 210140,
            "peak_equity": 1284660, "max_drawdown": 2.81, "session_start_equity": 1210140,
            "revision": 0}


def event(state, title, detail, color="muted"):
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    state["activity"].insert(0, [ts, title, detail, color])
    del state["activity"][200:]


def equity(state):
    return state["settings"]["capital"] + state["initial_other_pnl"] + sum(
        p["pnl"] for p in state["positions"] + state["closed"])


def snapshot(state):
    state["equity"] = round(equity(state), 2)
    state["pnl"] = round(state["equity"] - state["settings"]["capital"], 2)
    state["today_pnl"] = round(state["equity"] - state["session_start_equity"], 2)
    state["available"] = round(state["equity"] - sum(p["margin"] for p in state["positions"]), 2)
    state["current_drawdown"] = round(max(0, (state["peak_equity"]-state["equity"])/state["peak_equity"]*100), 4)
    return state


def number(value, low, high, label, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be numeric")
    if not math.isfinite(value) or not low <= value <= high or (integer and value != int(value)):
        raise ValueError(f"{label} out of range")
    return int(value) if integer else float(value)


def validate_settings(data):
    if not isinstance(data, dict):
        raise ValueError("Settings must be an object")
    if set(data) != set(DEFAULTS):
        raise ValueError("Unsupported or missing settings")
    out = dict(capital=number(data["capital"], 10000, 100000000, "capital", True),
               sessions=number(data["sessions"], 1, 30, "sessions", True),
               dd=number(data["dd"], 1, 20, "drawdown"),
               loss=number(data["loss"], .5, 10, "daily loss"))
    if data["profile"] not in ("Balanced competition", "Conservative", "Aggressive"):
        raise ValueError("Unknown risk profile")
    out["profile"] = data["profile"]
    for key in ("overnight", "dynamic", "trailing"):
        if type(data[key]) is not bool:
            raise ValueError(f"{key} must be boolean")
        out[key] = data[key]
    return out


def close(state, p, reason):
    state["positions"].remove(p)
    state["closed"].append({**p, "reason": reason})
    event(state, p["sym"]+" · Demo exit", f"{reason}; P&L {p['pnl']:+,.0f} points", "green" if p["pnl"] >= 0 else "red")


def risk_check(state):
    value = equity(state)
    state["peak_equity"] = max(value, state["peak_equity"])
    dd = max(0, (state["peak_equity"]-value)/state["peak_equity"]*100)
    state["max_drawdown"] = max(dd, state["max_drawdown"])
    daily_loss = max(0, (state["session_start_equity"]-value)/state["session_start_equity"]*100)
    if dd >= state["settings"]["dd"] or daily_loss >= state["settings"]["loss"]:
        state["running"] = False
        for p in list(state["positions"]):
            close(state, p, "Portfolio risk threshold")
        event(state, "Risk halt", "Simulated baskets closed; demo paused.", "red")
        return False
    return True


def replay_step(state):
    """Deterministic fictional P&L changes, not market data or historical returns."""
    if not state["running"]:
        raise ValueError("Start the demo before stepping")
    if not state["positions"]:
        raise ValueError("No open demo baskets to replay")
    moves = ((2200, 600, -400), (-1800, -450, 250), (5500, 1200, 900),
             (-7000, -4200, -2500), (500, 2800, 1200), (-15000, -9000, -6500))
    changes = moves[state["step"] % len(moves)]
    state["step"] += 1
    for p in list(state["positions"]):
        p["pnl"] += changes[p["id"]-1]
        p["peak"] = max(p["peak"], p["pnl"])
        trailing = state["settings"]["trailing"] and p["peak"] >= 10000 and p["pnl"] <= .7*p["peak"]
        reason = ("Target reached" if p["pnl"] >= p["target"] else
                  "Stop reached" if p["pnl"] <= p["stop"] else "Trailing profit floor" if trailing else None)
        if reason:
            close(state, p, reason)
    event(state, "Replay step", "Fictional basket P&L updated; exit conditions evaluated.")
    risk_check(state)


def apply(state, action, payload):
    if state.get("mode") != "DEMO" or not isinstance(payload, dict):
        raise ValueError("Only isolated demo state is supported")
    allowed = {"start", "pause", "exit", "exit_all", "settings", "engines", "step", "reset"}
    if action not in allowed:
        raise ValueError("Unsupported action; real execution is disabled")
    if action == "start":
        if risk_check(state):
            state["running"] = True
            event(state, "Demo started", "Replay mode only; no orders sent.")
    elif action == "pause":
        state["running"] = False
        event(state, "Demo paused", "Replay paused.")
    elif action == "exit":
        pid = number(payload.get("id"), 1, 999999, "position id", True)
        p = next((x for x in state["positions"] if x["id"] == pid), None)
        if p is None:
            raise ValueError("Position is not open")
        close(state, p, "Manual demo exit")
    elif action == "exit_all":
        if payload.get("confirm") != "EXIT_DEMO":
            raise ValueError("Explicit demo exit confirmation required")
        for p in list(state["positions"]):
            close(state, p, "Manual demo exit all")
        state["running"] = False
    elif action == "settings":
        clean = validate_settings(payload)
        if clean["capital"] != state["settings"]["capital"] and (state["positions"] or state["closed"] or state["step"]):
            raise ValueError("Starting capital cannot change while the demo ledger contains trades")
        state["settings"] = clean
        event(state, "Demo settings saved", "Risk profile updated.")
        risk_check(state)
    elif action == "engines":
        values = payload.get("enabled")
        if not isinstance(values, list) or len(values) != ENGINE_COUNT or any(type(x) is not bool for x in values):
            raise ValueError("Invalid engine selection")
        state["enabled"] = values
        event(state, "Engine preferences saved", "Preferences only; automatic entry engines not connected.")
    elif action == "step":
        replay_step(state)
    elif action == "reset":
        if payload.get("confirm") != "RESET_DEMO":
            raise ValueError("Explicit demo reset confirmation required")
        revision = state["revision"]
        state.clear()
        state.update(seed())
        state["revision"] = revision
        event(state, "Demo reset", "Fictional positions restored.")
    state["revision"] += 1
    return snapshot(state)


def access(path, action=None, payload=None):
    """One DB and transactional lock, isolated from existing IIFL bot tables."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS alpha_demo (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL)")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT state FROM alpha_demo WHERE id=1").fetchone()
        state = json.loads(row[0]) if row else seed()
        if action:
            state = apply(state, action, payload if payload is not None else {})
        else:
            state = snapshot(state)
        conn.execute("INSERT INTO alpha_demo VALUES(1,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                     (json.dumps(state, allow_nan=False),))
        conn.commit()
        return state
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def liquidity(quote, max_spread_pct=1.0):
    """A conservative quote-only gate; never a buy/sell signal."""
    def positive(key):
        v = quote.get(key)
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0
    if not all(positive(k) for k in ("ltp", "volume", "best_bid", "best_ask", "best_bid_qty", "best_ask_qty")):
        return {"status": "BLOCKED", "reason": "Missing price, volume or two-sided depth", "spread_pct": None}
    bid, ask = quote["best_bid"], quote["best_ask"]
    if ask < bid:
        return {"status": "BLOCKED", "reason": "Crossed quote", "spread_pct": None}
    spread = 100*(ask-bid)/((bid+ask)/2)
    if spread > max_spread_pct:
        return {"status": "BLOCKED", "reason": "Wide spread", "spread_pct": round(spread, 4)}
    return {"status": "QUOTE CHECK PASSED", "reason": "Two-sided quote present; freshness, relative volume and strategy checks still required", "spread_pct": round(spread,4)}
