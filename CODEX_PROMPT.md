You are a senior Python engineer. Generate a complete, runnable Windows local web trading app that uses MetaTrader 5 (MT5) via the official MetaTrader5 Python package. The app must run locally (localhost) and provide all code/config files. Live trading must be OFF by default and must never call MT5 order_send unless explicitly enabled.

GOAL
Build an MT5 trading web app that:
1) Lets user select a symbol (from MT5 symbols), shows live bid/ask/spread (tick stream)
2) Lists open positions:
   - Live MT5 positions (read-only unless live enabled)
3) Runs auto-trading using a single DEE EMA strategy
4) Has a configurable scheduler: trading allowed only within a daily time window and selected days
5) Has manual Buy/Sell buttons:
   - only execute live if live mode is explicitly enabled
6) Has a logs stream visible in web UI (engine actions, signals, orders, errors)

TECH/STACK
- Backend: FastAPI + Uvicorn
- Frontend: Jinja2 templates + minimal JS (no heavy frameworks)
- Streaming updates: use Server-Sent Events (SSE) for ticks/positions/logs (or WebSocket if easier). Prefer SSE.
- Python: 3.11+ (compatible with 3.10+)
- MT5: MetaTrader5 package; assume MT5 terminal installed and logged in.
- Time handling: INTERNAL TIME MUST BE UTC ALWAYS (timezone-aware). Convert to local only for display. Never use naive datetime for logic.
- No external web calls. Everything runs locally.
- No secrets in code. Optional .env for MT5 login/password/server; if missing, use the currently logged-in terminal session.

PROJECT OUTPUT (must create all files with full contents)
- README.md (setup .venv, run, open UI, live trading enablement, troubleshooting)
- requirements.txt
- .gitignore (.venv, __pycache__, logs, .env, data/*)
- run.py (uvicorn runner)
- app.py (FastAPI create_app + wiring)
- config/default_settings.json (live_trading=false by default)
- core/models.py (pydantic or dataclasses for settings/state)
- core/logging_utils.py (logger + in-memory ring buffer for UI streaming)
- core/mt5_client.py (wrapper around MetaTrader5 calls)
- core/scheduler.py (allowed window and days; UTC internal; local display helper)
- core/risk.py (limits: max positions per symbol, max trades per day; enforce in live)
- core/strategy_loader.py (load strategy by name and params)
- core/strategies/base.py (Strategy interface)
- core/strategies/dee.py
- core/live_broker.py (real order_send; must be gated by live enabled)
- services/engine.py (single engine loop: tick polling, positions refresh, scheduler gate, strategy evaluate, risk checks, broker execute)
- api/routes.py (REST: status, symbols, settings GET/POST, start/stop, manual trade)
- api/stream.py (SSE endpoints for ticks/positions/logs and engine state)
- web/templates/index.html (main dashboard)
- web/templates/settings.html (settings form)
- web/static/app.js (connects to SSE, updates UI tables, logs, status)

FUNCTIONAL REQUIREMENTS (MT5 safety checks for live trading)
- mt5.initialize() must be checked; expose mt5.last_error() on failure
- terminal_info().trade_allowed must be True AND terminal_info().tradeapi_disabled must be False
- Before live order: symbol_info(symbol).trade_mode != 0 AND tick.bid/ask > 0
- Validate volume vs symbol_info.volume_min and volume_step (round to step)
- Filling modes robust: try IOC then FOK then RETURN; handle retcode 10030 Unsupported filling mode; log all retcodes clearly
- Handle and log retcodes like 10017 Trade disabled, 10030 Unsupported filling mode, etc
- Manual Buy/Sell supported in live only when enabled
- Optional: Close position (live). For live, close via opposite deal.

LIVE TRADING ENABLEMENT (very important)
- Default: live_trading=false
- The engine must NEVER call mt5.order_send when live_trading is false
- To enable live trading:
  - user must toggle a setting AND submit confirmation phrase exactly "ENABLE LIVE"
  - UI must show big mode badge: LIVE or DISABLED

SCHEDULER REQUIREMENTS
- Settings include daily start/end time (HH:MM) and allowed_days (Mon..Sun)
- UI shows local time, internal logic uses UTC always
- Engine refuses to place trades outside allowed window, but still streams ticks/positions

STRATEGY REQUIREMENTS
- Strategy operates on historical bars fetched from MT5 (copy_rates_from_pos or copy_rates_range)
- Configurable lookback and EMA period
- DEE: EMA 60-day based signal on close cross
- Strategy must return signals: BUY, SELL, HOLD with metadata

UI REQUIREMENTS
- Dashboard page:
  - connection status, account (balance/equity), engine status (running/stopped)
  - symbol selector, live bid/ask/spread
  - positions: live table
  - controls: start/stop engine, manual buy/sell
  - logs stream (scrolling)
- Settings page:
  - live mode toggle + confirmation field
  - strategy selection + params
  - volume, risk limits
  - scheduler time window + allowed days
  - save button persists to JSON

CODING QUALITY
- type hints, docstrings, clean separation
- robust error handling; server must not crash on MT5 errors
- thread-safe engine loop; do not block request handling
- concise but complete working MVP

DELIVERY FORMAT
Output each file with a clear header:
=== file: path/to/file ===
<full file contents>
Do not omit any files. Do not summarize.
