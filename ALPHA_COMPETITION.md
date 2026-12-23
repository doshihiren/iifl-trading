# Awelion Alpha — competition integration, phase 1

## Preview
Use the existing Flask application and sign in to its dashboard. Open `/iifl/alpha`, or the **Awelion Alpha** link in the existing dashboard. This is a server-backed DEMO with fictional quotes/positions and a deterministic replay, not the competition execution adapter. No IIFL order API is called.

## Integration
- `alpha_page.py`: authenticated Flask blueprint; session CSRF header on mutations. Read-only bridge exposes existing broker status and counts of existing bots. A user-requested quote check reuses existing instrument lookup, market_quote and svie_data.parse_quote.
- `alpha_engine.py`: transactional, isolated `alpha-demo.sqlite3` in the existing config.DATA_DIR. Demo controls, position/portfolio P&L, exits, trailing floor, drawdown and daily loss tests. Existing IIFL bot database is not modified by these actions.
- `templates/alpha.html`: mobile-responsive terminal. Demo replay uses the **Step replay** control; no background live order worker. Scanner ranks and equity chart are illustrative. Engine selection changes preferences only.
- API: GET `/iifl/api/alpha/state`, POST `/iifl/api/alpha/action`, GET `/iifl/api/alpha/bridge`, GET `/iifl/api/alpha/quote?symbol=RELIANCE&exchange=NSEEQ`.
- Quote checks do not certify exchange quote freshness or relative volume; missing price/volume/depth or a wide spread is blocked. Exchange code availability must be verified with the competition.
- Reset requires an explicit confirmation and only resets Alpha demo. No live mode endpoint.

## Tests
From the repo root: `python -m unittest discover -s tests -p 'test_alpha_engine.py' -v`.
Install the existing requirements and test Flask endpoints with an authenticated test session before any deployment.

## Before actual competition use
1. Obtain authorized competition API documentation, authentication and sandbox details; confirm approved segments, dates, scoring rules and order limits. Do not use the real-money account for competition orders.
2. Confirm actual quote timestamps, depth/volume fields, contract multipliers, expiry, margin and execution/cancel semantics.
3. Implement/validate real scanner and individual strategy engines, multi-leg hedge reconciliation, cost/slippage, worker heartbeat, stale-data and disconnect handling; run 9-session walk-forward backtests and forward paper tests. The replay does not estimate a win probability.
4. Only after approval, integrate a dedicated competition execution adapter and isolated competition credentials. No live-money switch is provided in phase 1.

Existing main and live services must remain unchanged until the branch is reviewed. The proposed 5% drawdown preference and 1.5% daily loss threshold are illustrative and don't guarantee actual exits.
