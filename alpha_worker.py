"""Long-running IIFL market-data -> isolated paper ledger. NO broker order calls."""
import argparse
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo
import alpha_paper

log=logging.getLogger("alpha.worker")
IST=ZoneInfo("Asia/Kolkata")
# Shared with alpha_page._paper_db(): dashboard and worker must use one ledger file.
PAPER_DB=os.getenv("ALPHA_PAPER_DB","/root/iifl-alpha-runtime/alpha-paper.sqlite3")


def fetch(symbol):
    from instruments import find_instrument
    from market_data import market_quote, market_depth
    from svie_data import parse_quote, find_depth
    from market_calendar import parse_quote_time
    try:
        inst=find_instrument(symbol,exchange="NSEEQ")
        status,body=market_quote(inst["instrumentId"],exchange="NSEEQ")
        if status!=200 or not isinstance(body,dict):return symbol,None
        q=parse_quote(body)
        if not all(q.get(k) for k in ("best_bid","best_ask","best_bid_qty","best_ask_qty")):
            ds,depth=market_depth(inst["instrumentId"],exchange="NSEEQ")
            if ds==200:
                bids,asks=find_depth(depth)
                if bids and asks:
                    q.update(best_bid=bids[0][0],best_bid_qty=bids[0][1],best_ask=asks[0][0],best_ask_qty=asks[0][1])
        res=body.get("result")
        item=res[0] if isinstance(res,list) and res and isinstance(res[0],dict) else res if isinstance(res,dict) else {}
        for key in ("exchangeTime","exchangeTimestamp","lastTradedTime","lastTradeTime","lastTradedTimestamp","quoteTime","timestamp","ltt"):
            when=parse_quote_time(item.get(key))
            if when:
                q["quote_ts"]=when.timestamp()
                break
        # An explicit but unparseable exchange timestamp is not accepted; observed volume gate otherwise.
        return symbol,q
    except Exception as exc:
        log.warning("%s quote unavailable (%s)",symbol,type(exc).__name__)
        return symbol,None


_FO = {"day": None, "fo": [], "cur": []}
_MCX = {"day": None, "rows": []}


def mcx_inputs(state, now):
    """Contracts + real quotes for the MCX commodity engine (only when it is on or holds a position)."""
    import alpha_fo
    import alpha_mcx
    import instruments
    from market_data import market_quote
    held = [lg for p in state.get("positions", []) if p.get("kind") == "MCX" for lg in p.get("struct", [])]
    if not ((state.get("enabled") or []) + [False] * 8)[alpha_mcx.ENGINE] and not held:
        return None
    if _MCX["day"] != now.date():
        _MCX["rows"] = [r for r in instruments.get_contracts(alpha_mcx.EXCHANGE)
                        if r.get("instrumentType") == "FUTCOM"
                        and str(r.get("underlyingInstrumentSymbol", "")).upper() in alpha_mcx.COMMOD]
        _MCX["day"] = now.date()
    contracts = alpha_mcx.select(_MCX["rows"], now.date())
    wanted = {m["iid"]: m["exchange"] for m in contracts.values()}
    wanted.update({lg["iid"]: lg["exchange"] for lg in held})
    quotes = {}
    for iid, ex in wanted.items():
        try:
            st, body = market_quote(iid, exchange=ex)
            q = alpha_fo.parse(body, now.timestamp()) if st == 200 else None
            if q:
                quotes[iid] = q
        except Exception as exc:  # noqa: BLE001
            log.warning("MCX quote %s unavailable (%s)", iid, type(exc).__name__)
    return {"quotes": quotes, "contracts": contracts}


def fo_inputs(state, now):
    """Contracts + real quotes for the derivatives engines (only when one is on or a position is open)."""
    import alpha_fo
    import instruments
    from market_data import market_quote
    held = [lg for p in state.get("positions", []) if p.get("kind") == "FO" for lg in p.get("struct", [])
            if lg.get("exchange") != "NSEEQ"]
    if not any(state.get("enabled") or []) and not held:
        return None
    today = now.date()
    if _FO["day"] != today:
        fo = instruments.get_contracts("NSEFO")
        _FO["fo"] = [r for r in fo if str(r.get("underlyingInstrumentSymbol", "")).upper() == "NIFTY"]
        try:
            _FO["cur"] = [r for r in instruments.get_contracts("NSECURR")
                          if str(r.get("underlyingInstrumentSymbol", "")).upper() == "USDINR"
                          and r.get("instrumentType") == "FUTCURR"]
        except Exception as exc:  # noqa: BLE001
            log.warning("NSECURR contracts unavailable (%s)", type(exc).__name__)
            _FO["cur"] = []
        _FO["day"] = today
    fwd = (state.get("fo") or {}).get("fwd")
    contracts = alpha_fo.select_contracts(_FO["fo"], _FO["cur"], today, fwd)
    wanted = {m["iid"]: m["exchange"] for m in contracts.values()}
    wanted.update({lg["iid"]: lg["exchange"] for lg in held})

    def one(item):
        iid, ex = item
        try:
            st, body = market_quote(iid, exchange=ex)
            return iid, alpha_fo.parse(body, now.timestamp()) if st == 200 else None
        except Exception as exc:  # noqa: BLE001
            log.warning("FO quote %s unavailable (%s)", iid, type(exc).__name__)
            return iid, None
    with ThreadPoolExecutor(max_workers=4) as pool:
        quotes = {k: v for k, v in pool.map(one, wanted.items()) if v}
    return {"quotes": quotes, "contracts": contracts}


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",default=PAPER_DB)
    p.add_argument("--arm",action="store_true")
    p.add_argument("--once",action="store_true")
    args=p.parse_args()
    # Real orders stay OFF unless systemd explicitly sets these to true (live.conf drop-in).
    os.environ.setdefault("LIVE_TRADING","false")
    os.environ.setdefault("IIFL_TRADING_IP_AUTHORIZED","false")
    from networking import force_ipv6
    force_ipv6()
    import market_calendar
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    if args.arm:
        alpha_paper.access(args.db,lambda s: alpha_paper.action(s,"start",{}))
        print("Local paper ledger armed; no real orders.")
        return
    with ThreadPoolExecutor(max_workers=4) as pool:
        while True:
            active=False
            try:
                now=datetime.now(IST)
                active=market_calendar.market_open(now)
                quotes=dict(pool.map(fetch,alpha_paper.UNIVERSE)) if active else {}
                fo=None
                if active:
                    try:
                        fo=fo_inputs(alpha_paper.access(args.db),now)
                    except Exception as exc:
                        log.warning("Derivatives inputs unavailable (%s)",type(exc).__name__)
                now=datetime.now(IST)
                active=active and market_calendar.market_open(now)
                state=alpha_paper.access(args.db,lambda s:alpha_paper.cycle(s,quotes,now,active,market_calendar.calendar_known(now.date()),fo))
                import alpha_mcx
                mcx_on=alpha_mcx.session_open(now,market_calendar.is_trading_day)
                if mcx_on:
                    try:
                        mcx=mcx_inputs(state,now)
                        if mcx is not None:
                            state=alpha_paper.access(args.db,lambda s:alpha_paper.cycle_mcx(s,mcx,now,market_calendar.calendar_known(now.date())))
                    except Exception as exc:
                        log.warning("MCX cycle failed (%s)",type(exc).__name__)
                active=active or mcx_on
                lv=state.get("live") or {}
                if any((lv.get("armed") or {}).values()) or any(o.get("status") in ("NEW","SENDING","WORKING","UNKNOWN","CANCEL_REQ") for o in lv.get("orders",[])) \
                        or any(p.get("state") not in ("CLOSED","FAILED") for p in lv.get("positions",[])):
                    try:
                        import alpha_live
                        if active or any(o.get("status")!="COMPLETE" for o in lv.get("orders",[])[-5:]):
                            alpha_live.execute(args.db)
                        if time.time()-globals().get("_FUNDS_AT",0)>300:
                            globals()["_FUNDS_AT"]=time.time()
                            alpha_live.refresh_funds(args.db)
                        state=alpha_paper.access(args.db)
                    except Exception as exc:
                        log.exception("LIVE execution error (%s)",type(exc).__name__)
                log.info("%s | armed=%s | open=%s | closed=%s | equity=%.2f | fo=%s",state["worker_status"],state["running"],len(state["positions"]),len(state["closed"]),state["equity"],
                         ("; ".join(f"{i}:{n}" for i,n in ((state.get("fo") or {}).get("notes") or {}).items())
                          +" | mcx: "+"; ".join(f"{k}:{n}" for k,n in ((state.get("mcx") or {}).get("notes") or {}).items()))[:400])
            except Exception as exc:
                log.error("Worker cycle failed (%s)",type(exc).__name__)
                if args.once:raise
            if args.once:return
            time.sleep(20 if active else 30)


if __name__=="__main__":
    main()
