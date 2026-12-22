"""SBC Swing Bot page (/iifl/sbc-swing) – live view of the PAPER bot.

GET  /iifl/api/sbc-swing/state     heartbeat, P&L summary, lots, orders, events, settings
POST /iifl/api/sbc-swing/pause     {"paused": true|false}  – stop / allow NEW buys
POST /iifl/api/sbc-swing/params    {"params": {...}}       – change settings (bot reads them every poll)
POST /iifl/api/sbc-swing/reset     {"confirm": "RESET"}    – wipe PAPER lots/orders/events
POST /iifl/api/sbc-swing/live      {"on": true, "confirm": "LIVE"} | {"on": false} – Go LIVE switch
POST /iifl/api/sbc-swing/cancel-all                         – cancel every working LIVE order
"""

from datetime import datetime

from flask import Blueprint, jsonify, render_template, request

import db
import swing_bot as bot

bp = Blueprint("sbc_swing", __name__)


def _err(msg, code=400):
    return jsonify({"status": "error", "message": msg}), code


@bp.route("/iifl/sbc-swing")
def page():
    return render_template("sbc_swing.html")


@bp.route("/iifl/api/sbc-swing/state")
def state():
    bot.ensure_schema()
    hb = bot.get_state("heartbeat") or {}
    price = hb.get("ltp")
    mode = bot.current_mode()
    lots = bot.open_lots(mode)
    for l in lots:
        l["mtm"] = round(l["open_qty"] * (price - l["entry"]), 2) if price else None
        l["to_target_pct"] = round((l["target"] / price - 1) * 100, 2) if price else None
    age = None
    if hb.get("ts"):
        try:
            age = max(0, int((datetime.now(bot.IST).replace(tzinfo=None) -
                       datetime.strptime(hb["ts"], "%Y-%m-%d %H:%M:%S")).total_seconds()))
        except ValueError:
            pass
    return jsonify({"status": "Ok", "result": {
        "mode": mode, "live_requested": bool(bot.get_state("live_mode", False)), "live_gate": bot.live_gate(),
        "recon": bot.get_state("recon"), "halted": bool(bot.get_state("halted", False)),
        "heartbeat": hb, "quote_age_sec": age, "paused": bool(bot.get_state("paused", False)),
        "summary": bot.summary(price, mode), "lots": lots,
        "closed": db.rows("SELECT * FROM swing_lots WHERE open_qty=0 AND mode=? ORDER BY id DESC LIMIT 200", (mode,)),
        "orders": db.rows("SELECT * FROM swing_orders WHERE mode=? ORDER BY id DESC LIMIT 200", (mode,)),
        "events": db.rows("SELECT * FROM swing_events ORDER BY id DESC LIMIT 300"),
        "params": bot.params(), "defaults": bot.BOT_DEFAULTS,
    }})


@bp.route("/iifl/api/sbc-swing/pause", methods=["POST"])
def pause():
    bot.ensure_schema()
    paused = bool((request.get_json(silent=True) or {}).get("paused"))
    bot.set_state("paused", paused)
    bot.event("PAUSE" if paused else "RESUME", "New buys paused from the dashboard" if paused
              else "New buys allowed again from the dashboard")
    return jsonify({"status": "Ok", "result": {"paused": paused}})


@bp.route("/iifl/api/sbc-swing/params", methods=["POST"])
def set_params():
    bot.ensure_schema()
    try:
        clean = bot.validate_params((request.get_json(silent=True) or {}).get("params"))
    except (ValueError, TypeError) as e:
        return _err(str(e))
    bot.set_state("params", clean)
    bot.event("SETTINGS", "Settings changed: " + ", ".join(f"{k}={v}" for k, v in clean.items()) if clean
              else "Settings reset to defaults")
    return jsonify({"status": "Ok", "result": bot.params()})


@bp.route("/iifl/api/sbc-swing/reset", methods=["POST"])
def reset():
    if (request.get_json(silent=True) or {}).get("confirm") != "RESET":
        return _err("Send confirm=RESET")
    bot.ensure_schema()
    with db.tx() as c:
        for t in ("swing_lots", "swing_orders", "swing_events", "swing_reverse"):
            c.execute(f"DELETE FROM {t} WHERE 1=1" if t == "swing_events" else f"DELETE FROM {t} WHERE mode='PAPER'")
    bot.event("RESET", "Paper lots, orders and log cleared")
    return jsonify({"status": "Ok", "result": True})


@bp.route("/iifl/api/sbc-swing/live", methods=["POST"])
def live():
    """Go LIVE needs the typed word LIVE; switching back to PAPER needs nothing."""
    bot.ensure_schema()
    body = request.get_json(silent=True) or {}
    on = bool(body.get("on"))
    if on and body.get("confirm") != "LIVE":
        return _err("Type LIVE to confirm real orders")
    bot.set_state("live_mode", on)
    gate = bot.live_gate()
    bot.event("LIVE_SWITCH", ("Go LIVE switched ON" + (f" – still PAPER because: {'; '.join(gate)}" if gate else
                              " – real IIFL orders from the next quote")) if on else "Go LIVE switched OFF – back to PAPER")
    return jsonify({"status": "Ok", "result": {"live_requested": on, "mode": bot.current_mode(), "live_gate": gate}})


@bp.route("/iifl/api/sbc-swing/cancel-all", methods=["POST"])
def cancel_all():
    """The bot loop cancels every working LIVE order at IIFL within a second."""
    bot.ensure_schema()
    bot.set_state("cancel_all", True)
    bot.set_state("halted", True)
    bot.set_state("paused", True)
    bot.event("HALT", "Cancel all pressed: every working LIVE order is being cancelled and NO new LIVE orders "
                      "(buys or target sells) will be sent until Resume")
    return jsonify({"status": "Ok", "result": True})


@bp.route("/iifl/api/sbc-swing/resume", methods=["POST"])
def resume():
    """Lift the cancel-all halt: target sells are re-placed; buys stay paused until 'Allow new buys'."""
    bot.ensure_schema()
    bot.set_state("halted", False)
    bot.event("RESUME", "Halt lifted: LIVE target sells will be re-placed. New buys stay paused until 'Allow new buys'.")
    return jsonify({"status": "Ok", "result": True})
