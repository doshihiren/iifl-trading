"""Awelion Alpha routes under existing IIFL authentication; demo only."""
import hmac
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request, send_from_directory, session

import alpha_engine
import alpha_paper
import config

bp = Blueprint("alpha", __name__, url_prefix="/iifl")
ROOT = Path(__file__).resolve().parent


def _db():
    return os.path.join(config.DATA_DIR, "alpha-demo.sqlite3")


def _paper_db():
    # Must be the same file the worker writes (see alpha_worker.PAPER_DB).
    return os.getenv("ALPHA_PAPER_DB", "/root/iifl-alpha-runtime/alpha-paper.sqlite3")


def _error(message, code=400):
    return jsonify(status="error", message=message), code


@bp.before_request
def guard():
    if session.get("dashboard_authenticated") is not True:
        return _error("Dashboard login required", 401)
    if request.method != "GET":
        token = session.get("alpha_csrf", "")
        header = request.headers.get("X-Alpha-CSRF", "")
        if not token or not hmac.compare_digest(token, header):
            return _error("Invalid CSRF token", 403)


@bp.after_request
def no_cache(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.get("/alpha")
def page():
    return send_from_directory(ROOT / "templates", "alpha.html")


@bp.get("/api/alpha/state")
def state():
    if "alpha_csrf" not in session:
        session["alpha_csrf"] = secrets.token_urlsafe(32)
    return jsonify(status="Ok", result=alpha_paper.access(_paper_db()), csrf=session["alpha_csrf"])


@bp.post("/api/alpha/action")
def action():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("action"), str):
        return _error("Invalid action")
    try:
        return jsonify(status="Ok", result=alpha_paper.access(_paper_db(), lambda s: alpha_paper.action(s, body["action"], body.get("payload", {}))))
    except (ValueError, TypeError) as exc:
        return _error(str(exc))


@bp.get("/api/alpha/report")
def report():
    """Per-strategy report, every fill and the go-live readiness check (read-only)."""
    import alpha_report
    try:
        brokerage = min(100.0, max(0.0, float(request.args.get("brokerage", 20))))
    except ValueError:
        brokerage = 20.0
    return jsonify(status="Ok", result=alpha_report.build(alpha_paper.access(_paper_db()), brokerage))


@bp.get("/api/alpha/fills.csv")
def fills_csv():
    import csv
    import io
    import alpha_report
    rep = alpha_report.build(alpha_paper.access(_paper_db()), 20.0)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Time (IST)", "Trade #", "Strategy", "Variant", "Instrument", "Side", "Qty", "Lots", "Price", "Value", "Note"])
    for f in rep["fills"]:
        w.writerow([f["time"], f["trade"], f["strategy"], f["variant"] or "", f["instrument"], f["side"], f["qty"],
                    f["lots"] or "", f["price"], f["value"], f["note"]])
    w.writerow([])
    w.writerow(["Trade #", "Strategy", "Instrument", "Opened", "Closed", "Hold min", "Paper P&L", "Est. charges", "Net", "Exit reason"])
    for t in rep["trades"]:
        w.writerow([t["n"], t["strategy"], t["sym"], t["opened"], t["closed"], t["hold_min"], t["pnl"],
                    "" if t["charges"] is None else t["charges"], t["net"], t["reason"]])
    resp = current_app.response_class(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = "attachment; filename=alpha-trades-and-fills.csv"
    return resp


@bp.get("/api/alpha/bridge")
def bridge():
    """Read-only metadata from existing bot system. Never mutate existing bots."""
    import db
    from bot_store import list_bots
    broker_state = db.get_runtime("broker_session") or {}
    heartbeat = db.get_runtime("worker_heartbeat") or {}
    bots = list_bots()
    return jsonify(status="Ok", result={
        "broker_session": broker_state.get("state", "UNVERIFIED"),
        "worker_heartbeat": heartbeat.get("at"),
        "paper_bots": sum(str(b.get("mode", "")).upper()=="PAPER" for b in bots),
        "live_bots": sum(str(b.get("mode", "")).upper()=="LIVE" for b in bots),
        "alpha_execution": "LOCAL_PAPER_ONLY",
        "competition_api_verified": False,
    })


@bp.get("/api/alpha/quote")
def quote():
    """Explicit read-only IIFL quote check. Raw broker responses/tokens never returned."""
    symbol = request.args.get("symbol", "").strip().upper()
    exchange = request.args.get("exchange", "NSEEQ")
    if not re.fullmatch(r"[A-Z0-9&_. -]{1,40}", symbol):
        return _error("Invalid symbol")
    if exchange not in {"NSEEQ", "NSEFO", "BSEEQ", "BSEFO", "NSECD"}:
        return _error("Unsupported exchange code")
    from instruments import find_instrument, InstrumentLookupError
    from market_data import market_quote
    from svie_data import parse_quote
    try:
        instrument = find_instrument(symbol, exchange=exchange)
        status, body = market_quote(instrument["instrumentId"], exchange=exchange)
        if status in (401, 403):
            return _error("IIFL session unavailable or expired", 424)
        if status != 200:
            return _error("IIFL quote unavailable", 502)
        parsed = parse_quote(body)
        fields = {key: parsed.get(key) for key in
                  ("ltp", "volume", "best_bid", "best_ask", "best_bid_qty", "best_ask_qty")}
        result = {"symbol": symbol, "exchange": exchange, "quote": fields,
                  "liquidity": alpha_engine.liquidity(fields),
                  "received_at": datetime.now(timezone.utc).isoformat(),
                  "source": "Existing IIFL market-data API; exchange quote timestamp unverified"}
        return jsonify(status="Ok", result=result)
    except InstrumentLookupError:
        return _error("Instrument not found in configured exchange", 404)
    except Exception:
        return _error("Quote could not be read from IIFL", 502)
