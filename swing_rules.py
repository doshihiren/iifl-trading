"""SBC Swing Bot – the user's rules (rule sheet v1), shared by the backtest
(svie_backtest strategy D) and the live/paper bot (swing_bot.py).

Pure functions, no I/O, so both sides make exactly the same decisions.

Rule sheet v1 (agreed 28-29 Nov 2026):
  * ₹20 L fund, DELIVERY product, lots held for days. No stop-loss – a lot below
    its buy price is held until its own target.
  * Up to sw_underwater_cap (₹10 L = 50%) may sit in lots below their buy price;
    at that point: no new buys, only sells.
  * Signal: a SINGLE bid (ask) level with >= sw_wall_qty shares (2 L), present
    >= sw_wall_hold_sec, confirmed by real trades (>= sw_wall_confirm_qty traded
    since it appeared, price not breaking through it). A wall that disappears
    without trades is ignored.
  * Buy with LIMIT orders at best bid, 100–1500 shares by strength:
        wall + RSI14(1m) rising + high volume -> sw_qty_strong (1500)
        wall + one of the two                -> sw_qty_mid    (700)
        wall only                            -> sw_qty_base   (300)
  * No buy when RSI14(1m) > sw_rsi_no_buy (75), below sw_floor_price (60),
    after a sw_day_fall_pct (4%) fall from yesterday's close, or within
    sw_rebuy_gap_pct (1%) BELOW the last buy (rising prices may add).
  * Each lot gets a LIMIT sell target: +sw_target_pct (1.5%), or
    +sw_quick_target_pct (1%) when RSI14 > sw_rsi_quick (70) at the buy.
  * Sell wall: sell sw_sell_wall_frac (50%) of the IN-PROFIT lots at best ask.
"""

DEFAULTS = {
    "sw_underwater_cap": 1_000_000.0,
    "sw_floor_price": 60.0,
    "sw_wall_qty": 200_000,
    "sw_wall_hold_sec": 20,
    "sw_wall_confirm_qty": 20_000,
    "sw_qty_strong": 1500,
    "sw_qty_mid": 700,
    "sw_qty_base": 300,
    "sw_vol_high_x": 2.5,          # "high volume" = last minute >= x * recent average
    "sw_rsi_no_buy": 75.0,
    "sw_rsi_quick": 70.0,
    "sw_target_pct": 1.5,
    "sw_quick_target_pct": 1.0,
    "sw_rebuy_gap_pct": 1.0,
    "sw_day_fall_pct": 4.0,
    "sw_sell_wall_frac": 0.5,
    "sw_min_profit_pct": 0.2,      # a lot counts as "in profit" above this
    "rsi_exit": 80.0,              # RSI14 (1m) at/above this -> sell every in-profit lot at best bid (0 = off)
    "sw_orders_per_min": 3,
    "sw_limit_life_sec": 20,
    # ---- small scalp signal (added 30 Nov 2026): no 2 L wall needed
    "sc_enabled": 1,               # 1 = on, 0 = off
    "sc_qty": 10,                  # shares per scalp order
    "sc_imbalance_x": 2.0,         # top-5 bid qty >= x * top-5 ask qty
    "sc_target_pct": 1.0,          # each scalp lot sells at +1% (was 0.5% until 2 Dec 2026)
    "sc_order_gap_sec": 1.0,       # at most one scalp order per this many seconds
    "sc_max_open_orders": 3,       # unfilled scalp buys allowed at once
    "sc_rebuy_gap_pct": 0.2,       # no scalp buy within this % BELOW the last buy
    "sc_need_rsi_rising": 1,
    "sc_need_above_vwap": 1,
    # ---- instant orders + smart quantity (11 Dec 2026)
    "instant_orders": 1,           # 1 = buys / RSI exits / sell-wall exits go as MARKET orders (fill at once)
    "max_spread_pct": 0.3,         # no instant buy when the ask is more than this % above the bid
    "smart_qty": 1,                # 1 = the bot picks each buy's size between qty_min and qty_max
    "qty_min": 10,
    "qty_max": 200,
    "max_qty_per_min": 1000,       # shares bought per minute, all signals together
    # ---- down-move trades (22 Dec 2026): SELL shares the bot already holds when the
    #      book turns sell-heavy, BUY the same quantity back lower. Lots are untouched;
    #      their shares are only "lent" until the buy-back. Every sell is bought back
    #      the same day: at the target, at the stop, or at rv_cover_time.
    "rv_enabled": 0,               # 1 = on, 0 = off
    "rv_live": 0,                  # in LIVE: 0 = only LOG what it would do (shadow), 1 = real orders
    "rv_imbalance_x": 2.0,         # top-5 ask qty >= x * top-5 bid qty
    "rv_need_rsi_falling": 1,
    "rv_need_below_vwap": 1,
    "rv_qty_min": 10,
    "rv_qty_max": 200,
    "rv_target_pct": 0.8,          # buy back this % below the sell price (profit)
    "rv_stop_pct": 0.6,            # buy back if the price rises this % above the sell price (loss)
    "rv_max_lent_pct": 20.0,       # at most this % of the bot's held shares sold-first at once
    "rv_max_open": 5,              # open sell-first trades at once
    "rv_gap_sec": 20,              # at most one sell-first order per this many seconds
    "rv_last_sell_time": "14:45",  # no new sell-first after this (HH:MM)
    "rv_cover_time": "15:10",      # everything still open is bought back from this time
    # ---- churn (23 Dec 2026): use held shares as a float. SELL a slice each time the
    #      price bounces up, BUY it back on the dip. Ladder: each further sell only
    #      higher than the last. Same hours / buy-back time as down-move trades.
    "ch_enabled": 0,
    "ch_live": 0,                  # in LIVE: 0 = log + score only (shadow), 1 = real orders
    "ch_bounce_pct": 0.5,          # sell when price is this % above the low since the last churn buy-back
    "ch_step_pct": 0.5,            # each further open sell at least this % above the highest open one
    "ch_target_pct": 0.5,          # buy back this % below the sell
    "ch_stop_pct": 2.0,            # buy back if price runs this % above the sell (runaway guard)
    "ch_qty": 100,                 # shares per churn sell
    "ch_max_levels": 5,            # open churn sells at once
    "ch_max_float_pct": 25.0,      # at most this % of held shares out in churn at once
    "ch_skip_bid_x": 3.0,          # do not sell into a book with top-5 bid >= x * ask (breakout); 0 = off
}


def order_qty(p, rsi_rising, vol_high):
    n = int(bool(rsi_rising)) + int(bool(vol_high))
    return int(p["sw_qty_strong"] if n == 2 else p["sw_qty_mid"] if n == 1 else p["sw_qty_base"])


def target_price(p, entry, rsi, tick=0.01):
    import math
    pct = p["sw_quick_target_pct"] if (rsi is not None and rsi > p["sw_rsi_quick"]) else p["sw_target_pct"]
    return math.ceil(round(entry * (1 + pct / 100) / tick, 6)) * tick


def underwater_value(lots, price):
    """₹ cost of the lots currently below their buy price. lots: [(qty, entry), ...]"""
    return sum(q * e for q, e in lots if price < e)


def buy_block_reason(p, *, price, rsi, prev_close, lots, last_buy, cash, capital, qty, killed=False):
    """None if a buy of `qty` at `price` is allowed, else a short reason."""
    if killed:
        return "kill switch / paused"
    if price < p["sw_floor_price"]:
        return f"price below floor ₹{p['sw_floor_price']}"
    if rsi is not None and rsi > p["sw_rsi_no_buy"]:
        return f"RSI {rsi:.0f} > {p['sw_rsi_no_buy']:.0f}"
    if prev_close and price <= prev_close * (1 - p["sw_day_fall_pct"] / 100):
        return f"down {p['sw_day_fall_pct']}%+ from yesterday"
    if underwater_value(lots, price) >= p["sw_underwater_cap"]:
        return "underwater cap reached"
    if last_buy and last_buy * (1 - p["sw_rebuy_gap_pct"] / 100) < price < last_buy:
        return f"within {p['sw_rebuy_gap_pct']}% below last buy"
    invested = sum(q * e for q, e in lots)
    if invested + qty * price > capital:
        return "capital fully used"
    if qty * price * 1.003 > cash:
        return "not enough cash"
    return None


def lots_to_book_on_sell_wall(p, lots, price):
    """Which in-profit lots to sell when a sell wall shows. lots: [(id, qty, entry)]
    Returns [(id, qty)] covering ~sw_sell_wall_frac of the in-profit quantity,
    most profitable first."""
    good = sorted([l for l in lots if price >= l[2] * (1 + p["sw_min_profit_pct"] / 100)], key=lambda l: l[2])
    want = int(sum(l[1] for l in good) * p["sw_sell_wall_frac"])
    out = []
    for lid, q, _ in good:
        if want <= 0:
            break
        take = min(q, want)
        out.append((lid, take))
        want -= take
    return out


def find_walls(levels, min_qty):
    """levels: [[price, qty, orders], ...] -> [(price, qty)] single levels with qty >= min_qty."""
    return [(lv[0], lv[1]) for lv in levels or [] if lv and lv[0] and lv[1] and lv[1] >= min_qty]


def scalp_signal(p, bids, asks, ltp, vwap, rsi, rsi_prev):
    """Small-size scalp: bid-heavy top-5 book (+ RSI rising, + above VWAP).
    Returns (ok, detail)."""
    if not p.get("sc_enabled"):
        return False, "scalp off"
    bq = sum(l[1] or 0 for l in (bids or [])[:5])
    aq = sum(l[1] or 0 for l in (asks or [])[:5])
    if not bq or not aq:
        return False, "no depth"
    ratio = bq / aq
    if ratio < p["sc_imbalance_x"]:
        return False, f"bid/ask {ratio:.1f}x < {p['sc_imbalance_x']}x"
    if p.get("sc_need_rsi_rising") and not (rsi is not None and rsi_prev is not None and rsi > rsi_prev):
        return False, f"bid/ask {ratio:.1f}x but RSI not rising"
    if p.get("sc_need_above_vwap") and not (vwap and ltp > vwap):
        return False, f"bid/ask {ratio:.1f}x but price not above VWAP"
    return True, f"bid/ask {ratio:.1f}x"


def _clip(x):
    return max(0.0, min(1.0, x))


def signal_strength(p, *, ratio, rsi, rsi_prev, vol_x, ltp, vwap, kind="SCALP"):
    """0..1 – how good this buy looks right now. Parts:
      book      35%  top-5 bid/ask ratio: at the scalp minimum (2x) = 0, 4x the minimum (8x) = 1
      momentum  20%  RSI rising in the 40–65 sweet spot = 1, rising up to 72 = 0.5, else low
      volume    20%  last minute vs 20-minute average: 1x = 0, 3x = 1
      price     25%  at or below VWAP = 1, 1% above VWAP = 0 (cheaper = better)
    A confirmed 2 L wall counts at least 0.6, a 2 L wall that really traded at least 0.85."""
    base = p.get("sc_imbalance_x", 2.0) or 2.0
    book = _clip(((ratio or 0) - base) / (3 * base))
    if rsi is None or rsi_prev is None:
        mom = 0.3
    elif rsi > rsi_prev:
        mom = 1.0 if 40 <= rsi <= 65 else 0.5 if rsi <= 72 else 0.1
    else:
        mom = 0.2
    vol = _clip(((vol_x or 0) - 1) / 2)
    price = _clip(1 - (ltp - vwap) / vwap * 100) if (vwap and ltp) else 0.5
    s = 0.35 * book + 0.2 * mom + 0.2 * vol + 0.25 * price
    if kind == "WALL":
        s = max(s, 0.6)
    elif kind == "WALLHIT":
        s = max(s, 0.85)
    return round(_clip(s), 3)


def smart_qty(p, strength, asks, ref_px):
    """Size between qty_min and qty_max by strength, never more than the shares
    on offer within max_spread_pct of ref_px (so a market order cannot run up the book).
    Returns (qty, note); qty 0 = do not buy."""
    lo, hi = int(p["qty_min"]), int(p["qty_max"])
    want = int(round(lo + (hi - lo) * strength))
    note = f"strength {strength:.2f} → {want}"
    if asks:
        ceiling = ref_px * (1 + p["max_spread_pct"] / 100)
        offered = sum(int(q or 0) for px, q, *_ in asks if px and px <= ceiling + 1e-9)
        if offered < want:
            want, note = offered, f"{note}, only {offered} offered near ₹{ref_px:.2f}"
        if want < lo:
            return 0, f"only {offered} shares offered within {p['max_spread_pct']}% – below min {lo}"
    return want, note


# ---------------------------------------------------------------- down-move trades
def reverse_signal(p, bids, asks, ltp, vwap, rsi, rsi_prev):
    """Mirror of scalp_signal: ask-heavy top-5 book (+ RSI falling, + below VWAP).
    Returns (ok, detail, ask/bid ratio)."""
    if not p.get("rv_enabled"):
        return False, "down-move trades off", 0.0
    bq = sum(l[1] or 0 for l in (bids or [])[:5])
    aq = sum(l[1] or 0 for l in (asks or [])[:5])
    if not bq or not aq:
        return False, "no depth", 0.0
    ratio = aq / bq
    if ratio < p["rv_imbalance_x"]:
        return False, f"ask/bid {ratio:.1f}x < {p['rv_imbalance_x']}x", ratio
    if p.get("rv_need_rsi_falling") and not (rsi is not None and rsi_prev is not None and rsi < rsi_prev):
        return False, f"ask/bid {ratio:.1f}x but RSI not falling", ratio
    if p.get("rv_need_below_vwap") and not (vwap and ltp < vwap):
        return False, f"ask/bid {ratio:.1f}x but price not below VWAP", ratio
    return True, f"ask/bid {ratio:.1f}x", ratio


def reverse_qty(p, ratio, bids, ref_px, room):
    """Shares to sell first: rv_qty_min at the signal minimum up to rv_qty_max at 4x it,
    never more than `room` (shares free to lend) or the bids within max_spread_pct of ref_px.
    Returns (qty, note); qty 0 = do not sell."""
    lo, hi = int(p["rv_qty_min"]), int(p["rv_qty_max"])
    x = p["rv_imbalance_x"] or 2.0
    strength = _clip(((ratio or 0) - x) / (3 * x))
    want = int(round(lo + (hi - lo) * strength))
    note = f"strength {strength:.2f} → {want}"
    floor_px = ref_px * (1 - p["max_spread_pct"] / 100)
    bid_qty = sum(int(q or 0) for px, q, *_ in (bids or []) if px and px >= floor_px - 1e-9)
    want = min(want, int(room), bid_qty)
    if want < lo:
        return 0, f"only {min(int(room), bid_qty)} shares free/bid – below min {lo}"
    return want, note


def reverse_exit(p, leg, ask, cost, hhmm):
    """Why an open sell-first trade must be bought back now, or None.
    leg: dict with target/stop; cost: average price to buy its open qty from the book."""
    if ask is None or cost is None:
        return "EOD" if hhmm >= p["rv_cover_time"] else None
    if cost <= leg["target"] + 1e-9:
        return "TARGET"
    if ask >= leg["stop"] - 1e-9:
        return "STOP"
    if hhmm >= p["rv_cover_time"]:
        return "EOD"
    return None


# ---------------------------------------------------------------- churn
def churn_signal(p, ltp, low, top_open_sell, bid_ask_ratio):
    """Sell a slice of held shares on a bounce. Returns (ok, detail).
    low: lowest price since the last churn buy-back (or session start);
    top_open_sell: highest sell price of churn trades still open, or None."""
    if not p.get("ch_enabled"):
        return False, "churn off"
    if not ltp or not low:
        return False, "waiting for prices"
    up = (ltp / low - 1) * 100
    if up < p["ch_bounce_pct"] - 1e-9:
        return False, f"{up:.2f}% above low {low} (need {p['ch_bounce_pct']}%)"
    if top_open_sell and ltp < top_open_sell * (1 + p["ch_step_pct"] / 100) - 1e-9:
        return False, f"next sell from {top_open_sell * (1 + p['ch_step_pct'] / 100):.2f} (ladder)"
    if p.get("ch_skip_bid_x") and bid_ask_ratio >= p["ch_skip_bid_x"]:
        return False, f"buyers {bid_ask_ratio:.1f}x sellers – possible breakout, not selling"
    return True, f"bounce {up:.2f}% off {low}"
