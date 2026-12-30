import os
import threading
import hashlib
import json
import requests

from flask import Flask, request, redirect, jsonify, render_template, session, url_for
from dotenv import load_dotenv

from networking import force_ipv6

load_dotenv("/root/iifl/.env")
force_ipv6()

from instruments import InstrumentLookupError, find_instrument
from market_data import MarketDataError, historical_candles, market_quote
from orders import LiveTradingDisabled, build_sbc_test_order, place_sbc_test_order
from bot_store import add_bot, get_bot, list_bots, remove_bot, list_trades, update_bot
import config
import db
import market_calendar
import reports
import backtest
import candles as candle_store
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

db.init_db()

app = Flask(__name__)


def _load_secret_key():
    key = os.getenv("FLASK_SECRET_KEY")
    if key:
        return key
    # Persist a generated key so logins survive restarts and Gunicorn workers agree.
    path = os.path.join(config.DATA_DIR, "flask_secret")
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        key = os.urandom(32).hex()
        os.makedirs(config.DATA_DIR, exist_ok=True)
        with open(path, "w") as f:
            f.write(key)
        os.chmod(path, 0o600)
        return key


app.secret_key = _load_secret_key()

DASHBOARD_USERNAME = os.getenv("DASHBOARD_USERNAME", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD")


def dashboard_authenticated():
    return session.get("dashboard_authenticated") is True


@app.before_request
def protect_iifl_dashboard():
    path = request.path

    if not path.startswith("/iifl"):
        return None

    public_paths = {
        "/iifl/auth/login",
        "/iifl/callback",
    }

    if path in public_paths:
        return None

    if dashboard_authenticated():
        return None

    if path == "/iifl/" or path == "/iifl":
        return redirect(url_for("dashboard_login"))

    return jsonify({
        "status": "error",
        "message": "Dashboard login required"
    }), 401


@app.route("/iifl/auth/login", methods=["GET", "POST"])
def dashboard_login():
    if dashboard_authenticated():
        return redirect("/iifl/")

    error = None

    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")

        if not DASHBOARD_PASSWORD:
            error = "Dashboard password is not configured on the server."
        elif username == DASHBOARD_USERNAME and password == DASHBOARD_PASSWORD:
            session.clear()
            session["dashboard_authenticated"] = True
            session.permanent = True
            return redirect("/iifl/")
        else:
            error = "Invalid username or password."

    return render_template("login.html", error=error)


@app.route("/iifl/auth/logout", methods=["POST"])
def dashboard_logout():
    session.clear()
    return redirect(url_for("dashboard_login"))


@app.route("/iifl/")
def dashboard():
    return render_template("dashboard.html", dashboard_username=DASHBOARD_USERNAME)


API_KEY = os.getenv("IIFL_API_KEY")
API_SECRET = os.getenv("IIFL_API_SECRET")
CLIENT_ID = os.getenv("IIFL_CLIENT_ID")
APP_KEY = os.getenv("IIFL_APP_KEY")

REDIRECT_URL = os.getenv(
    "IIFL_REDIRECT_URL",
    "https://aweliontech.com/iifl/callback"
)

IIFL_BASE_URL = os.getenv(
    "IIFL_BASE_URL",
    "https://api.iiflcapital.com"
)

SESSION_FILE = "/root/iifl/iifl_session.json"


def save_session(data):
    with open(SESSION_FILE, "w") as f:
        json.dump(data, f, indent=2)

    os.chmod(SESSION_FILE, 0o600)


def load_session():
    if not os.path.exists(SESSION_FILE):
        return None

    try:
        with open(SESSION_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return None


@app.route("/iifl/login")
def login():

    if not APP_KEY:
        return jsonify({
            "status": "error",
            "message": "IIFL_APP_KEY is not configured"
        }), 500

    login_url = (
        "https://markets.iiflcapital.com/"
        "?v=1"
        f"&appkey={APP_KEY}"
        f"&redirecturl={REDIRECT_URL}"
    )

    return redirect(login_url)


@app.route("/iifl/callback")
def callback():

    auth_code = request.args.get("authCode") or request.args.get("authcode")
    callback_client_id = request.args.get("clientId") or request.args.get("clientid")

    if not auth_code:
        return jsonify({
            "status": "error",
            "message": "authCode was not received",
            "parameters": list(request.args.keys())
        }), 400

    if not callback_client_id:
        return jsonify({
            "status": "error",
            "message": "clientId was not received"
        }), 400

    if not API_SECRET:
        return jsonify({
            "status": "error",
            "message": "IIFL_API_SECRET is not configured"
        }), 500

    # IIFL documentation:
    # SHA256(clientId + authCode + apiSecret)

    raw = (
        callback_client_id
        + auth_code
        + API_SECRET
    )

    checksum = hashlib.sha256(
        raw.encode("utf-8")
    ).hexdigest()

    # Exchange checksum for userSession
    url = f"{IIFL_BASE_URL}/v1/getusersession"

    payload = {
        "checkSum": checksum
    }

    try:
        response = requests.post(
            url,
            json=payload,
            timeout=20
        )

        try:
            result = response.json()
        except Exception:
            result = {
                "status": "error",
                "http_status": response.status_code,
                "raw_response": response.text
            }

        if response.status_code != 200:
            return jsonify({
                "status": "error",
                "message": "IIFL session request failed",
                "http_status": response.status_code,
                "response": result
            }), 424

        user_session = result.get("userSession")

        if result.get("status") != "Ok" or not user_session:
            return jsonify({
                "status": "error",
                "message": "IIFL did not return a userSession",
                "response": result
            }), 401

        save_session({
            "client_id": callback_client_id,
            "user_session": user_session
        })
        db.set_runtime("broker_session", {
            "state": "CONNECTED",
            "detail": "new login",
            "checked_at": db.now_utc(),
        })
        db.add_event("BROKER_LOGIN", "New IIFL session saved from dashboard login")

        return """
        <html>
        <head>
            <title>IIFL Login Successful</title>
        </head>
        <body>
            <h2>IIFL authentication successful</h2>
            <p>Trading API session created successfully.</p>
            <p>Taking you back to the dashboard…</p>
            <script>setTimeout(function(){location.href='/iifl/'},1500)</script>
        </body>
        </html>
        """

    except Exception as e:

        return jsonify({
            "status": "error",
            "message": "Exception while creating IIFL session",
            "error": str(e)
        }), 500


@app.route("/iifl/status")
def status():

    session = load_session()

    return jsonify({
        "broker": "IIFL",
        "callback_configured": bool(REDIRECT_URL),
        "app_key_configured": bool(APP_KEY),
        "api_key_configured": bool(API_KEY),
        "session_file_exists": bool(session),
        "session_available": bool(
            session and session.get("user_session")
        )
    })


@app.route("/iifl/profile")
def profile():

    session = load_session()

    if not session or not session.get("user_session"):
        return jsonify({
            "status": "error",
            "message": "IIFL session not available. Login first."
        }), 401

    token = session["user_session"]

    try:

        response = requests.get(
            f"{IIFL_BASE_URL}/v1/profile",
            headers={
                "Authorization": f"Bearer {token}"
            },
            timeout=20
        )

        return (
            response.text,
            response.status_code,
            {
                "Content-Type": "application/json"
            }
        )

    except Exception as e:

        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500


@app.route("/iifl/limits")
def limits():

    session = load_session()

    if not session or not session.get("user_session"):
        return jsonify({
            "status": "error",
            "message": "IIFL session not available. Login first."
        }), 401

    token = session["user_session"]

    try:

        response = requests.get(
            f"{IIFL_BASE_URL}/v1/limits",
            headers={
                "Authorization": f"Bearer {token}"
            },
            timeout=20
        )

        return (
            response.text,
            response.status_code,
            {
                "Content-Type": "application/json"
            }
        )

    except Exception as e:

        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500


@app.route("/iifl/instruments/<symbol>")
def instrument_lookup(symbol):
    try:
        instrument = find_instrument(symbol, exchange=request.args.get("exchange", "NSEEQ"))
        return jsonify({
            "status": "Ok",
            "message": "Success",
            "result": instrument
        })
    except InstrumentLookupError as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 404
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 424


@app.route("/iifl/market/quote")
def market_quote_route():
    symbol = request.args.get("symbol", "SBC")
    exchange = request.args.get("exchange", "NSEEQ")

    try:
        instrument = find_instrument(symbol, exchange=exchange)
        http_status, result = market_quote(
            instrument_id=instrument["instrumentId"],
            exchange=exchange,
        )
        if http_status in (401, 403):
            return jsonify({
                "status": "error",
                "message": "IIFL login has expired. Click 'Login to IIFL' on the dashboard, then try again.",
            }), 424
        return jsonify({
            "status": "forwarded",
            "symbol": symbol.upper(),
            "instrument": {
                "instrumentId": instrument.get("instrumentId"),
                "tradingSymbol": instrument.get("tradingSymbol"),
                "exchange": instrument.get("exchange"),
                "tickSize": _tick_size(instrument),
            },
            "iifl_http_status": http_status,
            "iifl_response": result,
        }), http_status
    except InstrumentLookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/iifl/market/candles")
def market_candles_route():
    symbol = request.args.get("symbol", "SBC")
    exchange = request.args.get("exchange", "NSEEQ")
    timeframe = request.args.get("timeframe", "1m")
    from_date = request.args.get("from")
    to_date = request.args.get("to")

    if not from_date or not to_date:
        return jsonify({
            "status": "error",
            "message": "Both from and to are required in DD-Mon-YYYY format."
        }), 400

    try:
        instrument = find_instrument(symbol, exchange=exchange)
        http_status, result = historical_candles(
            instrument_id=instrument["instrumentId"],
            exchange=exchange,
            timeframe=timeframe,
            from_date=from_date,
            to_date=to_date,
        )
        return jsonify({
            "status": "forwarded",
            "symbol": symbol.upper(),
            "timeframe": timeframe,
            "instrument": {
                "instrumentId": instrument.get("instrumentId"),
                "tradingSymbol": instrument.get("tradingSymbol"),
                "exchange": instrument.get("exchange"),
            },
            "iifl_http_status": http_status,
            "iifl_response": result,
        }), http_status
    except InstrumentLookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 404
    except MarketDataError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/iifl/orders/test/sbc", methods=["GET"])
def sbc_test_order_preview():
    return jsonify({
        "status": "Ok",
        "message": "Preview only. No order has been sent.",
        "result": build_sbc_test_order()
    })


@app.route("/iifl/orders/test/sbc", methods=["POST"])
def sbc_test_order_execute():
    body = request.get_json(silent=True) or {}

    if body.get("confirm") != "PLACE_SBC_1_SHARE":
        return jsonify({
            "status": "error",
            "message": "Explicit confirmation required.",
            "required_confirm": "PLACE_SBC_1_SHARE"
        }), 400

    try:
        http_status, result = place_sbc_test_order()
        return jsonify({
            "status": "forwarded",
            "iifl_http_status": http_status,
            "iifl_response": result
        }), http_status
    except LiveTradingDisabled as e:
        return jsonify({
            "status": "blocked",
            "message": str(e)
        }), 403
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500


def _tick_size(instrument):
    for key in ("tickSize", "tick_size", "ticksize"):
        value = instrument.get(key)
        try:
            if value not in (None, "") and float(value) > 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    return 0.05


ACTIVE_ORDER_STATES = ("SUBMITTING", "SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN")


def _bot_summary(bot):
    lots = db.rows(
        "SELECT quantity, entry_price FROM trades WHERE bot_id=? AND status IN ('OPEN','EXIT_SUBMITTED')",
        (bot["bot_id"],))
    pending = db.scalar(
        "SELECT COUNT(*) FROM orders WHERE bot_id=? AND state IN (?,?,?,?)",
        (bot["bot_id"], *ACTIVE_ORDER_STATES))
    bot = dict(bot)
    bot["open_positions"] = len(lots)
    bot["open_qty"] = sum(int(l["quantity"]) for l in lots)
    bot["deployed_capital"] = round(sum(float(l["entry_price"]) * int(l["quantity"]) for l in lots), 2)
    bot["pending_orders"] = int(pending or 0)

    # Read-only exit diagnostics for the dashboard. This never submits an order.
    open_lots = db.rows(
        "SELECT id, status, target_price, next_exit_at, exit_order_id, exit_signal FROM trades "
        "WHERE bot_id=? AND status IN ('OPEN','EXIT_SUBMITTED') ORDER BY id",
        (bot["bot_id"],))
    ltp = float(bot["last_ltp"]) if bot.get("last_ltp") not in (None, "") else None
    swing_bot = bot.get("strategy") == "SWING"
    if swing_bot:
        target_matched = [t for t in open_lots if t["status"] == "OPEN" and t.get("exit_signal")]
    else:
        target_matched = [t for t in open_lots if t["status"] == "OPEN" and ltp is not None
                          and ltp >= float(t["target_price"])]
    sell_pending = int(db.scalar(
        f"SELECT COUNT(*) FROM orders WHERE bot_id=? AND side='SELL' "
        f"AND state IN ({','.join('?'*len(ACTIVE_ORDER_STATES))})",
        (bot["bot_id"], *ACTIVE_ORDER_STATES)) or 0)
    if not open_lots:
        exit_check = "No open positions"
    elif sell_pending:
        exit_check = f"{sell_pending} SELL order(s) pending at broker"
    elif target_matched:
        exit_check = (f"Swing exit signal: {target_matched[0]['exit_signal']}" if swing_bot
                      else f"{len(target_matched)} target(s) matched")
        if bot.get("last_error"):
            exit_check += f" • {bot['last_error']}"
    else:
        exit_check = "Swing: holding until RSI exit / max days" if swing_bot else "Waiting for target"
        if bot.get("last_error") and ("Exit" in str(bot["last_error"]) or "sell" in str(bot["last_error"]).lower()):
            exit_check += f" • {bot['last_error']}"
    bot["exit_check"] = exit_check
    bot["targets_matched"] = len(target_matched)
    bot["sell_orders_pending"] = sell_pending

    bot["batch_bought"] = int(db.scalar(
        "SELECT COUNT(*) FROM orders WHERE bot_id=? AND side='BUY' AND batch_no=? "
        "AND state IN ('FILLED',?,?,?,?)",
        (bot["bot_id"], int(bot.get("batch_no") or 1), *ACTIVE_ORDER_STATES)) or 0)

    ready = db.get_runtime(f"entry_ready:{bot['bot_id']}") or {}
    age = _age_seconds(ready.get("generated_at"))
    bot["entry_ready"] = bool(
        bot.get("mode") == "LIVE"
        and ready.get("ready")
        and age is not None
        and age <= 90
    )
    bot["entry_ready_qty"] = int(ready.get("qty") or 0) if bot["entry_ready"] else 0
    bot["entry_ready_rsi"] = ready.get("rsi") if bot["entry_ready"] else None
    bot["entry_ready_ltp"] = ready.get("ltp") if bot["entry_ready"] else None
    # Last automatic BUY signal (shown for 15 minutes)
    auto = bool(ready.get("auto")) and age is not None and age <= 900
    bot["entry_auto"] = {"rsi": ready.get("rsi"), "volume_ratio": ready.get("volume_ratio"),
                         "slot": ready.get("slot")} if auto else None
    bot["entry_confirm_mode"] = bool(config.LIVE_ENTRY_REQUIRE_CONFIRM)
    return bot


def _batch_settings(body):
    """Validate batch fields. Returns (batch_size, rebuy_dip_pct) or raises ValueError."""
    try:
        size = int(body.get("batch_size", 0) or 0)
        dip = float(body.get("rebuy_dip_pct", 0) or 0)
    except (TypeError, ValueError):
        raise ValueError("Invalid batch settings")
    if size < 0:
        raise ValueError("Max buys per batch cannot be negative")
    if not 0 <= dip <= 50:
        raise ValueError("Re-buy drop % must be between 0 and 50")
    return size, dip


def _indicator_settings(body):
    """0/blank disables a condition. RSI is 0..100; volume values are min x average."""
    def num(name):
        raw = body.get(name, 0)
        if raw in (None, ""):
            return 0.0
        return float(raw)

    try:
        entry_rsi = num("entry_rsi_max")
        exit_rsi = num("exit_rsi_min")
        entry_vol = num("entry_volume_min")
        exit_vol = num("exit_volume_min")
    except (TypeError, ValueError):
        raise ValueError("Invalid RSI / Volume settings")

    for name, value in (("Entry RSI", entry_rsi), ("Exit RSI", exit_rsi)):
        if value < 0 or value > 100:
            raise ValueError(f"{name} must be 0 to 100")
    for name, value in (("Entry Volume", entry_vol), ("Exit Volume", exit_vol)):
        if value < 0:
            raise ValueError(f"{name} cannot be negative")

    return entry_rsi, exit_rsi, entry_vol, exit_vol


@app.route("/iifl/api/bots", methods=["GET"])
def api_bots_list():
    return jsonify({
        "status": "Ok",
        "result": [_bot_summary(b) for b in list_bots()]
    })


@app.route("/iifl/api/bots", methods=["POST"])
def api_bots_save():
    body = request.get_json(silent=True) or {}

    symbol = str(body.get("symbol", "")).strip().upper()
    if not symbol:
        return jsonify({"status": "error", "message": "symbol is required"}), 400

    try:
        instrument = find_instrument(symbol, exchange="NSEEQ")
    except InstrumentLookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 404

    try:
        quantity = int(body.get("qty", 1))
        target = float(body.get("target", 1.0))
        maxpos = int(body.get("maxpos", 10))
        capital = float(body.get("capital", 100000))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid numeric bot settings"}), 400

    timeframe = str(body.get("timeframe", "15m")).lower()
    if timeframe not in {"1m", "5m", "15m"}:
        return jsonify({"status": "error", "message": "timeframe must be 1m, 5m or 15m"}), 400

    mode = str(body.get("mode", "LIVE")).upper()
    if mode not in {"PAPER", "LIVE"}:
        return jsonify({"status": "error", "message": "mode must be LIVE"}), 400

    product = str(body.get("product", "DELIVERY")).upper()
    if product not in {"DELIVERY", "INTRADAY"}:
        return jsonify({"status": "error", "message": "Invalid product"}), 400

    if quantity <= 0 or target <= 0 or maxpos <= 0 or capital <= 0:
        return jsonify({"status": "error", "message": "Bot settings must be greater than zero"}), 400

    try:
        qty_random_pct = float(body.get("qty_random_pct", 10))
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid qty random %"}), 400
    if not 0 <= qty_random_pct <= 50:
        return jsonify({"status": "error", "message": "Qty random % must be between 0 and 50"}), 400
    try:
        batch_size, rebuy_dip_pct = _batch_settings(body)
        entry_rsi_max, exit_rsi_min, entry_volume_min, exit_volume_min = _indicator_settings(body)
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400

    saved = add_bot({
        "symbol": symbol,
        "tradingSymbol": instrument.get("tradingSymbol"),
        "instrumentId": str(instrument.get("instrumentId")),
        "exchange": instrument.get("exchange", "NSEEQ"),
        "tick_size": _tick_size(instrument),
        "mode": mode,
        "qty": quantity,
        "qty_random_pct": qty_random_pct,
        "entry_rsi_max": entry_rsi_max,
        "exit_rsi_min": exit_rsi_min,
        "entry_volume_min": entry_volume_min,
        "exit_volume_min": exit_volume_min,
        "batch_size": batch_size,
        "rebuy_dip_pct": rebuy_dip_pct,
        "target": target,
        "timeframe": timeframe,
        "product": product,
        "maxpos": maxpos,
        "capital": capital,
        "status": "READY"
    })
    db.add_event("BOT_ADDED", f"{mode} bot {symbol} {timeframe} qty {quantity} ±{qty_random_pct:g}% target {target}%",
                 bot_id=saved["bot_id"])

    return jsonify({
        "status": "Ok",
        "message": "Bot saved",
        "result": saved
    })


@app.route("/iifl/api/bots/<bot_id>", methods=["DELETE"])
def api_bots_delete(bot_id):
    bot = get_bot(bot_id)
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    summary = _bot_summary(bot)
    if bot["mode"] == "LIVE" and (summary["open_positions"] or summary["pending_orders"]):
        return jsonify({
            "status": "error",
            "message": "This LIVE bot still has open positions or pending orders. "
                       "Use 'Exit & Stop' first, then remove it."
        }), 409
    removed = remove_bot(bot_id)
    db.add_event("BOT_REMOVED", f"Bot {bot['symbol']} removed", bot_id=bot_id)
    return jsonify({
        "status": "Ok",
        "removed": removed
    })


@app.route("/iifl/api/bots/<bot_id>", methods=["PATCH"])
def api_bots_edit(bot_id):
    """Change sizing/batch settings of an existing bot. New values apply to new entries only."""
    bot = get_bot(bot_id)
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    body = request.get_json(silent=True) or {}
    changes = {}
    try:
        for key, cast, lo, hi in (("qty", int, 1, None), ("qty_random_pct", float, 0, 50),
                                  ("entry_rsi_max", float, 0, 100), ("exit_rsi_min", float, 0, 100),
                                  ("entry_volume_min", float, 0, None), ("exit_volume_min", float, 0, None),
                                  ("target", float, 0.01, None), ("maxpos", int, 1, None),
                                  ("capital", float, 1, None)):
            if key in body and body[key] not in (None, ""):
                value = cast(body[key])
                if value < lo or (hi is not None and value > hi):
                    raise ValueError(f"{key} out of range")
                changes[key] = value
        if "batch_size" in body or "rebuy_dip_pct" in body:
            size, dip = _batch_settings({"batch_size": body.get("batch_size", bot["batch_size"]),
                                         "rebuy_dip_pct": body.get("rebuy_dip_pct", bot["rebuy_dip_pct"])})
            changes["batch_size"] = size
            changes["rebuy_dip_pct"] = dip
            if size == 0:
                changes.update(batch_state="BUYING", rebuy_ref_price=None, rebuy_trigger_price=None)
            elif int(bot.get("batch_size") or 0) == 0:
                # Turning batching on: count from a fresh batch, not from old buys.
                changes.update(batch_no=int(bot.get("batch_no") or 1) + 1, batch_state="BUYING",
                               rebuy_ref_price=None, rebuy_trigger_price=None)
            elif bot.get("batch_state") == "WAITING_DIP" and bot.get("rebuy_ref_price"):
                # Re-arm the waiting level with the new drop %.
                from engine import floor_to_tick
                changes["rebuy_trigger_price"] = floor_to_tick(
                    float(bot["rebuy_ref_price"]) * (1 - dip / 100.0), bot["tick_size"])
    except (TypeError, ValueError) as e:
        return jsonify({"status": "error", "message": f"Invalid value: {e}"}), 400
    saved = update_bot(bot_id, **changes)
    db.add_event("BOT_EDITED", "Settings changed: " + ", ".join(f"{k}={v}" for k, v in changes.items()
                                                                 if not k.startswith("rebuy_ref")),
                 bot_id=bot_id)
    return jsonify({"status": "Ok", "result": saved})


@app.route("/iifl/api/bots/<bot_id>/start", methods=["POST"])
def api_bot_start(bot_id):
    current = get_bot(bot_id)
    if not current:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    extra = {}
    if current["status"] != "RUNNING" and int(current.get("batch_size") or 0) > 0:
        # A manual Start begins a fresh batch.
        extra = {"batch_no": int(current.get("batch_no") or 1) + 1, "batch_state": "BUYING",
                 "rebuy_ref_price": None, "rebuy_trigger_price": None}
    bot = update_bot(bot_id, status="RUNNING", last_error=None, **extra)
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    db.add_event("BOT_START", f"{bot['mode']} bot {bot['symbol']} started", bot_id=bot_id)
    return jsonify({"status": "Ok", "result": bot})


@app.route("/iifl/api/bots/<bot_id>/confirm-entry", methods=["POST"])
def api_bot_confirm_entry(bot_id):
    """Explicitly confirm one fresh LIVE BUY signal from the dashboard."""
    body = request.get_json(silent=True) or {}
    if body.get("confirm") != "BUY":
        return jsonify({"status": "error", "message": "Explicit BUY confirmation required"}), 400

    if not config.LIVE_ENTRY_REQUIRE_CONFIRM:
        return jsonify({"status": "error", "message": "Automatic mode is on: the bot buys by itself when conditions match. "
                        "(Set LIVE_ENTRY_REQUIRE_CONFIRM=true in .env for manual confirmation.)"}), 409
    bot = get_bot(bot_id)
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    if bot["mode"] != "LIVE":
        return jsonify({"status": "error", "message": "Confirmation is only for LIVE bots"}), 400
    if bot["status"] != "RUNNING":
        return jsonify({"status": "error", "message": "Bot is not running"}), 409
    if market_calendar.market_status(datetime.now(IST)) != "OPEN":
        return jsonify({"status": "error", "message": "Market is not open"}), 409

    ready = db.get_runtime(f"entry_ready:{bot_id}") or {}
    if not ready.get("ready"):
        return jsonify({"status": "error", "message": ready.get("reason") or "No matched entry signal is ready"}), 409

    age = _age_seconds(ready.get("generated_at"))
    if age is None or age > 90:
        return jsonify({"status": "error", "message": "Entry signal is stale. Wait for the next fresh signal."}), 409

    try:
        import broker
        import indicator_conditions
        from engine import Engine, ACTIVE_ORDER_STATES

        broker.check_session()

        snap = indicator_conditions.snapshot(bot, datetime.now(IST))
        why = indicator_conditions.entry_block_reason(bot, snap)
        if why:
            db.set_runtime(f"entry_ready:{bot_id}", {
                "ready": False, "reason": why, "generated_at": db.now_utc()
            })
            return jsonify({"status": "error", "message": why}), 409

        eng = Engine()
        eng.session_ok = True

        pending = db.scalar(
            f"SELECT COUNT(*) FROM orders WHERE bot_id=? AND side='BUY' "
            f"AND state IN ({','.join('?'*len(ACTIVE_ORDER_STATES))})",
            (bot_id, *ACTIVE_ORDER_STATES)
        ) or 0
        if pending:
            return jsonify({"status": "error", "message": "Previous BUY order is still pending"}), 409

        qty = int(ready.get("qty") or bot["qty"])
        quote = eng.quotes([(str(bot["instrumentId"]), bot["exchange"])]).get(str(bot["instrumentId"]))
        if not quote or quote[0] is None:
            return jsonify({"status": "error", "message": "Fresh market price unavailable"}), 409
        ltp = float(quote[0])

        lots = db.rows(
            "SELECT quantity, entry_price FROM trades WHERE bot_id=? AND status IN ('OPEN','EXIT_SUBMITTED')",
            (bot_id,)
        )
        if len(lots) >= int(bot["maxpos"]):
            return jsonify({"status": "error", "message": "Max open positions reached"}), 409
        estimate = ltp * qty
        bot_capital = sum(float(t["entry_price"]) * int(t["quantity"]) for t in lots)
        if bot_capital + estimate > float(bot["capital"]):
            return jsonify({"status": "error", "message": "Bot capital limit reached"}), 409
        if eng.deployed_capital("LIVE") + estimate > config.GLOBAL_MAX_CAPITAL:
            return jsonify({"status": "error", "message": "Global capital limit reached"}), 409

        slot = str(ready.get("slot") or "")
        signal_key = f"{bot_id}|{slot}|BUY"
        order_key = f"CONFIRM|{bot_id}|{slot}"

        with db.tx() as c:
            exists = c.execute("SELECT id FROM orders WHERE order_key=?", (order_key,)).fetchone()
            if exists:
                return jsonify({"status": "error", "message": "This signal was already confirmed"}), 409
            order_id = eng._insert_order(
                c, order_key=order_key, bot=bot, side="BUY", qty=qty, ref=ltp,
                signal_key=signal_key, lot_id=None, state="SUBMITTING"
            )
            c.execute(
                "UPDATE strategy_signals SET decision='CONFIRMED', detail=? WHERE signal_key=?",
                ("Confirmed from dashboard", signal_key)
            )
            c.execute(
                "UPDATE bots SET last_error=NULL, updated_at=? WHERE bot_id=?",
                (db.now_utc(), bot_id)
            )

        db.set_runtime(f"entry_ready:{bot_id}", {
            "ready": False, "reason": "Confirmed", "generated_at": db.now_utc()
        })
        db.add_event("ENTRY_CONFIRMED", f"LIVE BUY confirmed for {bot['symbol']} qty {qty}",
                     bot_id=bot_id, data={"slot": slot, "ltp": ltp, "rsi": snap.get("rsi")})
        eng._send(order_id)

        order = db.row(
            "SELECT id, state, broker_order_id, reject_reason FROM orders WHERE id=?",
            (order_id,)
        )
        return jsonify({"status": "Ok", "result": order})
    except broker.SessionExpired as exc:
        return jsonify({"status": "error", "message": f"IIFL session expired: {exc}"}), 409
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/iifl/api/bots/<bot_id>/stop", methods=["POST"])
def api_bot_stop(bot_id):
    """STOP_NEW_ENTRIES: no new BUYs; open positions keep being sold at target."""
    bot = update_bot(bot_id, status="STOPPED")
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    db.add_event("BOT_STOP", f"{bot['symbol']} stopped new entries; exits still managed", bot_id=bot_id)
    return jsonify({"status": "Ok", "result": bot})


@app.route("/iifl/api/bots/<bot_id>/exit", methods=["POST"])
def api_bot_exit(bot_id):
    """EXIT_AND_STOP: sell every open position of this bot at market, then stop."""
    body = request.get_json(silent=True) or {}
    if body.get("confirm") != "EXIT":
        return jsonify({"status": "error", "message": "Confirmation required", "required_confirm": "EXIT"}), 400
    bot = update_bot(bot_id, status="EXITING")
    if not bot:
        return jsonify({"status": "error", "message": "Bot not found"}), 404
    db.add_event("BOT_EXIT", f"{bot['symbol']} exit-and-stop requested", level="WARNING", bot_id=bot_id)
    return jsonify({"status": "Ok", "result": bot})


def _age_seconds(iso_value):
    if not iso_value:
        return None
    try:
        dt = datetime.fromisoformat(iso_value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except ValueError:
        return None


_session_check_lock = threading.Lock()


def _refresh_session_state(max_age=90):
    """Re-check the IIFL login from the web app when the stored result is old.

    The worker only checks during market hours, so on holidays/weekends the
    dashboard would otherwise keep showing yesterday's result."""
    state = db.get_runtime("broker_session") or {}
    age = _age_seconds(state.get("checked_at"))
    if age is not None and age < max_age:
        return state
    if not _session_check_lock.acquire(blocking=False):
        return state
    try:
        import broker
        try:
            broker.check_session()
            state = {"state": "CONNECTED", "detail": "", "checked_at": db.now_utc()}
        except broker.SessionExpired as exc:
            state = {"state": "EXPIRED", "detail": str(exc)[:300], "checked_at": db.now_utc()}
        except Exception as exc:
            return {**state, "detail": f"Could not reach IIFL: {exc.__class__.__name__}"}
        db.set_runtime("broker_session", state)
        return state
    finally:
        _session_check_lock.release()


@app.route("/iifl/api/system", methods=["GET"])
def api_system():
    now = datetime.now(IST)
    session_file = load_session()
    session_state = _refresh_session_state() if session_file else (db.get_runtime("broker_session") or {})
    if not session_file or not session_file.get("user_session"):
        badge = "RECONNECT REQUIRED"
    elif session_state.get("state") == "EXPIRED":
        badge = "SESSION EXPIRED"
    elif session_state.get("state") == "CONNECTED":
        badge = "CONNECTED"
    else:
        badge = "UNVERIFIED"

    heartbeat = db.get_runtime("worker_heartbeat") or {}
    hb_age = _age_seconds(heartbeat.get("at"))
    worker = "RUNNING" if hb_age is not None and hb_age <= config.WORKER_STALE_SECONDS else "NOT RUNNING"

    events = db.rows("SELECT ts, level, bot_id, kind, message FROM events ORDER BY id DESC LIMIT 40")
    return jsonify({
        "status": "Ok",
        "result": {
            "broker_session": badge,
            "targets_waiting": db.scalar(
                "SELECT COUNT(*) FROM trades t JOIN bots b ON b.bot_id=t.bot_id "
                "WHERE t.mode='LIVE' AND t.status='OPEN' AND b.last_ltp IS NOT NULL AND b.strategy!='SWING' "
                "AND b.last_ltp >= t.target_price") or 0,
            "session_detail": session_state.get("detail"),
            "session_checked_at": session_state.get("checked_at"),
            "worker": worker,
            "worker_heartbeat": heartbeat.get("at"),
            "market": market_calendar.market_status(now),
            "live_trading": config.LIVE_TRADING,
            "ip_authorized": config.IIFL_TRADING_IP_AUTHORIZED,
            "global_capital": config.GLOBAL_MAX_CAPITAL,
            "reconciliation": db.get_runtime("reconciliation"),
            "events": events,
        }
    })


@app.route("/iifl/api/orders", methods=["GET"])
def api_orders():
    orders = db.rows(
        "SELECT id, bot_id, symbol, side, mode, qty, state, broker_order_id, filled_qty, avg_price, "
        "reject_reason, broker_status, created_at, completed_at FROM orders "
        "WHERE mode='LIVE' ORDER BY id DESC LIMIT 100")
    return jsonify({"status": "Ok", "result": orders})


@app.route("/iifl/api/reports/summary", methods=["GET"])
def api_reports_summary():
    where, params = "WHERE mode='LIVE'", ()
    stats = db.row(
        f"""SELECT COUNT(*) AS trade_count,
                   SUM(CASE WHEN status IN ('OPEN','EXIT_SUBMITTED') THEN 1 ELSE 0 END) AS open_trades,
                   COALESCE(SUM(CASE WHEN status='CLOSED' THEN pnl END),0) AS realized_pnl,
                   SUM(CASE WHEN status='CLOSED' AND pnl>0 THEN 1 ELSE 0 END) AS winning_trades,
                   SUM(CASE WHEN status='CLOSED' AND pnl<0 THEN 1 ELSE 0 END) AS losing_trades
            FROM trades {where}""", params)
    # Open trades first (always all of them), then the latest closed ones.
    open_rows = db.rows(f"SELECT * FROM trades {where} AND status!='CLOSED' ORDER BY id DESC", params)
    closed_rows = db.rows(f"SELECT * FROM trades {where} AND status='CLOSED' ORDER BY closed_at DESC LIMIT 100", params)
    ltp = {b["bot_id"]: b["last_ltp"] for b in db.rows("SELECT bot_id, last_ltp FROM bots")}
    trades = []
    for t in open_rows + closed_rows:
        t["status_label"] = reports.status_label(t)
        if t["status"] != "CLOSED" and ltp.get(t["bot_id"]):
            t["ltp"] = ltp[t["bot_id"]]
            t["unrealized"] = round((float(t["ltp"]) - float(t["entry_price"])) * int(t["quantity"]), 2)
        trades.append(t)

    return jsonify({
        "status": "Ok",
        "result": {
            "trade_count": stats["trade_count"] or 0,
            "open_trades": stats["open_trades"] or 0,
            "realized_pnl": round(stats["realized_pnl"] or 0, 2),
            "winning_trades": stats["winning_trades"] or 0,
            "losing_trades": stats["losing_trades"] or 0,
            "trades": trades
        }
    })


@app.route("/iifl/reports")
def reports_page():
    return render_template("reports.html", dashboard_username=DASHBOARD_USERNAME)


@app.route("/iifl/api/reports/detail", methods=["GET"])
def api_reports_detail():
    return jsonify({"status": "Ok", "result": reports.build(request.args)})


@app.route("/iifl/api/reports/export.csv", methods=["GET"])
def api_reports_export():
    report = reports.build(request.args)
    f = report["filters"]
    name = f"iifl-trades-{f['from']}-to-{f['to']}{('-' + f['mode']) if f['mode'] else ''}.csv"
    return app.response_class(
        reports.to_csv(report),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


# ---------------------------------------------------------------- Analysis tab
ANALYSIS_DURATIONS = {"1d": 1, "1w": 7, "1m": 31, "3m": 92}


@app.route("/iifl/analysis")
def analysis_page():
    return render_template("analysis.html", dashboard_username=DASHBOARD_USERNAME)


def _analysis_row(r):
    cov = candle_store.coverage(r["instrumentId"])
    last = db.row("SELECT close, ts FROM candles WHERE instrumentId=? ORDER BY ts DESC LIMIT 1", (r["instrumentId"],))
    return {**r, "first": cov["first"], "last": cov["last"], "candles": cov["n"], "days": cov["days"],
            "last_close": last["close"] if last else None}


@app.route("/iifl/api/analysis/symbols", methods=["GET"])
def api_analysis_symbols():
    rows = db.rows("SELECT * FROM analysis_symbols ORDER BY symbol")
    return jsonify({"status": "Ok", "result": [_analysis_row(r) for r in rows]})


@app.route("/iifl/api/analysis/symbols", methods=["POST"])
def api_analysis_add():
    body = request.get_json(silent=True) or {}
    symbol = str(body.get("symbol", "")).strip().upper()
    duration = body.get("duration", "1m")
    if not symbol or duration not in ANALYSIS_DURATIONS:
        return jsonify({"status": "error", "message": "symbol and duration (1d/1w/1m/3m) are required"}), 400
    try:
        inst = find_instrument(symbol, exchange="NSEEQ")
    except InstrumentLookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 404
    live = 1 if body.get("live") else 0
    now = datetime.now(IST)
    end = candle_store.last_complete_day(now)
    start = end.fromordinal(end.toordinal() - ANALYSIS_DURATIONS[duration] + 1)
    iid = str(inst["instrumentId"])
    ts = db.now_utc()
    with db.tx() as c:
        c.execute(
            """INSERT INTO analysis_symbols(instrumentId, symbol, tradingSymbol, exchange, tick_size, live, sync_from,
                   sync_requested, sync_status, last_error, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,1,'Queued – the worker will fetch it shortly',NULL,?,?)
               ON CONFLICT(instrumentId) DO UPDATE SET live=excluded.live, sync_from=excluded.sync_from,
                   sync_requested=1, sync_status=excluded.sync_status, last_error=NULL, updated_at=excluded.updated_at""",
            (iid, symbol, inst.get("tradingSymbol"), inst.get("exchange", "NSEEQ"), _tick_size(inst), live,
             start.isoformat(), ts, ts))
    db.add_event("ANALYSIS_ADD", f"{symbol}: fetch 1m candles from {start} ({'live' if live else 'once'})")
    return jsonify({"status": "Ok", "result": _analysis_row(db.row("SELECT * FROM analysis_symbols WHERE instrumentId=?", (iid,)))})


@app.route("/iifl/api/analysis/symbols/<iid>", methods=["PATCH"])
def api_analysis_edit(iid):
    body = request.get_json(silent=True) or {}
    row = db.row("SELECT * FROM analysis_symbols WHERE instrumentId=?", (iid,))
    if not row:
        return jsonify({"status": "error", "message": "Not found"}), 404
    changes = {}
    if "live" in body:
        changes["live"] = 1 if body["live"] else 0
        if changes["live"] and not row["last_synced_day"]:
            changes["last_synced_day"] = candle_store.last_complete_day(datetime.now(IST)).isoformat()
    if body.get("resync"):
        changes.update(sync_requested=1, sync_status="Queued – the worker will fetch it shortly", last_error=None)
    if changes:
        changes["updated_at"] = db.now_utc()
        with db.tx() as c:
            c.execute(f"UPDATE analysis_symbols SET {', '.join(k + '=?' for k in changes)} WHERE instrumentId=?",
                      (*changes.values(), iid))
    return jsonify({"status": "Ok", "result": _analysis_row(db.row("SELECT * FROM analysis_symbols WHERE instrumentId=?", (iid,)))})


@app.route("/iifl/api/analysis/symbols/<iid>", methods=["DELETE"])
def api_analysis_delete(iid):
    with db.tx() as c:
        c.execute("DELETE FROM candles WHERE instrumentId=?", (iid,))
        n = c.execute("DELETE FROM analysis_symbols WHERE instrumentId=?", (iid,)).rowcount
    return jsonify({"status": "Ok", "removed": bool(n)})


@app.route("/iifl/api/analysis/run", methods=["POST"])
def api_analysis_run():
    body = request.get_json(silent=True) or {}
    sym = db.row("SELECT * FROM analysis_symbols WHERE instrumentId=?", (str(body.get("instrumentId", "")),))
    if not sym:
        return jsonify({"status": "error", "message": "Choose a script that has data"}), 400
    try:
        params = {
            "target_pct": float(body["target_pct"]),
            "shares": int(body["shares"]),
            "max_open": int(body["max_open"]),
            "capital_limit": float(body["capital_limit"]) if body.get("capital_limit") not in (None, "", 0) else None,
            "batch_size": int(body.get("batch_size") or 0),
            "rebuy_dip_pct": float(body.get("rebuy_dip_pct") or 0),
            "charges_pct": float(body.get("charges_pct") or 0),
            "timeframe": body.get("timeframe", "15m"),
            "tick": float(sym["tick_size"] or 0.05),
        }
    except (KeyError, TypeError, ValueError):
        return jsonify({"status": "error", "message": "Fill in target %, shares and max open entries"}), 400
    if params["target_pct"] <= 0 or params["shares"] <= 0 or params["max_open"] <= 0 \
            or params["timeframe"] not in backtest.TIMEFRAMES:
        return jsonify({"status": "error", "message": "Target %, shares and max open entries must be above zero"}), 400
    cov = candle_store.coverage(sym["instrumentId"])
    if not cov["n"]:
        return jsonify({"status": "error", "message": "No candles stored yet for this script"}), 400
    d_from = (body.get("from") or cov["first"][:10])[:10]
    d_to = (body.get("to") or cov["last"][:10])[:10]
    data = candle_store.load(sym["instrumentId"], d_from, d_to)
    if not data:
        return jsonify({"status": "error", "message": f"No candles between {d_from} and {d_to}"}), 400
    out = backtest.run(data, params)
    out["meta"] = {"symbol": sym["symbol"], "from": data[0]["ts"], "to": data[-1]["ts"], "candles": len(data),
                   "params": params}
    return jsonify({"status": "Ok", "result": out})


# ---- RSI Analysis tab (separate page; the Analysis tab above is unchanged) ----
import rsi_analysis  # noqa: E402
app.register_blueprint(rsi_analysis.bp)

# ---- RSI + Volume Analysis (separate page; existing RSI page unchanged) ----
import rsi_volume_analysis  # noqa: E402
app.register_blueprint(rsi_volume_analysis.bp)

# ---- Main dashboard RSI + Volume technical summary ----
import technical_summary  # noqa: E402
app.register_blueprint(technical_summary.bp)

# ---- Strategy Lab (separate page; Analysis and RSI Analysis are unchanged) ----
import strategy_lab  # noqa: E402
app.register_blueprint(strategy_lab.bp)

import camarilla_rsi  # noqa: E402
app.register_blueprint(camarilla_rsi.bp)

import swing_page  # noqa: E402

app.register_blueprint(swing_page.bp)

# ---- Camarilla + RSI (analysis only, separate page) ----
import camarilla_page  # noqa: E402
app.register_blueprint(camarilla_page.bp)

# ---- SVIE backtest (SBC Volume Intelligence – backtest only, places no orders) ----
import svie_page  # noqa: E402
app.register_blueprint(svie_page.bp)

# ---- SBC Swing Bot (PAPER – live data, simulated orders) ----
import swing_bot_page  # noqa: E402
app.register_blueprint(swing_bot_page.bp)


# ---- Awelion Alpha (isolated demo/replay, read-only IIFL bridge) ----
import alpha_page  # noqa: E402
app.register_blueprint(alpha_page.bp)


if __name__ == "__main__":

    app.run(
        host="127.0.0.1",
        port=5015,
        debug=False
    )
