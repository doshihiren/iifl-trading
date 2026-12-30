"""Read-only probe for Awelion Alpha derivatives engines. Sends NO orders.

Shows how IIFL describes futures / options / currency contracts and whether quotes come back,
so the F&O paper engines are built on the real schema, not guesses.

    cd /root/iifl-alpha-beta
    IIFL_ENV_FILE=/root/iifl/.env BOT_DB_FILE=/root/iifl-alpha-runtime/data/alpha-runtime.db \
      /root/iifl-alpha-runtime/venv/bin/python alpha_fo_probe.py
"""
import json
import os
import sys
from collections import Counter

os.environ["LIVE_TRADING"] = "false"
os.environ["IIFL_TRADING_IP_AUTHORIZED"] = "false"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def short(obj, n=700):
    s = json.dumps(obj, default=str)
    return s if len(s) <= n else s[:n] + "…"


def main():
    from networking import force_ipv6
    force_ipv6()
    import instruments
    import market_data

    found = {}
    for ex in ("NSEFO", "NSECURR", "NSECD", "BSEFO", "NSEINDEX", "INDICES"):
        try:
            rows = instruments.get_contracts(ex)
            found[ex] = rows
            print(f"\n=== {ex}: {len(rows):,} contracts · keys: {sorted(rows[0].keys()) if rows else []}")
            for k in ("instrumentType", "series", "optionType", "segment", "instrumentName"):
                if rows and k in rows[0]:
                    print(f"  {k}: {Counter(str(r.get(k)) for r in rows).most_common(8)}")
        except Exception as e:  # noqa: BLE001
            print(f"\n=== {ex}: not available ({type(e).__name__}: {str(e)[:120]})")

    fo = found.get("NSEFO") or []
    nifty = [r for r in fo if "NIFTY" == str(r.get("underlyingInstrumentSymbol") or r.get("name") or "").upper()
             or str(r.get("tradingSymbol", "")).upper().startswith("NIFTY")]
    nifty = [r for r in nifty if "BANK" not in str(r.get("tradingSymbol", "")).upper()
             and "FIN" not in str(r.get("tradingSymbol", "")).upper() and "MID" not in str(r.get("tradingSymbol", "")).upper()]
    print(f"\n=== NIFTY contracts in NSEFO: {len(nifty):,}")
    futs = [r for r in nifty if "FUT" in json.dumps(r).upper()]
    opts = [r for r in nifty if r not in futs]
    for label, sample in (("FUTURE", futs[:2]), ("OPTION", opts[:3])):
        for r in sample:
            print(f"  {label}: {short(r)}")

    def quote(ex, r, label):
        iid = r.get("instrumentId") or r.get("exchangeInstrumentID") or r.get("token")
        try:
            st, body = market_data.market_quote(iid, exchange=ex)
            print(f"\n--- quote {label} {r.get('tradingSymbol')} ({ex} {iid}): HTTP {st}\n    {short(body, 900)}")
            ds, depth = market_data.market_depth(iid, exchange=ex)
            print(f"--- depth: HTTP {ds}\n    {short(depth, 500)}")
        except Exception as e:  # noqa: BLE001
            print(f"\n--- quote {label} failed: {type(e).__name__}: {str(e)[:200]}")

    if futs:
        quote("NSEFO", futs[0], "NIFTY FUT")
    if opts:
        quote("NSEFO", opts[len(opts) // 2], "NIFTY OPTION")
    for ex in ("NSECURR", "NSECD"):
        rows = found.get(ex) or []
        usd = [r for r in rows if "USDINR" in json.dumps(r).upper() and "FUT" in json.dumps(r).upper()]
        if usd:
            print(f"\n  {ex} USDINR FUT sample: {short(usd[0])}")
            quote(ex, usd[0], "USDINR FUT")
            break
    for name in ("NIFTY", "NIFTY 50", "Nifty 50", "NIFTY50"):
        try:
            r = instruments.find_instrument(name, exchange="NSEEQ")
            print(f"\n  index lookup '{name}' on NSEEQ → {short(r, 300)}")
            quote("NSEEQ", r, "NIFTY INDEX")
            break
        except Exception as e:  # noqa: BLE001
            print(f"  index lookup '{name}' on NSEEQ: {type(e).__name__}")
    print("\nDone. Nothing was ordered.")


if __name__ == "__main__":
    main()
