import MetaTrader5 as mt5
from datetime import datetime

# Optional: set path explicitly if MT5 isn't found automatically
# terminal_path = r"C:\Program Files\MetaTrader 5\terminal64.exe"

def main():
    # Initialize connection to the MT5 terminal
    if not mt5.initialize():  # or mt5.initialize(path=terminal_path)
        print("initialize() failed")
        print("error:", mt5.last_error())
        return

    # Basic terminal/account info
    account = mt5.account_info()
    if account is None:
        print("account_info() failed")
        print("error:", mt5.last_error())
        mt5.shutdown()
        return

    print("Connected at:", datetime.now())
    print("Account:", account.login, "Balance:", account.balance, "Equity:", account.equity)

    symbol = "YM"
    if not mt5.symbol_select(symbol, True):
        print(f"symbol_select({symbol}) failed")
        print("error:", mt5.last_error())
        mt5.shutdown()
        return

    tick = mt5.symbol_info_tick(symbol)
    print(symbol, "bid:", tick.bid, "ask:", tick.ask)

    mt5.shutdown()

if __name__ == "__main__":
    main()
