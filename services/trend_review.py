"""Numbered pictures of recent detector setups for a human to grade, plus the verdict store.

The page draws the candles around each decision, the trend run (blue), the pullback
(amber), the entry, stop and 2x target, and what happened afterwards. Verdicts are saved
to ``data/local_model/verdicts.jsonl`` so they are archived with the model samples.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from services.backtest import ReplayTrade, run_days
from services.history import HistoryStore, bars_to_dicts, trading_days

VERDICTS = Path("data/local_model/verdicts.jsonl")
LOCAL_OFFSET = timedelta(hours=11)


def setup_id(trade: ReplayTrade) -> str:
    return f"{trade.day}:{trade.side}:{trade.entry_utc}"


def build_setups(
    store: HistoryStore,
    params: dict[str, Any],
    days: int,
    count: int,
    before: int = 45,
    after: int = 15,
    last_day=None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    last = last_day or (datetime.now(UTC) - timedelta(days=1)).date()
    sessions = trading_days(last, days)
    trades, summary = run_days(
        store,
        params,
        sessions,
        max_spread_points=float(params.get("max_spread", 50)) * 0.1,
    )
    setups = []
    for trade in trades[-count:]:
        signal = datetime.fromisoformat(trade.signal_utc)
        bars = bars_to_dicts(
            store.bars(
                "M1",
                signal - timedelta(minutes=before),
                signal + timedelta(minutes=after + 1),
            )
        )
        if not bars:
            continue
        decision = next(
            (i for i, b in enumerate(bars) if b["time"] >= int(signal.timestamp())),
            len(bars) - 1,
        )
        closed_last = max(0, decision - 1)
        trend_n = int(trade.pattern.get("trend_candles", 0))
        pullback_n = int(trade.pattern.get("pullback_candles", 0))
        last_bar = bars[closed_last]
        last_colour = (
            1
            if last_bar["close"] > last_bar["open"]
            else (-1 if last_bar["close"] < last_bar["open"] else 0)
        )
        resume_n = 1 if last_colour == (1 if trade.side == "BUY" else -1) else 0
        pullback_idx = list(
            range(closed_last - resume_n - pullback_n + 1, closed_last - resume_n + 1)
        )
        trend_idx = (
            list(range(pullback_idx[0] - trend_n, pullback_idx[0]))
            if pullback_idx
            else []
        )
        for b in bars:
            b["local"] = (
                datetime.fromtimestamp(b["time"], UTC) + LOCAL_OFFSET
            ).strftime("%H:%M")
        setups.append(
            {
                "id": setup_id(trade),
                "day": trade.day,
                "side": trade.side,
                "entry_local": (
                    datetime.fromisoformat(trade.entry_utc) + LOCAL_OFFSET
                ).strftime("%H:%M"),
                "entry": round(trade.entry, 1),
                "sl": round(trade.sl, 1),
                "tp": round(trade.tp, 1),
                "outcome": trade.outcome,
                "r_multiple": trade.r_multiple,
                "pnl": trade.pnl,
                "trend_candles": trend_n,
                "pullback_candles": pullback_n,
                "trend_typical": round(
                    trade.pattern.get("trend_span", 0)
                    / max(trade.pattern.get("atr", 1e-9), 1e-9),
                    1,
                ),
                "retrace": round(trade.pattern.get("retrace", 0) * 100),
                "bars": bars,
                "decision_idx": closed_last,
                "trend_idx": [i for i in trend_idx if 0 <= i < len(bars)],
                "pullback_idx": [i for i in pullback_idx if 0 <= i < len(bars)],
                "features": trade.features,
            }
        )
    summary["range"] = f"{sessions[0]} to {sessions[-1]}"
    return setups, summary


def load_verdicts(path: Path = VERDICTS) -> dict[str, dict[str, Any]]:
    verdicts: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return verdicts
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            verdicts[row["id"]] = row
        except (ValueError, KeyError, TypeError):
            continue
    return verdicts


def save_verdicts(rows: list[dict[str, Any]], path: Path = VERDICTS) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat()
    saved = 0
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            if (
                not isinstance(row, dict)
                or not row.get("id")
                or row.get("verdict") not in ("right", "wrong")
            ):
                continue
            record = {
                "id": str(row["id"])[:120],
                "verdict": row["verdict"],
                "note": str(row.get("note") or "")[:500],
                "utc": stamp,
            }
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            saved += 1
    return saved


PAGE = """<!doctype html><html lang="en"><meta charset="utf-8"><title>Trend review</title>
<style>
body{font:15px/1.4 system-ui,sans-serif;background:#05070e;color:#e8edf4;margin:0;padding:1rem}
a{color:#22d3ee}h1{margin:.2rem 0 .6rem}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(560px,1fr));gap:1rem}
.card{background:#0f182b;border:1px solid #1f2a40;border-radius:12px;padding:.8rem}
.card h2{margin:0 0 .4rem;font-size:1.05rem}.meta{color:#8b9bb4;font-size:.85rem;margin:.3rem 0}
canvas{width:100%;height:260px;display:block;background:#09111f;border-radius:8px}
.tag{display:inline-block;padding:.1rem .5rem;border-radius:999px;font-weight:600;font-size:.8rem;margin-right:.4rem}
.buy{background:rgba(74,222,128,.18);color:#4ade80}.sell{background:rgba(248,113,113,.18);color:#f87171}
.win{color:#4ade80}.loss{color:#f87171}.flat{color:#fbbf24}
.verdict{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;margin-top:.4rem}
.verdict label{color:#bdcddd}.verdict input[type=text]{flex:1;min-width:12rem;background:#182840;color:#edf4ff;border:1px solid #58708b;border-radius:6px;padding:.3rem}
.card.right{border-color:#4ade80}.card.wrong{border-color:#f87171}
.bar{position:sticky;top:0;background:#0f182b;border:1px solid #1f2a40;border-radius:12px;padding:.6rem .9rem;margin-bottom:1rem;display:flex;gap:1rem;align-items:center;flex-wrap:wrap;z-index:2}
button{background:#22d3ee;color:#020617;border:none;padding:.5rem 1.2rem;border-radius:999px;font-weight:600;cursor:pointer}
</style>
<h1>Trend review</h1>
<p class="meta"><a href="/">Back to the dashboard</a>. __COUNT__ most recent setups the detector would have traded (__RANGE__, times local UTC+11). Blue shading = the run it called the trend. Amber = the small pullback. Dashed lines: entry (white), stop (red), 2x target (green). Candles right of the white line came after the decision. Rules: a run of same-colour candles at least __MULT__ typical candles tall, 1 to __PB__ opposite candles giving back at most __RET__% of it, enter when the live price passes the last candle in the trend direction.</p>
<div class="bar"><strong id="score">0 graded</strong><button type="button" id="submit">Submit my grades</button><span id="status" class="meta"></span></div>
<div class="grid" id="grid"></div>
<script>
const setups = __DATA__;
const previous = __VERDICTS__;
const grid = document.getElementById("grid");
setups.forEach((s, n) => {
  const card = document.createElement("div"); card.className = "card"; card.dataset.id = s.id;
  const outcomeClass = s.outcome === "target" ? "win" : (s.outcome === "stop" ? "loss" : "flat");
  const old = previous[s.id] || {};
  card.innerHTML = `<h2>#${n + 1} <span class="tag ${s.side === "BUY" ? "buy" : "sell"}">${s.side}</span> ${s.day} ${s.entry_local}</h2>` +
    `<div class="meta">Run: ${s.trend_candles} ${s.side === "BUY" ? "green" : "red"} candles, ${s.trend_typical} typical candles tall. Pullback: ${s.pullback_candles} candle(s), gave back ${s.retrace}%. ` +
    `Entry ${s.entry} / stop ${s.sl} / target ${s.tp}. Result: <span class="${outcomeClass}">${s.outcome}${s.pnl != null ? ` (${s.r_multiple} R, A$${s.pnl})` : ""}</span></div>` +
    `<canvas id="c${n}"></canvas>` +
    `<div class="verdict"><label><input type="radio" name="v${n}" value="right" ${old.verdict === "right" ? "checked" : ""}> good trend read</label>` +
    `<label><input type="radio" name="v${n}" value="wrong" ${old.verdict === "wrong" ? "checked" : ""}> not a trend</label>` +
    `<input type="text" name="n${n}" placeholder="note (optional)" value="${(old.note || "").replace(/"/g, "&quot;")}"></div>`;
  grid.appendChild(card);
  draw(document.getElementById(`c${n}`), s);
});
function collect() {
  return setups.map((s, n) => {
    const picked = document.querySelector(`input[name=v${n}]:checked`);
    const card = grid.children[n];
    card.classList.toggle("right", picked?.value === "right");
    card.classList.toggle("wrong", picked?.value === "wrong");
    return picked ? {id: s.id, verdict: picked.value, note: document.querySelector(`input[name=n${n}]`).value} : null;
  }).filter(Boolean);
}
function refreshScore() {
  const rows = collect();
  document.getElementById("score").textContent = `${rows.length} of ${setups.length} graded, ${rows.filter(r => r.verdict === "right").length} right, ${rows.filter(r => r.verdict === "wrong").length} wrong`;
}
grid.addEventListener("change", refreshScore);
refreshScore();
document.getElementById("submit").addEventListener("click", async () => {
  const rows = collect();
  const status = document.getElementById("status");
  status.textContent = "Saving...";
  try {
    const response = await fetch("/api/review/verdicts", {method: "POST", headers: {"Content-Type": "application/json", "X-Dashboard-Action": "review"}, body: JSON.stringify({verdicts: rows})});
    const data = await response.json();
    if (!response.ok) throw Error(data.detail || "Save failed");
    status.textContent = `Saved ${data.saved} grades at ${new Date().toLocaleTimeString()}. Tell Claude to read them.`;
  } catch (error) { status.textContent = error.message; }
});
function draw(canvas, s) {
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  canvas.width = rect.width * dpr; canvas.height = rect.height * dpr;
  const ctx = canvas.getContext("2d"); ctx.scale(dpr, dpr);
  const W = rect.width, H = rect.height, pad = {l: 56, r: 10, t: 10, b: 20};
  const bars = s.bars;
  let min = Math.min(...bars.map(b => b.low), s.sl, s.tp), max = Math.max(...bars.map(b => b.high), s.sl, s.tp);
  const range = max - min || 1, pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
  const cw = pw / bars.length, y = v => pad.t + (max - v) / range * ph;
  bars.forEach((b, i) => {
    const x = pad.l + i * cw;
    if (s.trend_idx.includes(i)) { ctx.fillStyle = "rgba(34,211,238,.16)"; ctx.fillRect(x, pad.t, cw, ph); }
    if (s.pullback_idx.includes(i)) { ctx.fillStyle = "rgba(245,158,11,.2)"; ctx.fillRect(x, pad.t, cw, ph); }
  });
  bars.forEach((b, i) => {
    const x = pad.l + i * cw + cw * 0.15, bw = Math.max(1, cw * 0.7), up = b.close >= b.open;
    ctx.strokeStyle = ctx.fillStyle = up ? "#4ade80" : "#f87171";
    ctx.beginPath(); ctx.moveTo(x + bw / 2, y(b.high)); ctx.lineTo(x + bw / 2, y(b.low)); ctx.stroke();
    ctx.fillRect(x, Math.min(y(b.open), y(b.close)), bw, Math.max(1, Math.abs(y(b.close) - y(b.open))));
  });
  function level(v, color, label) {
    ctx.save(); ctx.setLineDash([5, 4]); ctx.strokeStyle = color; ctx.beginPath(); ctx.moveTo(pad.l, y(v)); ctx.lineTo(W - pad.r, y(v)); ctx.stroke(); ctx.restore();
    ctx.fillStyle = color; ctx.font = "11px system-ui"; ctx.fillText(`${label} ${v.toFixed(1)}`, pad.l + 4, y(v) - 3);
  }
  level(s.sl, "#f87171", "SL"); level(s.tp, "#4ade80", "TP"); level(s.entry, "#e8edf4", "IN");
  const dx = pad.l + (s.decision_idx + 1) * cw;
  ctx.strokeStyle = "rgba(255,255,255,.6)"; ctx.beginPath(); ctx.moveTo(dx, pad.t); ctx.lineTo(dx, H - pad.b); ctx.stroke();
  ctx.fillStyle = "#8b9bb4"; ctx.font = "11px system-ui";
  for (let k = 0; k < 4; k++) { const v = max - range * k / 3; ctx.fillText(v.toFixed(0), 4, y(v) + 4); }
  [0, Math.floor(bars.length / 2), bars.length - 1].forEach(i => ctx.fillText(bars[i].local, pad.l + i * cw, H - 6));
}
</script></html>
"""


def render_page(
    setups: list[dict[str, Any]], summary: dict[str, Any], params: dict[str, Any]
) -> str:
    verdicts = load_verdicts()
    light = []
    for s in setups:
        row = dict(s)
        row.pop("features", None)
        light.append(row)
    return (
        PAGE.replace("__DATA__", json.dumps(light))
        .replace(
            "__VERDICTS__",
            json.dumps(
                {k: v for k, v in verdicts.items() if k in {s["id"] for s in setups}}
            ),
        )
        .replace("__COUNT__", str(len(setups)))
        .replace("__RANGE__", str(summary.get("range", "")))
        .replace("__MULT__", str(params.get("trend_atr_multiple", 2.0)))
        .replace("__PB__", str(params.get("confirm_max_candles", 2)))
        .replace(
            "__RET__", str(round(float(params.get("confirm_max_retrace", 0.6)) * 100))
        )
    )
