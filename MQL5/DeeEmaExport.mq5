//+------------------------------------------------------------------+
//|                                                 DeeEmaExport.mq5 |
//|                                            Copyright 2026        |
//|                                             https://www.mql5.com |
//+------------------------------------------------------------------+
#property copyright "Copyright 2026"
#property link      "https://www.mql5.com"
#property version   "1.00"
//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
// File: MQL5/Experts/DeeEmaExport.mq5
#property strict

input string ExportFile = "dee_ema60.csv";
input ENUM_TIMEFRAMES Timeframe = PERIOD_M5;
input int EmaPeriod = 14;
input int TimerSeconds = 1;

int ema_handle = INVALID_HANDLE;

void WriteEmaSnapshot() {
   if (ema_handle == INVALID_HANDLE) return;
   double ema_buf[2];
   if (CopyBuffer(ema_handle, 0, 0, 2, ema_buf) < 2) return;

   double ema_now = ema_buf[0];

   
   int fh = FileOpen(ExportFile, FILE_WRITE | FILE_TXT | FILE_COMMON);
if (fh != INVALID_HANDLE) {
   FileWriteString(fh, DoubleToString(ema_now, _Digits));
   FileClose(fh);
}

}

int OnInit() {
   ema_handle = iMA(_Symbol, Timeframe, EmaPeriod, 0, MODE_EMA, PRICE_CLOSE);
   if (ema_handle == INVALID_HANDLE) return INIT_FAILED;
   if (TimerSeconds > 0) {
      EventSetTimer(TimerSeconds);
   }
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason) {
   EventKillTimer();
   if (ema_handle != INVALID_HANDLE) IndicatorRelease(ema_handle);
}

void OnTick() {
   WriteEmaSnapshot();
}

void OnTimer() {
   WriteEmaSnapshot();
}
