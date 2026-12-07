# US30 demo trader for OANDA MetaTrader 5

This Windows app connects to an open MetaTrader 5 (MT5) desktop terminal, watches OANDA's US30 index contract, and shows its decisions in a local web dashboard. **Starting the app starts the trading engine.** When the Gap Chase pattern arms and the blended Jev and local-model score qualifies, it can send an order with a stop and target to your OANDA **demo** account. Every order keeps the planned loss within 0.3% of the balance and the target within twice the stop distance. The dashboard also has a button that places a minimum-size demo order and requests its immediate close.

## Does the supplied configuration match your account?

| Check in MT5 | What this repository expects |
| --- | --- |
| Broker and server | OANDA Australia, `OANDA_AU-Demo-1` |
| Account type and currency | Demo, AUD |
| Symbol in Market Watch | `US30` |
| MT5 executable | `C:\Program Files\OANDA MetaTrader 5 Terminal\terminal64.exe` |
| Strategy entries | Whenever OANDA US30 is tradable and the financing safeguard permits entry |
| Strategy | `gapchase`: trend run, small pullback, resume (see [How the Gap Chase strategy trades](#how-the-gap-chase-strategy-trades)) |

The app loads [the locked US30 preset](config/saved_configs/US30.json) each time it starts. If only your OANDA installation directory differs, edit `strategy.params.terminal_path` in that file. For a different server, account currency, or instrument, see [Adapting the app to another MT5 broker](#adapting-the-app-to-another-mt5-broker) before launching it.

## First run on Windows

1. **Prepare MT5.** Open OANDA's MT5 terminal and sign in to the intended demo account. In **Market Watch**, show `US30` and check that its bid and ask are updating during the broker's trading session. Enable **Algo Trading**. Under **Tools → Options → Expert Advisors**, allow algorithmic trading and clear **Disable automated trading via external Python API** if selected. Keep the terminal running.
2. **Install Git and 64-bit Python 3.11.** Open PowerShell and run the following commands. If you already have a checkout, start in its root folder (the folder containing `run.py`) and skip the first two commands.

   ```powershell
   git clone https://github.com/wungschris/ai-trader.git
   cd ai-trader
   py -3.11 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. **Set up Jev scoring.** Create a plain-text file named `.env` beside `run.py`. Add the line below, replacing the placeholder with your TypeSafe API key. The engine sends the proposed trade, the pattern features and recent market observations to Jev for a score. Without any score (Jev or a trained local model), it skips the strategy order. Git ignores `.env`. Keep the key private and enter your broker login in MT5. [TypeSafe scoring API](https://docs.typesafe.ai/api/system-one)

   ```dotenv
   jev_key=YOUR_TYPESAFE_API_KEY
   ```

4. **Start the dashboard.** Run the command below from the same folder and open [the dashboard on this PC](http://127.0.0.1:8000/). It listens on the loopback address and opens without a password. Keep PowerShell running. Closing the browser leaves the engine running. Pressing **Ctrl+C** in the PowerShell window stops the app. Check MT5 for any open position before stopping, since app-managed financing exits require the engine to be running.

   ```powershell
   .\.venv\Scripts\python.exe run.py
   ```

## What to look for on the dashboard

- **Connection & Account** shows the balance, currency, latest heartbeat, and upcoming financing exit in your local time. The broker market indicator infers activity from quotes. MT5's order response determines whether the broker accepts a trade.
- **US30 broker orders** shows the strategy decision, the Jev score, the local model score, the blended score, the order response, and available deal IDs. The **Gap Chase checklist** on the Symbol Monitor tracks the four steps live: trend, pullback, resume, plan. The chart shades the trend run (G) and the pullback candles (C) and draws the trigger, stop and target levels once the pattern is armed.
- **Scoring and risk checks** run on the proposed order. The blended score must reach 50% for a fresh quote and final checks. On an A$1,000 balance, the 0.3% cap budgets up to A$3 of planned stop loss, and the target may not be further than twice the stop distance. MT5 values the loss in account currency, and the app rounds volume down to a valid lot size. Slippage can increase the realized loss. The absolute spread ceiling is 5 US30 index points, and the preset also skips entries whose spread exceeds 20% of the stop distance. The preset caps volume at 0.10 lots, blocks new entries when US30 already has a position or pending order, and applies daily loss and profit limits of 0.6% and 1.2%.
- **Exits** use the strategy stop and target sent to MT5. Once price is one stop distance in profit the engine moves the stop to the entry price. It can also close a position at market after `max_hold_minutes` (off in the preset). Five minutes before the OANDA 5 pm New York financing cutoff, the app blocks entries and requests a close for any remaining strategy position. The deadline follows US daylight saving. Keep the engine and MT5 connected for those closes. A fill requires an executable broker quote. For announced early closes, enter the broker date and New York closing time in `scheduler.oanda_early_closes_new_york` and reload the preset. [OANDA financing](https://www.oanda.com/au-en/trading/financing-costs/) and [Holiday hours](https://www.oanda.com/au-en/trading/holiday-trading-hours/)
- **Local model and replay** lets you replay recent cached sessions from the dashboard, optionally feeding the settled replay trades to the local model, and retrain the model on demand. The panel reports the model's cross-validated skill; the model only scores live setups once it beats the base rate out of sample. Every sample and every fit is also written to `data/local_model/samples.jsonl` and `data/local_model/model.json`, which git tracks; a fresh clone restores the samples from there. Run `python tools/archive_model.py` to commit and push the archive to GitHub as wungschris (it uses `github_key` from `.env`).
- **Run demo order test** sends a minimum-volume buy with protective levels, then requests its close. This explicit button bypasses the strategy and scoring requirements. It still requires the bound demo account, a fresh quote, acceptable spread and risk, and broker permission. Look for **both** the entry and exit deal in **Live Logs**, then confirm the position is closed in MT5.
- **Performance, decisions and locked settings** opens the [history page](http://127.0.0.1:8000/history). Broker deals have tickets and realized results. The forward comparisons use observed quotes to evaluate alternative setups. The local SQLite files under `data/` retain the execution ledger, account binding, and version history across restarts.

## How the Gap Chase strategy trades

The strategy in [core/strategies/gapchase.py](core/strategies/gapchase.py) reads closed M1 candles the way the reference charts are drawn. There is no moving average; the only measurement is "how big is this compared with the recent candles".

1. **Trend.** A run of candles of the same colour (dojis inside the run are allowed): at least `trend_min_candles` long and at least `trend_atr_multiple` typical candle ranges tall, where a typical candle is the average true range over the last `atr_period` candles on the chart. Green run means up, red run means down.
2. **Small pullback.** One to `confirm_max_candles` candles of the opposite colour that give back at most `confirm_max_retrace` of the run. Up to `resume_max_candles` candles of the trend colour may already have closed after it.
3. **Resume.** The live quote passes the high (uptrend) or low (downtrend) of the last closed candle and holds for `post_confirmation_hold_seconds`. The trade goes with the run: buy after a green run, sell after a red run.
4. **Plan.** Stop beyond the pullback extreme plus `stop_buffer_atr` typical candles, sized so the loss is at most `max_loss_pct` of the balance (x). Target `max_reward_multiple` times the stop distance (2x). Once price has moved `breakeven_after_r` stop distances in our favour, the stop moves to the entry. The execution layer repeats the trigger, 2x and x checks on the executable quote before `order_send`.

**Grading the reads.** The dashboard link "Grade the last 20 trend reads" opens `/review`: the last setups the rules would have traded, numbered, with the run and pullback shaded and the result shown. Mark each one "good trend read" or "not a trend", add a note, and Submit. Verdicts land in `data/local_model/verdicts.jsonl`, which git tracks, so they can be read back and used to tune the rules. `python tools/trend_review.py --days 5 --count 20` writes the same page to `data/review/trends.html`.

**Scoring.** Jev and the local model ([services/local_model.py](services/local_model.py), a regularised logistic regression over the setup features) each produce a probability. `score_mode` blends them with `jev_weight` and `local_weight`; `jev_required` can insist on Jev. Settled forward measurements become local-model samples, and the model refits itself when it has at least `local_model_min_samples` and only scores live setups once it beats the base rate out of sample.

**Replay and tuning.** The replay in [services/backtest.py](services/backtest.py) walks cached M1 and tick history with the same hold, spread, risk, breakeven, daily-limit and financing rules. Run it from the repository root; the first run for a session downloads history from the connected terminal into `data/cache`.

```powershell
.\.venv\Scripts\python.exe toolsacktest.py --days 32
.\.venv\Scripts\python.exe toolsacktest.py --days 32 --set trend_atr_multiple=3 --set confirm_max_candles=1
.\.venv\Scripts\python.exe toolsacktest.py --days 32 --train --out dataeplay.json
```

The visual rules have not been tuned for profit yet: the first replay of the preset over five sessions showed 51 setups with 8 targets, 14 breakeven exits and 29 stops (about -A$39 on A$1,000). The review page exists so the trend reads can be judged by eye first; tuning follows the verdicts.

## Adapting the app to another MT5 broker

This release has one demo execution path, selected by `app.py` and the `oanda_demo_jev` preset marker. Editing `config/default_settings.json` or toggling the legacy `live_trading` field does not switch that path. Make the port in a separate checkout with its own `data/` directory so account bindings, open-order reconciliation, and reported results stay with their original broker.

First, open the new broker's **demo** terminal. Record the exact server name, account currency, executable path, and symbol name, including suffixes. In **Market Watch → right-click the symbol → Specification**, check the contract size, price precision, minimum tick, lot limits and step, allowed fills, stop distance, and trading sessions. MT5 Python exposes these as instrument properties. [MetaQuotes symbol reference](https://www.mql5.com/en/docs/python_metatrader5/mt5symbolinfo_py)

| Part to change | Where and what to change |
| --- | --- |
| Preset and startup | Copy [US30.json](config/saved_configs/US30.json) to a broker-specific preset. Set `symbol`, `terminal_path`, volume cap, financing policy, and strategy parameters. Point `create_app()` in [app.py](app.py) at the new file. If you rename the execution marker, update its checks in the app, execution service, monitor, and [mode label](core/models.py) together. |
| Identity and order routing | In [demo_execution.py](services/demo_execution.py), move `SERVER`, the `AUD` currency check, and literal `"US30"` uses to your broker configuration. Use the same symbol for signals, quotes, position and pending-order queries, order requests, history, and closes. Keep the demo-mode, terminal-path, account-binding, and trading-permission checks. Give a separate deployment its own order identifier (`MAGIC`) if it shares an account. |
| Money and price units | In the preset, calibrate `symbol_config.mt5_point_to_index_point`, `value_per_index_point_per_lot_usd`, `commission_per_lot_usd`, spread and gap thresholds, and the `min_lot` and `max_lot` parameters. The shipped planning estimate is 1.51 per full index point per lot in the AUD setup. Verify the value in the new account currency even though the legacy field name ends in `_usd`. Check [plan sizing](core/strategies/gapchase.py) and [final broker sizing](core/live_broker.py) against MT5's estimate for a known entry-to-stop move. [MetaQuotes account-currency profit calculation](https://www.mql5.com/en/docs/python_metatrader5/mt5ordercalcprofit_py) |
| Fill policy and stops | Inspect `DemoExecution.request()` and `submit()` in [demo_execution.py](services/demo_execution.py). They select an advertised fill-or-kill (FOK) or immediate-or-cancel (IOC) mode and run `order_check` before sending. Validate the new symbol's fill mode, tick-size rounding, minimum stop distance, and volume step. `live_order_deviation` is in **MT5 points**. `max_spread` in the execution check is multiplied by **trade tick size**. |
| Broker clock and sessions | The preset's `broker_time_offset_seconds = 7200` corrects the timestamps observed on this OANDA feed. Compare a **moving** raw tick's `time_msc / 1000` with UTC epoch seconds on the new terminal. Use zero if they already agree. Verify M1/M5 bar closes and deal timestamps too, including around daylight-saving changes. [MT5 client](core/mt5_client.py) converts market data and [execution history](services/demo_execution.py) converts deal times. Verify the financing cutoff and market holidays for the new broker. |
| Research, labels, and storage | Review the symbol and New York opening range in [us30_outcomes.py](services/us30_outcomes.py), fixed two-candle cost and size assumptions in [jev_trial.py](services/jev_trial.py), and historical estimates in [paper_monitor.py](services/paper_monitor.py). Update the Jev question and currency/symbol labels in [the execution service](services/demo_execution.py), [dashboard templates](web/templates), and [Jev results display](web/static/jev.js). Use broker-specific ledger paths or separate working directories. |

**Validate the port in order.** Update the broker fixtures in [the execution tests](test/test_demo_execution.py) and run the command below. For a read-only first launch, keep MT5's Algo Trading disabled while you compare the dashboard's symbol, quotes, candle times, EMA, currency, and financing cutoff with the terminal. Once those match and you intend to send a demo order, enable trading and use **Run demo order test**. Compare volume, stop, target, both deal tickets, and net result against MT5 History before relying on automated entries.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s test -p "test_*.py"
```

## If the engine is waiting

| Dashboard or log message | What to check |
| --- | --- |
| Waiting for the configured OANDA demo terminal and account | Match the executable, demo server, symbol, and account currency to the table above. A changed login also fails the stored account binding. |
| Authorization failed (`-6`) | Check the terminal's **Journal** for a login failure or an access-server reconnect. Confirm MT5 has reauthorized on the expected server. |
| Waiting for a current quote / broker reports market closed | Check that bid and ask move in Market Watch, verify the UTC offset, and check the instrument's broker trading session. |
| HOLD, score unavailable, or score below threshold | Inspect the checklist phase and the latest strategy reason. Without a Jev key and without a trained local model there is no score, so entries are skipped; check the root `.env` filename and restart the app after editing it. |
| Order outcome unknown | Check the open position, pending orders, and MT5 deal history before requesting another order. The execution ledger uses broker history to reconcile fills. |
