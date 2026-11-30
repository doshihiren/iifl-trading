"""SBC Swing Bot page (/iifl/sbc-swing) – live view of the PAPER bot.

GET  /iifl/api/sbc-swing/state     heartbeat, P&L summary, lots, orders, events, settings
POST /iifl/api/sbc-swing/pause     {"paused": true|false}  – stop / allow NEW buys
POST /iifl/api/sbc-swing/params    {"params": {...}}       – change settings (bot reads them every poll)
POST /iifl/api/sbc-swing/reset     {"confirm": "RESET"}    – wipe PAPER lots/orders/events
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
    lots = bot.open_lots()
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
        "mode": bot.MODE, "heartbeat": hb, "quote_age_sec": age, "paused": bool(bot.get_state("paused", False)),
        "summary": bot.summary(price), "lots": lots,
        "closed": db.rows("SELECT * FROM swing_lots WHERE open_qty=0 ORDER BY id DESC LIMIT 200"),
        "orders": db.rows("SELECT * FROM swing_orders ORDER BY id DESC LIMIT 200"),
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
        for t in ("swing_lots", "swing_orders", "swing_events"):
            c.execute(f"DELETE FROM {t} WHERE 1=1" if t == "swing_events" else f"DELETE FROM {t} WHERE mode='PAPER'")
    bot.event("RESET", "Paper lots, orders and log cleared")
    return jsonify({"status": "Ok", "result": True})
