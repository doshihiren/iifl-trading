"""Read-only probe: how IIFL names MCX (gold, silver, natural gas) contracts and whether quotes come back.
Sends NO orders.

    cd /root/iifl-alpha-beta
    IIFL_ENV_FILE=/root/iifl/.env BOT_DB_FILE=/root/iifl-alpha-runtime/data/alpha-runtime.db \
      /root/iifl-alpha-runtime/venv/bin/python alpha_mcx_probe.py
"""
import json
import os
import sys
from collections import Counter
from datetime import datetime

os.environ["LIVE_TRADING"] = "false"
os.environ["IIFL_TRADING_IP_AUTHORIZED"] = "false"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

NAMES = ("GOLD", "GOLDM", "GOLDPETAL", "GOLDGUINEA", "SILVER", "SILVERM", "SILVERMIC", "NATURALGAS", "NATGASMINI",
         "CRUDEOIL", "CRUDEOILM")


def short(o, n=600):
    s = json.dumps(o, default=str)
    return s if len(s) <= n else s[:n] + "…"


def main():
    from networking import force_ipv6
    force_ipv6()
    import instruments
    from market_data import market_quote
    rows, exch = [], None
    for ex in ("MCXCOMM", "MCX", "MCXFO", "MCXFUT", "NCDEX"):
        try:
            r = instruments.get_contracts(ex)
            print(f"=== {ex}: {len(r):,} contracts · keys: {sorted(r[0].keys()) if r else []}")
            if r:
                print("  instrumentType:", Counter(str(x.get("instrumentType")) for x in r).most_common(8))
            if r and not rows:
                rows, exch = r, ex
        except Exception as e:  # noqa: BLE001
            print(f"=== {ex}: not available ({type(e).__name__}: {str(e)[:100]})")
    if not rows:
        print("No MCX contract file found – tell Claude the output above.")
        return
    today = datetime.now().date()

    def exp(r):
        try:
            return datetime.strptime(str(r.get("expiry", ""))[:11], "%d-%b-%Y").date()
        except ValueError:
            return None
    for name in NAMES:
        futs = sorted((r for r in rows if str(r.get("underlyingInstrumentSymbol") or r.get("underlyingInstrumentName")
                                              or "").upper() == name and "FUT" in str(r.get("instrumentType", "")).upper()
                       and exp(r) and exp(r) >= today), key=exp)
        if not futs:
            print(f"\n{name}: no futures found")
            continue
        r = futs[0]
        print(f"\n{name}: {len(futs)} futures · nearest {short(r, 500)}")
        try:
            st, body = market_quote(r["instrumentId"], exchange=exch)
            print(f"  quote HTTP {st}: {short(body, 600)}")
        except Exception as e:  # noqa: BLE001
            print(f"  quote failed: {type(e).__name__}: {str(e)[:150]}")
    print("\nDone. Nothing was ordered.")


if __name__ == "__main__":
    main()
