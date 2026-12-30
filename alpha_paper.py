"""Local virtual equity ledger; no broker order methods. All price fills are simulated."""
import json
import math
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import alpha_engine
import alpha_fo

IST = ZoneInfo("Asia/Kolkata")
UNIVERSE = ("RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN", "LT", "AXISBANK")
STRATEGY = "Equity momentum"
DEFAULTS = {**alpha_engine.DEFAULTS, "overnight": False}


def seed():
    return dict(mode="PAPER", running=False, settings=dict(DEFAULTS), enabled=[False]*7,
                positions=[], closed=[], activity=[], initial_other_pnl=0, peak_equity=DEFAULTS["capital"],
                max_drawdown=0, session_start_equity=DEFAULTS["capital"], revision=0,
                next_id=1, day=None, sessions_seen=0, samples={}, scanner=[], quotes=[], history=[],
                heartbeat=None, worker_status="NOT STARTED", exit_requested=[], halt=None, last_entry={})


def stamp(now):
    return now.astimezone(timezone.utc).isoformat(timespec="seconds")


def snapshot(s):
    alpha_engine.snapshot(s)
    s["equity_history"] = s["history"]
    return s


def event(s, title, detail, color="muted"):
    alpha_engine.event(s, title, detail, color)


def risk(s):
    value = alpha_engine.equity(s)
    s["peak_equity"] = max(s["peak_equity"], value)
    current_dd = (s["peak_equity"]-value)/s["peak_equity"]*100
    s["max_drawdown"] = max(s["max_drawdown"], current_dd)
    day_loss = max(0, (s["session_start_equity"]-value)/max(1,s["session_start_equity"])*100)
    reason = ("MAX_DRAWDOWN" if s["max_drawdown"] >= s["settings"]["dd"] else
              "DAILY_LOSS" if day_loss >= s["settings"]["loss"] else None)
    if reason:
        if s["halt"] != reason:
            event(s,"Risk halt",reason+"; requesting paper exits on executable quotes.","red")
        s["halt"]=reason
        s["running"]=False
        s["exit_requested"]=list({*s["exit_requested"],*(p["id"] for p in s["positions"])})


def action(s, name, body):
    if not isinstance(body,dict):
        raise ValueError("Invalid payload")
    if name=="start":
        risk(s)
        if s["halt"]:
            raise ValueError("Risk halt: "+s["halt"])
        s["running"]=True
        event(s,"Paper bot armed","Worker will enter only on valid market quotes.")
    elif name=="pause":
        s["running"]=False
        event(s,"Paper bot paused","New entries disabled; open positions remain managed.")
    elif name=="exit":
        pid=alpha_engine.number(body.get("id"),1,99999999,"position id",True)
        if not any(p["id"]==pid for p in s["positions"]):
            raise ValueError("Position not open")
        s["exit_requested"]=list({*s["exit_requested"],pid})
    elif name=="exit_all":
        if body.get("confirm")!="EXIT_PAPER": raise ValueError("Explicit paper exit confirmation required")
        s["running"]=False
        s["exit_requested"]=list({*s["exit_requested"],*(p["id"] for p in s["positions"])})
        event(s,"Exit requested","Paper positions will close on executable quotes, not stale prices.")
    elif name=="settings":
        clean=alpha_engine.validate_settings(body)
        if clean["capital"]!=s["settings"]["capital"]:
            if s["positions"] or s["closed"] or s["sessions_seen"]:
                raise ValueError("Starting points locked after session begins")
            s["peak_equity"]=s["session_start_equity"]=clean["capital"]
            s["history"]=[]
        s["settings"]={**clean,"size":s["settings"].get("size") or {}}
        risk(s)
    elif name.startswith("live_"):
        import alpha_live,alpha_report
        engine=int(body.get("engine",-1)) if str(body.get("engine","")).lstrip("-").isdigit() else -1
        status=None
        if engine>=0:
            row=next((r for r in alpha_report.build(s)["strategies"] if r["engine"]==engine),None)
            status=row["readiness"]["status"] if row else None
        alpha_live.action(s,name,body,status)
    elif name=="sizes":
        sz=body.get("size")
        keys={"EQ",*[str(i) for i in range(len(alpha_fo.ENGINES))]}
        if not isinstance(sz,dict) or not set(sz)<=keys:
            raise ValueError("size must map EQ / 0-6 to a multiplier")
        clean={}
        for k,v in sz.items():
            v=float(v)
            if not .25<=v<=5:
                raise ValueError("Size multiplier must be between 0.25× and 5×")
            clean[k]=round(v,2)
        s["settings"]["size"]={**(s["settings"].get("size") or {}),**clean}
        event(s,"Position sizes updated",", ".join(f"{'Equity momentum' if k=='EQ' else alpha_fo.ENGINES[int(k)]} {v}×" for k,v in sorted(clean.items())))
    elif name=="engines":
        en=body.get("enabled")
        if isinstance(en,list) and len(en)==len(alpha_fo.ENGINES)-1:
            en=en+[False]
        if not isinstance(en,list) or len(en)!=len(alpha_fo.ENGINES) or not all(isinstance(x,bool) for x in en):
            raise ValueError(f"enabled must be a list of {len(alpha_fo.ENGINES)} true/false values")
        s["enabled"]=en
        on=[alpha_fo.ENGINES[i] for i,x in enumerate(en) if x]
        event(s,"Engines updated",(", ".join(on) or "derivatives engines off")+" · paper only, real-quote fills")
    elif name in ("reset","step"):
        raise ValueError("Replay/reset disabled for the paper competition ledger")
    else:
        raise ValueError("Unknown paper action; no live execution")
    return s


def access(path, fn=None):
    Path(path).parent.mkdir(parents=True,exist_ok=True)
    con=sqlite3.connect(path,timeout=15)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS alpha_paper (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL)")
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT state FROM alpha_paper WHERE id=1").fetchone()
        s=json.loads(row[0]) if row else seed()
        if fn:
            fn(s)
            s["revision"]+=1
        snapshot(s)
        con.execute("INSERT INTO alpha_paper VALUES(1,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",(json.dumps(s,allow_nan=False),))
        con.commit()
        return s
    finally:
        con.close()


def valid_quote(q, prev, now):
    """Require a fresh exchange timestamp or observed advancing cumulative volume."""
    if alpha_engine.liquidity(q,max_spread_pct=.35)["status"]!="QUOTE CHECK PASSED":
        return False,"Missing/weak liquidity or spread too wide"
    when=q.get("quote_ts")
    if when is not None:
        if not isinstance(when,(int,float)) or not math.isfinite(when) or not -5<=now.timestamp()-when<=90:
            return False,"Stale exchange timestamp"
    elif not prev or q["volume"]<=prev[-1]["volume"]:
        return False,"Awaiting verified volume advance; no exchange timestamp"
    return True,"Fresh two-sided quote"


def exit_position(s,p,q,reason,now):
    # Simulated sell consumes no more than displayed top bid depth; remainder stays open.
    qty=min(p["qty"],int(q["best_bid_qty"]))
    if qty<=0: return
    px=q["best_bid"]
    realized=round((px-p["entry"])*qty,2)
    s["closed"].append({**p,"qty":qty,"margin":p["entry"]*qty,"pnl":realized,
                        "exit":px,"reason":reason,"closed_at":stamp(now),
                        "fills":[{"ts":p["opened_at"],"sym":p["sym"],"side":"BUY","qty":qty,"px":p["entry"],"exchange":"NSEEQ","type":"EQ","note":"entry"},
                                 {"ts":stamp(now),"sym":p["sym"],"side":"SELL","qty":qty,"px":px,"exchange":"NSEEQ","type":"EQ","note":reason}]})
    p["qty"]-=qty
    event(s,p["sym"]+" · Paper sell",f"{qty} @ {px:.2f}; {reason}; P&L {realized:+,.2f}","green" if realized>=0 else "red")
    if not p["qty"]:
        s["positions"].remove(p)
        s["exit_requested"]=[x for x in s["exit_requested"] if x!=p["id"]]
    else:
        p["margin"]=p["entry"]*p["qty"]
        p["pnl"]=round((px-p["entry"])*p["qty"],2)
        p["legs"]=f"Long {p['qty']} shares"
        if p["id"] not in s["exit_requested"]: s["exit_requested"].append(p["id"])


def cycle_mcx(s, mcx, now, calendar_known=True):
    """MCX session tick (09:00–23:30): commodity paper engine only; NSE logic untouched."""
    import alpha_mcx
    s["heartbeat"]=stamp(now)
    t=now.astimezone(IST).strftime("%H:%M")
    if not (s.get("enabled") or [])[7:8] or not s["enabled"][7]:
        if not any(p.get("kind")=="MCX" for p in s["positions"]):
            return
    def new_id():
        pid=s["next_id"];s["next_id"]+=1;return pid
    size_factor=max(.25,1-s["max_drawdown"]/max(1,s["settings"]["dd"])) if s["settings"]["dynamic"] else 1
    if not ("09:15"<=t<"15:30"):
        s["worker_status"]="MCX SESSION" if s["running"] else "MCX SESSION — paused"
    alpha_mcx.cycle(s,dict(now=now.astimezone(IST),t=t,quotes=mcx.get("quotes",{}),contracts=mcx.get("contracts",{}),
        stamp=stamp(now),new_id=new_id,profile=s["settings"]["profile"],size_factor=size_factor,
        can_enter=bool(s["running"] and not s["halt"] and calendar_known),
        event=lambda a,b,c="muted":event(s,a,b,c),equity=lambda:alpha_engine.equity(s),
        free=lambda:alpha_engine.equity(s)-sum(p["margin"] for p in s["positions"])))
    risk(s)
    s["history"]=(s["history"]+[[stamp(now),round(alpha_engine.equity(s),2)]])[-600:]


def cycle(s, quotes, now, market_open, calendar_known=True, fo=None):
    """A tick updates the paper ledger, without any broker order calls."""
    s["heartbeat"]=stamp(now)
    day=now.astimezone(IST).date().isoformat()
    t=now.astimezone(IST).strftime("%H:%M")
    if not market_open:
        s["worker_status"]="MARKET CLOSED — waiting"
        return
    if not calendar_known:
        s["worker_status"]="CALENDAR UNKNOWN — entries blocked"
    else:
        s["worker_status"]="SCANNING" if s["running"] else "PAUSED — monitoring exits"
    if s["day"]!=day:
        s["day"]=day
        s["samples"]={}
        s["sessions_seen"]+=1
        s["session_start_equity"]=alpha_engine.equity(s)
        if s["halt"]=="DAILY_LOSS":
            s["halt"]=None
        event(s,"Market session",day+" · paper ledger")
    good={}; scan=[]; candidates=[]
    for sym in UNIVERSE:
        q=quotes.get(sym)
        prev=s["samples"].get(sym,[])
        if not q:
            scan.append([sym,"Equity","Equity momentum",0,"Rejected","No usable broker quote"])
            continue
        valid,why=valid_quote(q,prev,now)
        # Retain observations to detect changing cumulative volume, even if timestamp absent.
        if all(isinstance(q.get(k),(int,float)) and not isinstance(q[k],bool) and math.isfinite(q[k]) and q[k]>0 for k in ("ltp","volume")):
            if not prev or q["volume"]!=prev[-1]["volume"]:
                s["samples"][sym]=(prev+[dict(ltp=q["ltp"],volume=q["volume"],ts=now.timestamp())])[-8:]
        if not valid:
            scan.append([sym,"Equity","Equity momentum",0,"Rejected",why])
            continue
        good[sym]=q
        hist=s["samples"].get(sym,[])
        if len(hist)<4 or hist[-1]["ts"]-hist[-4]["ts"]<30 or hist[-1]["ts"]-hist[-4]["ts"]>240:
            scan.append([sym,"Equity","Equity momentum",35,"Watch","Warming up: need four changing quotes"])
            continue
        r=q["ltp"]/hist[-4]["ltp"]-1
        inc=hist[-1]["volume"]-hist[-2]["volume"]
        baseline=max(1,(hist[-2]["volume"]-hist[-4]["volume"])/2)
        approved=r>=.0008 and inc>=max(100,baseline*.8) and q["ltp"]>=hist[-2]["ltp"]>=hist[-3]["ltp"]
        score=min(100,max(40,int(65+r*10000))) if approved else 50
        scan.append([sym,"Equity","Equity momentum",score,"Approved" if approved else "Watch",
                     f"Momentum {r*100:.3f}% · recent volume {inc:,.0f}"])
        if approved: candidates.append((score,sym,q))
    s["scanner"]=sorted(scan,key=lambda x:x[3],reverse=True)
    s["quotes"]=[[sym,round(q["ltp"],2),int(q["volume"])] for sym,q in good.items()]
    if not good:s["worker_status"]="NO FRESH LIQUID QUOTES — no entries"
    # Mark at executable bid, not last traded price.
    for p in s["positions"]:
        q=good.get(p["sym"])
        if q:
            p["mark"]=q["best_bid"]
            p["pnl"]=round((p["mark"]-p["entry"])*p["qty"],2)
            p["peak_price"]=max(p["peak_price"],p["mark"])
            p["quote_at"]=stamp(now)
    risk(s)
    for p in list(s["positions"]):
        q=good.get(p["sym"])
        if not q:continue
        reason=None
        if p["id"] in s["exit_requested"]:reason="Requested / risk exit"
        elif not s["settings"]["overnight"] and t>="15:10":reason="Intraday exit"
        elif p["mark"]<=p["stop_px"]:reason="Stop loss"
        elif p["mark"]>=p["target_px"]:reason="Profit target"
        elif s["settings"]["trailing"] and p["peak_price"]>=p["entry"]*1.006 and p["mark"]<=p["entry"]+.55*(p["peak_price"]-p["entry"]):reason="Profit trailing"
        if reason:exit_position(s,p,q,reason,now)
    risk(s)
    if s["running"] and not s["halt"] and calendar_known and "09:20"<=t<"14:55" and s["sessions_seen"]<=s["settings"]["sessions"] and not s["exit_requested"]:
        for _,sym,q in sorted(candidates,reverse=True):
            if sum(1 for x in s["positions"] if x.get("kind") not in ("FO","MCX"))>=3:break
            if any(p["sym"]==sym for p in s["positions"]) or now.timestamp()-s["last_entry"].get(sym,0)<300:continue
            eq=alpha_engine.equity(s)
            free=eq-sum(p["margin"] for p in s["positions"])
            px=q["best_ask"]
            risk_pct={"Conservative":.0015,"Balanced competition":.0025,"Aggressive":.004}[s["settings"]["profile"]]
            dist=px*.005
            size_factor=max(.25,1-s["max_drawdown"]/max(1,s["settings"]["dd"])) if s["settings"]["dynamic"] else 1
            mult=float((s["settings"].get("size") or {}).get("EQ",1.0))
            qty=int(min(eq*risk_pct*size_factor*mult/dist,eq*min(.5,.2*mult)/px,max(0,free)*.9/px,q["best_ask_qty"]*.10,q["best_bid_qty"]*.10))
            if qty<1:continue
            pid=s["next_id"];s["next_id"]+=1
            p=dict(id=pid,sym=sym,name=STRATEGY,legs=f"Long {qty} shares",qty=qty,entry=px,mark=q["best_bid"],margin=round(qty*px,2),pnl=round((q["best_bid"]-px)*qty,2),
                   stop_px=px-dist,target_px=px+2*dist,stop=-round(dist*qty,2),target=round(2*dist*qty,2),peak_price=px,opened_at=stamp(now),quote_at=stamp(now))
            s["positions"].append(p);s["last_entry"][sym]=now.timestamp()
            event(s,sym+" · Paper buy",f"{qty} @ {px:.2f}; stop {p['stop_px']:.2f}, target {p['target_px']:.2f}","green")
            risk(s)
            if not s["running"]:break
    if fo is not None:
        def new_id():
            pid=s["next_id"];s["next_id"]+=1;return pid
        size_factor=max(.25,1-s["max_drawdown"]/max(1,s["settings"]["dd"])) if s["settings"]["dynamic"] else 1
        alpha_fo.cycle(s,dict(now=now.astimezone(IST),t=t,quotes=fo.get("quotes",{}),eq_quotes=good,
            contracts=fo.get("contracts",{}),stamp=stamp(now),new_id=new_id,profile=s["settings"]["profile"],
            can_enter=bool(s["running"] and not s["halt"] and calendar_known and s["sessions_seen"]<=s["settings"]["sessions"]),
            event=lambda a,b,c="muted":event(s,a,b,c),equity=lambda:alpha_engine.equity(s),size_factor=size_factor,
            free=lambda:alpha_engine.equity(s)-sum(p["margin"] for p in s["positions"])))
        risk(s)
    s["history"]=(s["history"]+[[stamp(now),round(alpha_engine.equity(s),2)]])[-600:]
