# US30 demo trader for OANDA MetaTrader 5

This Windows app connects to an open MetaTrader 5 (MT5) desktop terminal, watches OANDA's US30 index contract, and shows its decisions in a local web dashboard. **Starting the app starts the trading engine.** When its price-pattern rules and Jev score both qualify, it can send an order with a stop and target to your OANDA **demo** account. The dashboard also has a button that places a minimum-size demo order and requests its immediate close.

## Does the supplied configuration match your account?

| Check in MT5 | What this repository expects |
| --- | --- |
| Broker and server | OANDA Australia, `OANDA_AU-Demo-1` |
| Account type and currency | Demo, AUD |
| Symbol in Market Watch | `US30` |
| MT5 executable | `C:\Program Files\OANDA MetaTrader 5 Terminal\terminal64.exe` |
| Normal strategy hours | Monday through Friday, 14:30–16:30 **UTC** |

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

3. **Set up Jev scoring.** Create a plain-text file named `.env` beside `run.py`. Add the line below, replacing the placeholder with your TypeSafe API key. The engine sends the proposed trade and recent market observations to Jev for a score. Without a valid score, it skips the strategy order. Git ignores `.env`. Keep the key private and enter your broker login in MT5. [TypeSafe scoring API](https://docs.typesafe.ai/api/system-one)

   ```dotenv
   jev_key=YOUR_TYPESAFE_API_KEY
   ```

4. **Start the dashboard.** Run the command below from the same folder and open [the dashboard on this PC](http://127.0.0.1:8000/). It listens on the loopback address and opens without a password. Keep PowerShell running. Closing the browser leaves the engine running. Pressing **Ctrl+C** in the PowerShell window stops the app. Check MT5 for any open position before stopping, since app-managed session exits require the engine to be running.

   ```powershell
   .\.venv\Scripts\python.exe run.py
   ```

## What to look for on the dashboard

- **Connection & Account** shows the balance, currency, latest heartbeat, and trading window. The broker can be quoting US30 while the strategy's UTC window is closed. The broker market indicator infers activity from quotes. MT5's order response determines whether the broker accepts a trade.
- **US30 broker orders** shows the strategy decision, Jev score, order response, and available deal IDs. DEE2 looks for a directional move and a confirmation on one-minute candles (M1). It uses a 14-period exponential moving average (EMA) from completed five-minute candles (M5), then requires the price to hold beyond the confirmation candle for three seconds. The `ema60` names in older fields refer to this configured EMA. The Python connection supplies everything needed for this preset.
- **Jev and risk checks** run on the proposed order. A score of at least 50% qualifies for a fresh quote and final checks. On an A$1,000 balance, the 0.3% cap budgets up to A$3 of planned stop loss. MT5 values the loss in account currency, and the app rounds volume down to a valid lot size. Slippage can increase the realized loss. The preset caps volume at 0.10 lots, blocks new entries when US30 already has a position or pending order, and applies daily loss and profit limits of 0.6% and 1.2%.
- **Run demo order test** sends a minimum-volume buy with protective levels, then requests its close. This explicit button works outside the strategy window and bypasses the DEE2 and Jev signal requirements. It still requires the bound demo account, a fresh quote, acceptable spread and risk, and broker permission. Look for **both** the entry and exit deal in **Live Logs**, then confirm the position is closed in MT5.
- **Performance, decisions and locked settings** opens the [history page](http://127.0.0.1:8000/history). Broker deals have tickets and realized results. The forward comparisons use observed quotes to evaluate alternative setups. The local SQLite files under `data/` retain the execution ledger, account binding, and version history across restarts.

## Adapting the app to another MT5 broker

This release has one demo execution path, selected by `app.py` and the `oanda_demo_jev` preset marker. Editing `config/default_settings.json` or toggling the legacy `live_trading` field does not switch that path. Make the port in a separate checkout with its own `data/` directory so account bindings, open-order reconciliation, and reported results stay with their original broker.

First, open the new broker's **demo** terminal. Record the exact server name, account currency, executable path, and symbol name, including suffixes. In **Market Watch → right-click the symbol → Specification**, check the contract size, price precision, minimum tick, lot limits and step, allowed fills, stop distance, and trading sessions. MT5 Python exposes these as instrument properties. [MetaQuotes symbol reference](https://www.mql5.com/en/docs/python_metatrader5/mt5symbolinfo_py)

| Part to change | Where and what to change |
| --- | --- |
| Preset and startup | Copy [US30.json](config/saved_configs/US30.json) to a broker-specific preset. Set `symbol`, `terminal_path`, volume cap, UTC hours, and strategy parameters. Point `create_app()` in [app.py](app.py) at the new file. If you rename the execution marker, update its checks in the app, execution service, monitor, and [mode label](core/models.py) together. |
| Identity and order routing | In [demo_execution.py](services/demo_execution.py), move `SERVER`, the `AUD` currency check, and literal `"US30"` uses to your broker configuration. Use the same symbol for signals, quotes, position and pending-order queries, order requests, history, and closes. Keep the demo-mode, terminal-path, account-binding, and trading-permission checks. Give a separate deployment its own order identifier (`MAGIC`) if it shares an account. |
| Money and price units | In the preset, calibrate `symbol_config.mt5_point_to_index_point`, `value_per_index_point_per_lot_usd`, `commission_per_lot_usd`, spread and gap thresholds, and the DEE2 `min_lot` parameter. The shipped planning estimate is 1.51 per full index point per lot in the AUD setup. Verify the value in the new account currency even though the legacy field name ends in `_usd`. Check [DEE2 plan sizing](core/strategies/dee2.py) and [final broker sizing](core/live_broker.py) against MT5's estimate for a known entry-to-stop move. [MetaQuotes account-currency profit calculation](https://www.mql5.com/en/docs/python_metatrader5/mt5ordercalcprofit_py) |
| Fill policy and stops | Inspect `DemoExecution.request()` and `submit()` in [demo_execution.py](services/demo_execution.py). They select an advertised fill-or-kill (FOK) or immediate-or-cancel (IOC) mode and run `order_check` before sending. Validate the new symbol's fill mode, tick-size rounding, minimum stop distance, and volume step. `live_order_deviation` is in **MT5 points**. `max_spread` in the execution check is multiplied by **trade tick size**. |
| Broker clock and sessions | The preset's `broker_time_offset_seconds = 7200` corrects the timestamps observed on this OANDA feed. Compare a **moving** raw tick's `time_msc / 1000` with UTC epoch seconds on the new terminal. Use zero if they already agree. Verify M1/M5 bar closes and deal timestamps too, including around daylight-saving changes. [MT5 client](core/mt5_client.py) converts market data and [execution history](services/demo_execution.py) converts deal times. Set strategy hours in UTC for the intended session. |
| Research, labels, and storage | Review the symbol and New York opening range in [us30_outcomes.py](services/us30_outcomes.py), fixed two-candle cost and size assumptions in [jev_trial.py](services/jev_trial.py), and historical estimates in [paper_monitor.py](services/paper_monitor.py). Update the Jev question and currency/symbol labels in [the execution service](services/demo_execution.py), [dashboard templates](web/templates), and [Jev results display](web/static/jev.js). Use broker-specific ledger paths or separate working directories. |

**Validate the port in order.** Update the broker fixtures in [the execution tests](test/test_demo_execution.py) and run the command below. For a read-only first launch, keep MT5's Algo Trading disabled while you compare the dashboard's symbol, quotes, candle times, EMA, currency, and window with the terminal. Once those match and you intend to send a demo order, enable trading and use **Run demo order test**. Compare volume, stop, target, both deal tickets, and net result against MT5 History before relying on automated entries.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s test -p "test_*.py"
```

## If the engine is waiting

| Dashboard or log message | What to check |
| --- | --- |
| Waiting for the configured OANDA demo terminal and account | Match the executable, demo server, symbol, and account currency to the table above. A changed login also fails the stored account binding. |
| Authorization failed (`-6`) | Check the terminal's **Journal** for a login failure or an access-server reconnect. Confirm MT5 has reauthorized on the expected server. |
| Waiting for a current quote / broker reports market closed | Check that bid and ask move in Market Watch, verify the UTC offset, and check the instrument's broker trading session. |
| HOLD, Jev key missing, or score below threshold | Inspect the latest strategy reason and score. For a missing key, check the root `.env` filename and restart the app after editing it. |
| Order outcome unknown | Check the open position, pending orders, and MT5 deal history before requesting another order. The execution ledger uses broker history to reconcile fills. |
