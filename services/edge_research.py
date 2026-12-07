"""Edge research on long US30 bar history: does any rule win often AND make money?

Everything here runs on broker bars (bid prices) downloaded from the connected OANDA MT5
terminal. Times are converted with the real server clock (New York + 7 h) and every rule
is expressed in New York wall-clock time, because the cash session is what drives US30.

The simulator is deliberately pessimistic:

* entries fill at the next bar's open, plus the spread for buys and half a point of
  slippage either way;
* a sell's stop and target trigger on the ask (bid + spread);
* when one bar touches both the stop and the target, the stop counts;
* stops pay another half point of slippage; time exits happen at the bar close.

A trade "wins" when its net result after all of the above is positive.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from core.broker_clock import SERVER_AHEAD_OF_NEW_YORK
from core.strategies.gapfade import GapFadeConfig, gap_setup

RESEARCH_DIR = Path("data/research")
SLIPPAGE = 0.5
OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60


def spread_at(minute_of_day: int) -> float:
    """Typical OANDA US30 spread (index points) by New York time, measured from ticks."""
    if OPEN_MIN <= minute_of_day < 14 * 60 + 30:
        return 3.5
    if 14 * 60 + 30 <= minute_of_day < CLOSE_MIN:
        return 2.5
    return 4.0


# region data


@dataclass
class Bars:
    """Bid bars with New York wall-clock minute stamps (naive, minutes since 1970)."""

    timeframe_min: int
    ny_min: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    day: np.ndarray = field(init=False, repr=False)
    minute: np.ndarray = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.day = self.ny_min // 1440
        self.minute = self.ny_min % 1440

    def __len__(self) -> int:
        return len(self.ny_min)

    @classmethod
    def from_mt5(cls, raw: np.ndarray, timeframe_min: int) -> Bars:
        server = raw["time"].astype("i8")
        ny_min = (server - int(SERVER_AHEAD_OF_NEW_YORK.total_seconds())) // 60
        order = np.argsort(ny_min, kind="stable")
        return cls(
            timeframe_min,
            ny_min[order],
            raw["open"].astype("f8")[order],
            raw["high"].astype("f8")[order],
            raw["low"].astype("f8")[order],
            raw["close"].astype("f8")[order],
            raw["tick_volume"].astype("f8")[order],
        )

    def slice(self, mask: np.ndarray) -> Bars:
        return Bars(
            self.timeframe_min,
            self.ny_min[mask],
            self.open[mask],
            self.high[mask],
            self.low[mask],
            self.close[mask],
            self.volume[mask],
        )


def ny_day_to_date(day: int) -> date:
    return date(1970, 1, 1) + timedelta(days=int(day))


def download(timeframe: str, terminal_path: str | None, count: int = 99_000) -> Path:
    """Save the most recent `count` closed bars as raw MT5 records (server clock)."""
    import MetaTrader5 as mt5

    args = (terminal_path,) if terminal_path else ()
    if not mt5.initialize(*args, timeout=10_000):
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        mt5.symbol_select("US30", True)
        tf = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5}[timeframe]
        # The terminal refuses requests above its "Max bars in chart" setting.
        limit = int(getattr(mt5.terminal_info(), "maxbars", count) or count)
        raw = mt5.copy_rates_from_pos("US30", tf, 1, min(count, limit - 1000))
        if raw is None or not len(raw):
            raise RuntimeError(f"No {timeframe} bars: {mt5.last_error()}")
    finally:
        mt5.shutdown()
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    path = RESEARCH_DIR / f"raw_US30_{timeframe}.npy"
    if path.exists():
        # Keep older history the terminal no longer serves.
        old = np.load(path)
        merged = np.concatenate([old[old["time"] < raw["time"][0]], raw])
        raw = merged
    np.save(path, raw)
    return path


def load(timeframe: str) -> Bars:
    raw = np.load(RESEARCH_DIR / f"raw_US30_{timeframe}.npy")
    return Bars.from_mt5(raw, {"M1": 1, "M5": 5}[timeframe])


# endregion

# region day context


@dataclass
class Day:
    """One New York cash session (09:30-16:00) and the context known at its open."""

    day: int
    start: int  # index of the 09:30 bar
    end: int  # index one past the last cash bar
    open: float
    prev_close: float | None
    prev_high: float | None
    prev_low: float | None
    rsi5: float | None  # 5-day RSI of cash closes, up to yesterday
    daily_atr: float | None  # 14-day average cash-session range, up to yesterday
    weekday: int

    @property
    def date(self) -> date:
        return ny_day_to_date(self.day)


def rsi(values: list[float], period: int) -> float | None:
    if len(values) < period + 1:
        return None
    diffs = np.diff(np.array(values[-(period + 1) :]))
    gain = diffs[diffs > 0].sum()
    loss = -diffs[diffs < 0].sum()
    if gain + loss == 0:
        return 50.0
    return float(100 * gain / (gain + loss))


def build_days(bars: Bars) -> list[Day]:
    days: list[Day] = []
    minute = bars.minute
    cash = (minute >= OPEN_MIN) & (minute < CLOSE_MIN)
    idx = np.flatnonzero(cash)
    if not len(idx):
        return days
    day_of = bars.day[idx]
    cuts = np.flatnonzero(np.diff(day_of)) + 1
    closes: list[float] = []
    ranges: list[float] = []
    prev: tuple[float, float, float] | None = None
    for group in np.split(idx, cuts):
        first, last = int(group[0]), int(group[-1])
        full = (
            minute[first] == OPEN_MIN
            and minute[last] >= CLOSE_MIN - bars.timeframe_min
            and len(group) >= 0.9 * (390 / bars.timeframe_min)
        )
        hi = float(bars.high[group].max())
        lo = float(bars.low[group].min())
        cl = float(bars.close[last])
        if full:
            days.append(
                Day(
                    day=int(bars.day[first]),
                    start=first,
                    end=last + 1,
                    open=float(bars.open[first]),
                    prev_close=prev[0] if prev else None,
                    prev_high=prev[1] if prev else None,
                    prev_low=prev[2] if prev else None,
                    rsi5=rsi(closes, 5),
                    daily_atr=float(np.mean(ranges[-14:]))
                    if len(ranges) >= 14
                    else None,
                    weekday=int((bars.day[first] + 3) % 7),
                )
            )
        # Half days and gaps still update the context for the next day.
        prev = (cl, hi, lo)
        closes.append(cl)
        ranges.append(hi - lo)
    return days


def bar_atr(bars: Bars, period: int = 14) -> np.ndarray:
    prev_close = np.concatenate([[bars.close[0]], bars.close[:-1]])
    tr = np.maximum(
        bars.high - bars.low,
        np.maximum(np.abs(bars.high - prev_close), np.abs(bars.low - prev_close)),
    )
    kernel = np.ones(period) / period
    atr = np.convolve(tr, kernel, mode="full")[: len(tr)]
    atr[: period - 1] = np.nan
    return atr


def session_vwap(bars: Bars, day: Day) -> np.ndarray:
    """VWAP (tick-volume weighted typical price) after each cash bar closes."""
    sl = slice(day.start, day.end)
    typical = (bars.high[sl] + bars.low[sl] + bars.close[sl]) / 3
    vol = np.maximum(bars.volume[sl], 1.0)
    return np.cumsum(typical * vol) / np.cumsum(vol)


# endregion

# region simulator


@dataclass
class Trade:
    rule: str
    day: str
    side: int  # +1 buy, -1 sell
    entry_ny: str
    exit_ny: str
    entry: float
    stop: float
    target: float
    exit: float
    outcome: str
    pnl_points: float
    r: float
    risk_points: float
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def win(self) -> bool:
        return self.pnl_points > 0


def ny_label(bars: Bars, idx: int) -> str:
    stamp = datetime(1970, 1, 1) + timedelta(minutes=int(bars.ny_min[idx]))
    return stamp.strftime("%Y-%m-%d %H:%M")


def simulate(
    bars: Bars,
    rule: str,
    entry_idx: int,
    side: int,
    stop: float,
    target: float,
    last_idx: int,
    meta: dict[str, Any] | None = None,
) -> Trade | None:
    """Enter at the open of `entry_idx`, exit on stop, target or the close of `last_idx`.

    Stop and target are chart (bid) levels; sells see them through the ask.
    """
    if entry_idx >= len(bars) or last_idx < entry_idx:
        return None
    spread = spread_at(int(bars.minute[entry_idx]))
    if side > 0:
        fill = bars.open[entry_idx] + spread + SLIPPAGE
        if not (stop < fill < target):
            return None
    else:
        fill = bars.open[entry_idx] - SLIPPAGE
        if not (target < fill < stop):
            return None
    outcome, exit_idx, exit_price = "time", last_idx, math.nan
    for k in range(entry_idx, last_idx + 1):
        s = spread_at(int(bars.minute[k]))
        if side > 0:
            hit_stop = bars.low[k] <= stop
            hit_target = bars.high[k] >= target
        else:
            hit_stop = bars.high[k] + s >= stop
            hit_target = bars.low[k] + s <= target
        if hit_stop:
            # Gaps through the stop fill at the bar open, never better than the stop.
            if side > 0:
                level = min(stop, bars.open[k]) if k > entry_idx else stop
                exit_price = level - SLIPPAGE
            else:
                level = max(stop, bars.open[k] + s) if k > entry_idx else stop
                exit_price = level + SLIPPAGE
            outcome, exit_idx = "stop", k
            break
        if hit_target:
            outcome, exit_idx, exit_price = "target", k, target
            break
    if outcome == "time":
        s = spread_at(int(bars.minute[last_idx]))
        exit_price = bars.close[last_idx] if side > 0 else bars.close[last_idx] + s
    pnl = (exit_price - fill) * side
    risk = abs(fill - stop) + SLIPPAGE
    return Trade(
        rule=rule,
        day=ny_label(bars, entry_idx)[:10],
        side=side,
        entry_ny=ny_label(bars, entry_idx),
        exit_ny=ny_label(bars, exit_idx),
        entry=round(float(fill), 2),
        stop=round(float(stop), 2),
        target=round(float(target), 2),
        exit=round(float(exit_price), 2),
        outcome=outcome,
        pnl_points=round(float(pnl), 2),
        r=round(float(pnl / risk), 4),
        risk_points=round(float(risk), 2),
        meta=meta or {},
    )


def index_at(bars: Bars, day: Day, minute: int) -> int | None:
    """Index of the bar that starts at (or first after) `minute` within the day."""
    mins = bars.minute[day.start : day.end]
    pos = int(np.searchsorted(mins, minute))
    if pos >= len(mins):
        return None
    return day.start + pos


def last_before(bars: Bars, day: Day, minute: int) -> int:
    """Index of the last cash bar that starts before `minute`."""
    mins = bars.minute[day.start : day.end]
    pos = int(np.searchsorted(mins, minute)) - 1
    return day.start + max(0, pos)


# endregion

# region metrics


def metrics(trades: list[Trade]) -> dict[str, Any]:
    if not trades:
        return {"n": 0}
    r = np.array([t.r for t in trades])
    pts = np.array([t.pnl_points for t in trades])
    wins = pts > 0
    gross_win = pts[wins].sum()
    gross_loss = -pts[~wins].sum()
    by_day: dict[str, float] = {}
    for t in trades:
        by_day[t.day] = by_day.get(t.day, 0.0) + t.r
    equity = np.cumsum(r)
    drawdown = float((equity - np.maximum.accumulate(np.maximum(equity, 0))).min())
    return {
        "n": len(trades),
        "win_rate": round(float(wins.mean()), 3),
        "avg_r": round(float(r.mean()), 3),
        "sum_r": round(float(r.sum()), 2),
        "avg_win_r": round(float(r[wins].mean()), 3) if wins.any() else None,
        "avg_loss_r": round(float(r[~wins].mean()), 3) if (~wins).any() else None,
        "profit_factor": round(float(gross_win / gross_loss), 2)
        if gross_loss > 0
        else None,
        "points": round(float(pts.sum()), 1),
        "worst_day_r": round(min(by_day.values()), 2),
        "max_drawdown_r": round(drawdown, 2),
        "t_stat": round(float(r.mean() / (r.std(ddof=1) / math.sqrt(len(r)))), 2)
        if len(r) > 2 and r.std(ddof=1) > 0
        else None,
    }


# endregion

# region rules
#
# Every rule takes (bars, days, params) and yields trades. Parameters are plain numbers
# so a grid can explore them; the docstring says what the rule means in words.

Rule = Callable[[Bars, list[Day], dict[str, Any]], Iterator[Trade]]


def rule_gap_fade(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Small overnight gap: at 09:30 trade back toward yesterday's 16:00 close.

    Uses the live strategy's own decision (core.strategies.gapfade.gap_setup), so the
    research and the engine cannot drift apart. Gap = 09:30 open minus the prior cash
    close, as a % of price; trade gaps in [gap_min, gap_max) when the 5-day RSI is at
    least rsi_min. Target: `fill` of the gap. Stop: `stop_gap` gap sizes beyond the open
    (optionally capped at `stop_cap_pts`). Exit at `exit_min` otherwise.
    """
    for d in days:
        if p.get("skip_monday") and d.weekday == 0:
            continue
        cfg = GapFadeConfig(
            gap_min_pct=p["gap_min"],
            gap_max_pct=p["gap_max"],
            fill=p["fill"],
            stop_gap=p["stop_gap"],
            rsi_min=-1.0 if p.get("rsi_min") is None else float(p["rsi_min"]),
        )
        setup = gap_setup(d.prev_close, d.open, d.rsi5, cfg)
        if not setup.ready:
            continue
        stop = setup.stop
        if p.get("stop_cap_pts") and setup.stop_distance > p["stop_cap_pts"]:
            # A small account cannot afford a wide stop at the minimum lot.
            stop = d.open + math.copysign(p["stop_cap_pts"], setup.gap_points)
        side = 1 if setup.side == "BUY" else -1
        last = last_before(bars, d, p["exit_min"])
        yield from _maybe(
            simulate(
                bars,
                "gap_fade",
                d.start,
                side,
                stop,
                setup.target,
                last,
                {"gap_pct": round(setup.gap_pct, 3), "rsi": d.rsi5},
            )
        )


def rule_open_fade(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Opening overreaction: fade a first-`window` move that is large versus normal.

    Move = close at 09:30+window minus the 09:30 open. If it exceeds `mult` times its
    20-day average absolute size, fade it at the next bar. Target: `retrace` of the move
    given back. Stop: the move's extreme plus `buffer` x the move.
    """
    history: list[float] = []
    for d in days:
        end_idx = index_at(bars, d, OPEN_MIN + p["window"])
        if end_idx is None:
            continue
        sig = end_idx - 1
        move = bars.close[sig] - d.open
        avg = float(np.mean(history[-20:])) if len(history) >= 20 else None
        history.append(abs(move))
        if avg is None or abs(move) < p["mult"] * avg:
            continue
        side = -1 if move > 0 else 1
        seg = slice(d.start, end_idx)
        extreme = bars.high[seg].max() if move > 0 else bars.low[seg].min()
        stop = extreme + np.sign(move) * p["buffer"] * abs(move)
        target = bars.close[sig] - move * p["retrace"]
        last = last_before(bars, d, p["exit_min"])
        yield from _maybe(
            simulate(bars, "open_fade", end_idx, side, stop, target, last)
        )


def rule_vwap_fade(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Stretch from VWAP: when a bar closes `dev` bar-ATRs away from the session VWAP
    inside the time window, fade it. Target: `to_vwap` of the way back to VWAP. Stop:
    `stop_atr` bar-ATRs beyond the entry. One trade at a time, `max_trades` per day.
    Optional: skip days whose morning range is above its 20-day median.
    """
    atr = bar_atr(bars, 14)
    morning_ranges: list[float] = []
    for d in days:
        vwap = session_vwap(bars, d)
        noon = index_at(bars, d, 11 * 60 + 30) or d.end
        morning = float(
            bars.high[d.start : noon].max() - bars.low[d.start : noon].min()
        )
        median = (
            float(np.median(morning_ranges[-20:]))
            if len(morning_ranges) >= 20
            else None
        )
        morning_ranges.append(morning)
        if p.get("quiet_only") and (median is None or morning > median):
            continue
        taken, free_from = 0, d.start
        for i in range(d.start, d.end - 1):
            m = int(bars.minute[i])
            if m < p["start_min"] or m >= p["end_min"] or i < free_from:
                continue
            a = atr[i]
            if not np.isfinite(a) or a <= 0:
                continue
            off = bars.close[i] - vwap[i - d.start]
            if abs(off) < p["dev"] * a:
                continue
            side = -1 if off > 0 else 1
            entry_ref = bars.close[i]
            target = entry_ref - off * p["to_vwap"]
            stop = entry_ref - side * p["stop_atr"] * a
            last = last_before(bars, d, p["exit_min"])
            trade = simulate(bars, "vwap_fade", i + 1, side, stop, target, last)
            if trade is None:
                continue
            yield trade
            taken += 1
            free_from = _index_of_label(bars, d, trade.exit_ny) + 1
            if taken >= p["max_trades"]:
                break


def rule_noise_fade(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Inside the 'noise area' (Zarattini et al.): sigma(t) = 14-day mean of
    |close(t)/open - 1| at each time of day. When price is `depth` x sigma away from the
    open but still inside the band, fade toward the open (target `to_open` of the way).
    Stop: `stop_sigma` x sigma beyond the band. If the band broke earlier, skip the day.
    """
    step = bars.timeframe_min
    slots = (CLOSE_MIN - OPEN_MIN) // step
    history: list[np.ndarray] = []
    for d in days:
        moves = np.full(slots, np.nan)
        for i in range(d.start, d.end):
            k = (int(bars.minute[i]) - OPEN_MIN) // step
            if 0 <= k < slots:
                moves[k] = abs(bars.close[i] / d.open - 1)
        sigma = (
            np.nanmean(np.array(history[-14:]), axis=0) if len(history) >= 14 else None
        )
        history.append(moves)
        if sigma is None:
            continue
        broken, taken, free_from = False, 0, d.start
        for i in range(d.start, d.end - 1):
            k = (int(bars.minute[i]) - OPEN_MIN) // step
            if not (0 <= k < slots) or not np.isfinite(sigma[k]):
                continue
            band = sigma[k] * d.open
            off = bars.close[i] - d.open
            if abs(off) > band:
                broken = True
            m = int(bars.minute[i])
            if broken or m < p["start_min"] or m >= p["end_min"] or i < free_from:
                continue
            if abs(off) < p["depth"] * band:
                continue
            side = -1 if off > 0 else 1
            target = bars.close[i] - off * p["to_open"]
            stop = d.open + np.sign(off) * band * (1 + p["stop_sigma"])
            last = last_before(bars, d, p["exit_min"])
            trade = simulate(bars, "noise_fade", i + 1, side, stop, target, last)
            if trade is None:
                continue
            yield trade
            taken += 1
            free_from = _index_of_label(bars, d, trade.exit_ny) + 1
            if taken >= p["max_trades"]:
                break


def rule_failed_orb(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Failed opening-range breakout: a bar closes outside the first `window` minutes'
    range, then within `within` bars one closes back inside. Fade toward the other side:
    target `to_other` of the range from the edge. Stop beyond the breakout extreme plus
    `buffer` x range. One trade per day, entries until `last_entry_min`.
    """
    for d in days:
        or_end = index_at(bars, d, OPEN_MIN + p["window"])
        if or_end is None:
            continue
        hi = bars.high[d.start : or_end].max()
        lo = bars.low[d.start : or_end].min()
        rng = hi - lo
        if rng <= 0:
            continue
        out_side, out_idx, extreme = 0, None, None
        for i in range(or_end, d.end - 1):
            if bars.minute[i] >= p["last_entry_min"]:
                break
            c = bars.close[i]
            if out_side == 0:
                if c > hi:
                    out_side, out_idx, extreme = 1, i, bars.high[i]
                elif c < lo:
                    out_side, out_idx, extreme = -1, i, bars.low[i]
                continue
            extreme = (
                max(extreme, bars.high[i])
                if out_side > 0
                else min(extreme, bars.low[i])
            )
            if i - out_idx > p["within"]:
                break
            inside = lo <= c <= hi
            if not inside:
                continue
            side = -out_side
            edge = hi if out_side > 0 else lo
            target = edge - out_side * p["to_other"] * rng
            stop = extreme + out_side * p["buffer"] * rng
            last = last_before(bars, d, p["exit_min"])
            yield from _maybe(
                simulate(bars, "failed_orb", i + 1, side, stop, target, last)
            )
            break


def rule_rsi2(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Short-horizon reversion: RSI(2) of bar closes below `lo` (buy) or above 100-lo
    (sell), optionally only with the `trend_len`-bar average. Target `target_atr` bar-ATRs,
    stop `stop_atr` bar-ATRs, exit by `hold` bars or the time exit.
    """
    atr = bar_atr(bars, 14)
    closes = bars.close
    for d in days:
        free_from = d.start
        taken = 0
        for i in range(max(d.start, 3), d.end - 1):
            m = int(bars.minute[i])
            if m < p["start_min"] or m >= p["end_min"] or i < free_from:
                continue
            diffs = np.diff(closes[i - 2 : i + 1])
            gain, loss = diffs[diffs > 0].sum(), -diffs[diffs < 0].sum()
            value = 50.0 if gain + loss == 0 else 100 * gain / (gain + loss)
            side = 1 if value < p["lo"] else -1 if value > 100 - p["lo"] else 0
            if side == 0:
                continue
            if p.get("trend_len"):
                n = p["trend_len"]
                if i < n:
                    continue
                avg = closes[i - n + 1 : i + 1].mean()
                if (closes[i] - avg) * side < 0:
                    continue
            a = atr[i]
            if not np.isfinite(a) or a <= 0:
                continue
            target = closes[i] + side * p["target_atr"] * a
            stop = closes[i] - side * p["stop_atr"] * a
            last = min(i + p["hold"], last_before(bars, d, p["exit_min"]))
            trade = simulate(bars, "rsi2", i + 1, side, stop, target, last)
            if trade is None:
                continue
            yield trade
            taken += 1
            free_from = _index_of_label(bars, d, trade.exit_ny) + 1
            if taken >= p["max_trades"]:
                break


def rule_pdl_reject(bars: Bars, days: list[Day], p: dict[str, Any]) -> Iterator[Trade]:
    """Prior-day high/low rejection: price trades through yesterday's cash high (low)
    after 10:00, then a bar closes back inside. Fade: target `target_frac` of the daily
    ATR, stop beyond today's extreme plus `buffer` x daily ATR.
    """
    for d in days:
        if d.prev_high is None or d.daily_atr is None:
            continue
        probed = 0
        extreme = None
        for i in range(d.start, d.end - 1):
            m = int(bars.minute[i])
            if m >= p["last_entry_min"]:
                break
            if probed == 0:
                if m >= p["start_min"] and bars.high[i] > d.prev_high:
                    probed, extreme = 1, bars.high[i]
                elif m >= p["start_min"] and bars.low[i] < d.prev_low:
                    probed, extreme = -1, bars.low[i]
                else:
                    continue
            extreme = (
                max(extreme, bars.high[i]) if probed > 0 else min(extreme, bars.low[i])
            )
            level = d.prev_high if probed > 0 else d.prev_low
            if (bars.close[i] - level) * probed >= 0:
                continue
            side = -probed
            target = bars.close[i] + side * p["target_frac"] * d.daily_atr
            stop = extreme + probed * p["buffer"] * d.daily_atr
            last = last_before(bars, d, p["exit_min"])
            yield from _maybe(
                simulate(bars, "pdl_reject", i + 1, side, stop, target, last)
            )
            break


def _maybe(trade: Trade | None) -> Iterator[Trade]:
    if trade is not None:
        yield trade


def _index_of_label(bars: Bars, day: Day, label: str) -> int:
    stamp = datetime.strptime(label, "%Y-%m-%d %H:%M")
    minutes = int((stamp - datetime(1970, 1, 1)).total_seconds() // 60)
    pos = int(np.searchsorted(bars.ny_min[day.start : day.end], minutes))
    return day.start + pos


H = 60
RULES: dict[str, tuple[Rule, dict[str, list[Any]]]] = {
    "gap_fade": (
        rule_gap_fade,
        {
            "gap_min": [0.05, 0.1, 0.15],
            "gap_max": [0.3, 0.5, 0.8],
            "fill": [0.5, 0.75, 1.0],
            "stop_gap": [1.0, 1.5, 2.5],
            "exit_min": [11 * H, 12 * H, 15 * H + 30],
            "skip_monday": [False, True],
            "rsi_min": [None, 50],
        },
    ),
    "open_fade": (
        rule_open_fade,
        {
            "window": [10, 15, 30],
            "mult": [1.0, 1.5, 2.0],
            "retrace": [0.3, 0.5, 0.75],
            "buffer": [0.1, 0.3, 0.6],
            "exit_min": [11 * H, 12 * H, 15 * H + 30],
        },
    ),
    "vwap_fade": (
        rule_vwap_fade,
        {
            "start_min": [10 * H, 11 * H + 30],
            "end_min": [14 * H, 15 * H],
            "dev": [2.0, 3.0, 4.0],
            "to_vwap": [0.5, 0.75, 1.0],
            "stop_atr": [2.0, 3.0, 4.0],
            "exit_min": [15 * H + 30],
            "max_trades": [1, 3],
            "quiet_only": [False, True],
        },
    ),
    "noise_fade": (
        rule_noise_fade,
        {
            "start_min": [10 * H],
            "end_min": [14 * H + 30],
            "depth": [0.6, 0.75, 0.9],
            "to_open": [0.3, 0.5, 1.0],
            "stop_sigma": [0.25, 0.5, 1.0],
            "exit_min": [15 * H + 30],
            "max_trades": [1, 2],
        },
    ),
    "failed_orb": (
        rule_failed_orb,
        {
            "window": [15, 30],
            "within": [1, 2, 4],
            "to_other": [0.25, 0.5, 1.0],
            "buffer": [0.1, 0.25, 0.5],
            "last_entry_min": [12 * H, 14 * H],
            "exit_min": [15 * H + 30],
        },
    ),
    "rsi2": (
        rule_rsi2,
        {
            "start_min": [10 * H],
            "end_min": [15 * H],
            "lo": [5, 10],
            "trend_len": [0, 50],
            "target_atr": [0.5, 1.0, 1.5],
            "stop_atr": [1.5, 2.5, 4.0],
            "hold": [3, 6, 12],
            "exit_min": [15 * H + 30],
            "max_trades": [2, 5],
        },
    ),
    "pdl_reject": (
        rule_pdl_reject,
        {
            "start_min": [OPEN_MIN, 10 * H],
            "target_frac": [0.1, 0.2, 0.3],
            "buffer": [0.05, 0.1, 0.2],
            "last_entry_min": [13 * H, 15 * H],
            "exit_min": [15 * H + 30],
        },
    ),
}


def grid(space: dict[str, list[Any]]) -> Iterable[dict[str, Any]]:
    keys = list(space)
    for combo in itertools.product(*(space[k] for k in keys)):
        yield dict(zip(keys, combo, strict=True))


# endregion

# region study


@dataclass
class Result:
    rule: str
    params: dict[str, Any]
    train: dict[str, Any]
    test: dict[str, Any]
    neighbours_ok: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def qualifies(m: dict[str, Any], min_n: int, min_win: float) -> bool:
    return (
        m.get("n", 0) >= min_n
        and m["win_rate"] >= min_win
        and m["avg_r"] > 0.03
        and (m.get("profit_factor") or 0) > 1.1
    )


def run_study(
    bars: Bars,
    split: date,
    rules: list[str] | None = None,
    min_n: int = 30,
    min_win: float = 0.6,
    progress: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Grid every rule on the train period, then report the qualifiers on the test period.

    Selection only ever looks at the train period. The test numbers are reported for
    every train qualifier, not just the best, so a lucky pick cannot hide.
    """
    days = build_days(bars)
    split_day = (split - date(1970, 1, 1)).days
    train_days = [d for d in days if d.day < split_day]
    test_days = [d for d in days if d.day >= split_day]
    report: dict[str, Any] = {
        "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "timeframe_min": bars.timeframe_min,
        "train": [str(train_days[0].date), str(train_days[-1].date), len(train_days)],
        "test": [str(test_days[0].date), str(test_days[-1].date), len(test_days)],
        "criteria": {
            "min_n": min_n,
            "min_win": min_win,
            "min_avg_r": 0.03,
            "min_pf": 1.1,
        },
        "rules": {},
    }
    for name in rules or list(RULES):
        func, space = RULES[name]
        tested = 0
        rows: list[Result] = []
        for params in grid(space):
            tested += 1
            tr = metrics(list(func(bars, train_days, params)))
            if not qualifies(tr, min_n, min_win):
                continue
            te = metrics(list(func(bars, test_days, params)))
            rows.append(Result(name, params, tr, te))
        rows.sort(
            key=lambda r: r.train["avg_r"] * math.sqrt(r.train["n"]), reverse=True
        )
        progress(f"{name}: {tested} combinations, {len(rows)} pass on train")
        report["rules"][name] = {
            "tested": tested,
            "qualified": len(rows),
            "qualified_and_held": sum(
                1
                for r in rows
                if r.test.get("n", 0) >= 10
                and r.test.get("avg_r", -1) > 0
                and r.test.get("win_rate", 0) >= min_win
            ),
            "top": [r.to_dict() for r in rows[:15]],
        }
    return report


# endregion
