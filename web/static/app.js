(function () {
    const engineStatus = document.getElementById("engine-status");
    const schedulerStatus = document.getElementById("scheduler-status");
    let nextWindowOpen = NaN;
    const bidEl = document.getElementById("tick-bid");
    const askEl = document.getElementById("tick-ask");
    const spreadEl = document.getElementById("tick-spread");
    const spreadIndexEl = document.getElementById("tick-spread-index");
    const emaEl = document.getElementById("ema-60");
    const ratesTimeframeEl = document.getElementById("rates-timeframe");
    const ratesLookbackEl = document.getElementById("rates-lookback");
    const ratesTrendWindowEl = document.getElementById("rates-trend-window");
    const ratesEmaSeriesEl = document.getElementById("rates-ema-series");
    const ratesTrendEl = document.getElementById("rates-trend");
    const ratesCountEl = document.getElementById("rates-count");
    const ratesLastTimeEl = document.getElementById("rates-last-time");
    const emaSeriesWarningEl = document.getElementById("ema-series-warning");
    const ratesChart = document.getElementById("rates-chart");
    const zoomInBtn = document.getElementById("chart-zoom-in");
    const zoomOutBtn = document.getElementById("chart-zoom-out");
    const fitBtn = document.getElementById("chart-fit");
    const condTrendLongEl = document.getElementById("cond-trend-long");
    const condTrendShortEl = document.getElementById("cond-trend-short");
    const condEma60LongEl = document.getElementById("cond-ema60-long");
    const condEma60ShortEl = document.getElementById("cond-ema60-short");
    const condAgreeEl = document.getElementById("cond-agree");
    const condSpreadOkEl = document.getElementById("cond-spread-ok");
    const maxSpreadEl = document.getElementById("max-spread");
    const planActionEl = document.getElementById("plan-action");
    const planEntryEl = document.getElementById("plan-entry");
    const planSlEl = document.getElementById("plan-sl");
    const planTpEl = document.getElementById("plan-tp");
    const planLotsEl = document.getElementById("plan-lots");
    const planReasonEl = document.getElementById("plan-reason");
    const planUpdatedEl = document.getElementById("plan-updated");
    const checklistEl = document.getElementById("dee-checklist");
    const maxSpreadLimit = Number(window.APP_STATE?.maxSpread ?? 0);
    const liveTable = document.getElementById("live-positions");
    const logsBox = document.getElementById("logs");
    const engineMessageEl = document.getElementById("engine-message");
    const lastHeartbeatEl = document.getElementById("last-heartbeat");
    const pnlHeaderEl = document.getElementById("pnl-header");
    let logLastId = 0;
    let accountCurrency = window.APP_STATE?.currency || "";
    const chartState = {
        zoom: 1,
        offset: 0,
        minBars: 12
    };
    let lastRates = [];
    let lastEmaSeries = [];
    let lastSmaSeries = [];
    let lastStrategyChecklist = null;

    function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
    }

    function getWindow(rates, state) {
        const total = rates.length;
        if (!total) {
            return { start: 0, end: 0, windowSize: 0, maxStart: 0 };
        }
        const windowSize = Math.max(state.minBars, Math.floor(total / state.zoom));
        const maxStart = Math.max(0, total - windowSize);
        const start = clamp(state.offset, 0, maxStart);
        return { start, end: start + windowSize, windowSize, maxStart };
    }

    function normalizeChartState(rates, state) {
        const total = rates.length;
        if (!total) return;
        if (state.zoom < 1) state.zoom = 1;
        const { start, maxStart } = getWindow(rates, state);
        state.offset = clamp(start, 0, maxStart);
    }

    function redrawChart() {
        drawCandles(ratesChart, lastRates, lastEmaSeries, lastSmaSeries, lastStrategyChecklist, chartState);
    }

    function toIndexSet(values) {
        const items = Array.isArray(values) ? values : [];
        return new Set(
            items
                .map((value) => Number(value))
                .filter((value) => Number.isInteger(value) && value >= 0)
        );
    }

    function getChartPatternMarkers(checklist) {
        const pattern = checklist?.pattern || {};
        if (checklist?.strategy === "gapchase") {
            const armed = pattern.phase === "armed";
            return {
                gap: toIndexSet(pattern.gap_indices),
                reference: toIndexSet(pattern.confirm_indices),
                levels: armed ? {
                    trigger: pattern.trigger_level,
                    stop: pattern.stop_level,
                    target: pattern.target_level,
                    invalidation: pattern.invalidation_level
                } : {},
                side: armed ? pattern.side : null
            };
        }
        const confirmation = pattern.confirmation_analysis || {};
        const gapProgress = pattern.gap_progress || {};
        const gapIndices = confirmation.gap_indices?.length ? confirmation.gap_indices : gapProgress.indices;
        const referenceIndices = confirmation.reference_indices?.length
            ? confirmation.reference_indices
            : gapProgress.reference_indices;
        return {
            gap: toIndexSet(gapIndices),
            reference: toIndexSet(referenceIndices),
            levels: {},
            side: null
        };
    }

    function applyZoom(factor, anchorRatio = 0.5) {
        if (!lastRates.length) return;
        const safeRatio = clamp(anchorRatio, 0, 1);
        const currentWindow = getWindow(lastRates, chartState);
        const anchorIndex = currentWindow.start + Math.floor(Math.max(0, currentWindow.windowSize - 1) * safeRatio);
        chartState.zoom = clamp(chartState.zoom * factor, 1, 40);
        const nextWindow = getWindow(lastRates, chartState);
        const targetStart = anchorIndex - Math.floor(Math.max(0, nextWindow.windowSize - 1) * safeRatio);
        chartState.offset = clamp(targetStart, 0, nextWindow.maxStart);
        redrawChart();
    }

    function updateWindowCountdown() {
        if (!Number.isFinite(nextWindowOpen)) return;

        const seconds = Math.max(0, Math.ceil((nextWindowOpen - Date.now()) / 1000));
        const days = Math.floor(seconds / 86400);
        const hours = Math.floor(seconds / 3600) % 24;
        const minutes = Math.floor(seconds / 60) % 60;
        schedulerStatus.textContent = seconds
            ? `Broker reopening estimate in ${days ? `${days}d ` : ""}${hours}h ${minutes}m ${seconds % 60}s`
            : "Waiting for broker quotes";
        schedulerStatus.title = new Date(nextWindowOpen).toLocaleString();
    }

    function renderSchedule(status) {
        nextWindowOpen = Date.parse(status.estimated_broker_open_utc);
        schedulerStatus.textContent = !status.scheduler_allowed ? "Paused before financing"
            : status.market_open ? "Watching for a setup" : "Waiting for broker quotes";
        schedulerStatus.title = "";
        const exit = document.getElementById("financing-exit");
        if (status.financing_exit_utc) {
            exit.dateTime = status.financing_exit_utc;
            exit.textContent = new Date(exit.dateTime).toLocaleString();
            exit.title = "Your local time. Applies to a strategy position still open before financing.";
        }
        updateWindowCountdown();
    }

    async function refreshStatus() {
        const response = await dashboardFetch("/api/status");
        if (!response.ok) return;
        const data = await response.json();
        const running = data.status.running;
        engineStatus.textContent = running ? "running" : "stopped";
        renderSchedule(data.status);
        const marketEl = document.getElementById("market-status");
        if (marketEl) {
            marketEl.textContent = data.status.market_status || "Checking quotes";
            marketEl.classList.toggle("success", data.status.market_status === "Open");
        }
        const acc = data.account || {};
        if (acc.currency) {
            accountCurrency = acc.currency;
        }
        document.getElementById("account-balance").textContent = acc.balance ?? "N/A";
        document.getElementById("account-equity").textContent = acc.equity ?? "N/A";
        if (pnlHeaderEl) {
            pnlHeaderEl.textContent = accountCurrency ? `PnL (${accountCurrency})` : "PnL";
        }
        if (engineMessageEl) {
            engineMessageEl.textContent = data.status.message || "Idle";
        }
        if (lastHeartbeatEl) {
            lastHeartbeatEl.textContent = data.status.last_heartbeat
                ? new Date(data.status.last_heartbeat).toLocaleTimeString()
                : "--";
        }
    }

    function dashboardFetch(url) {
        return fetch(url, {cache: "no-store", signal: AbortSignal.timeout(4000)});
    }

    function poll(update, delay, onError) {
        async function refresh() {
            try {
                await update();
            } catch {
                onError?.();
            } finally {
                setTimeout(refresh, delay);
            }
        }
        refresh();
    }

    const quoteTime = document.getElementById("tick-time");
    let tickSize;
    let brokerPoint;

    function renderTick(tick) {
        const valid = tick && tick.bid > 0 && tick.ask >= tick.bid;
        const age = valid ? Date.now() - Date.parse(tick.timestamp) : Infinity;
        bidEl.textContent = valid ? Number(tick.bid).toFixed(2) : "--";
        askEl.textContent = valid ? Number(tick.ask).toFixed(2) : "--";
        spreadEl.textContent = valid && brokerPoint > 0 ? (tick.spread / brokerPoint).toFixed(2) : "--";
        spreadIndexEl.textContent = valid ? Number(tick.spread).toFixed(2) : "--";
        const limit = maxSpreadLimit * tickSize;
        maxSpreadEl.textContent = limit > 0 ? limit.toFixed(2) : "--";
        condSpreadOkEl.checked = Boolean(valid && age <= 5000 && limit > 0 && tick.spread <= limit + 1e-9);
        if (emaEl) emaEl.textContent = tick?.ema_60d != null ? Number(tick.ema_60d).toFixed(5) : "--";
        quoteTime.textContent = valid ? new Date(tick.timestamp).toLocaleTimeString() : "Waiting for a quote";
        if (valid && age > 5000) quoteTime.textContent += " (stale)";
    }

    async function pollTickOnce() {
        const hasUnits = tickSize > 0 && brokerPoint > 0;
        const response = await dashboardFetch(hasUnits ? "/api/tick?quote_only=true" : "/api/tick");
        if (!response.ok) throw new Error("Quote unavailable");
        const {tick} = await response.json();
        tickSize = tick?.index_point_size ?? tickSize;
        brokerPoint = tick?.point_size ?? brokerPoint;
        renderTick(tick);
    }

    function renderPositions(container, rows) {
        if (!container) return;
        container.innerHTML = rows
            .map((row) => {
                const opened = row.open_time ? new Date(row.open_time).toLocaleString() : "--";
                const volume = Number(row.volume).toFixed(2);
                const entry = Number(row.open_price).toFixed(5);
                const sl = row.stop_loss != null ? Number(row.stop_loss).toFixed(5) : "--";
                const tp = row.take_profit != null ? Number(row.take_profit).toFixed(5) : "--";
                const pnlValue = Number(row.pnl);
                const pnl = Number.isFinite(pnlValue) ? pnlValue.toFixed(2) : "--";
                const currencyLabel = accountCurrency ? ` ${accountCurrency}` : "";
                const pnlLabel = pnl === "--" ? pnl : `${pnl}${currencyLabel}`;
                const ticket = Number(row.id);
                const direction = row.direction || "";
                return `<tr>` +
                    `<td>${row.id}</td>` +
                    `<td>${row.symbol}</td>` +
                    `<td>${opened}</td>` +
                    `<td>${row.direction}</td>` +
                    `<td>${volume}</td>` +
                    `<td>${entry}</td>` +
                    `<td>${sl}</td>` +
                    `<td>${tp}</td>` +
                    `<td>${pnlLabel}</td>` +
                    `</tr>`;
            })
            .join("");
    }

    async function pollPositionsOnce() {
        const response = await dashboardFetch("/api/positions");
        if (!response.ok) return;
        const payload = await response.json();
        renderPositions(liveTable, payload.live || []);
    }

    async function pollLogsOnce() {
        const response = await dashboardFetch(`/api/logs?since=${logLastId}`);
        if (!response.ok) return;
        const data = await response.json();
        if (data.last_id < logLastId || data.reset) logsBox.replaceChildren();
        const entries = data.entries || [];
        logLastId = data.last_id ?? logLastId;
        if (!entries.length) return;
        renderLogs(entries);
    }

    function renderLogs(entries) {
        if (!logsBox) return;
        entries.forEach((entry) => {
            const line = document.createElement("div");
            line.textContent = `[${entry.timestamp}] ${entry.level} - ${entry.message}`;
            logsBox.appendChild(line);
        });
        while (logsBox.childElementCount > 500) logsBox.firstElementChild.remove();
        logsBox.scrollTop = logsBox.scrollHeight;
    }

    function resizeCanvas(canvas) {
        if (!canvas) return;
        const dpr = window.devicePixelRatio || 1;
        const rect = canvas.getBoundingClientRect();
        canvas.width = Math.max(1, Math.floor(rect.width * dpr));
        canvas.height = Math.max(1, Math.floor(rect.height * dpr));
        const ctx = canvas.getContext("2d");
        if (ctx) {
            ctx.scale(dpr, dpr);
        }
    }

    function drawCandles(canvas, rates, emaSeries, smaSeries, checklist, state) {
        if (!canvas) return;
        resizeCanvas(canvas);
        const ctx = canvas.getContext("2d");
        if (!ctx) return;
        const width = canvas.getBoundingClientRect().width;
        const height = canvas.getBoundingClientRect().height;
        ctx.clearRect(0, 0, width, height);

        if (!rates || !rates.length) {
            ctx.fillStyle = "#94a3b8";
            ctx.font = "12px Segoe UI, system-ui, sans-serif";
            ctx.fillText("No candle data yet", 8, 18);
            return;
        }

        normalizeChartState(rates, state);
        const windowInfo = getWindow(rates, state);
        const visibleRates = rates.slice(windowInfo.start, windowInfo.end);
        const visibleEma = (emaSeries || []).slice(windowInfo.start, windowInfo.end);
        const visibleSma = (smaSeries || []).slice(windowInfo.start, windowInfo.end);

        let min = Number.POSITIVE_INFINITY;
        let max = Number.NEGATIVE_INFINITY;
        visibleRates.forEach((bar) => {
            if (bar.low < min) min = bar.low;
            if (bar.high > max) max = bar.high;
        });
        [visibleEma, visibleSma].forEach((series) => {
            if (!series || !series.length) return;
            series.forEach((value) => {
                if (value == null) return;
                if (value < min) min = value;
                if (value > max) max = value;
            });
        });
        const levelSet = getChartPatternMarkers(checklist).levels || {};
        Object.values(levelSet).forEach((value) => {
            const num = Number(value);
            if (!Number.isFinite(num)) return;
            if (num < min) min = num;
            if (num > max) max = num;
        });
        const range = max - min || 1;
        const padding = { top: 8, right: 10, bottom: 22, left: 52 };
        const plotHeight = height - padding.top - padding.bottom;
        const plotWidth = width - padding.left - padding.right;
        const candleWidth = plotWidth / Math.max(1, visibleRates.length);
        const gap = Math.max(1, candleWidth * 0.2);
        const markerSets = getChartPatternMarkers(checklist);

        visibleRates.forEach((bar, idx) => {
            const sourceIdx = windowInfo.start + idx;
            const hasGapMarker = markerSets.gap.has(sourceIdx);
            const hasReferenceMarker = markerSets.reference.has(sourceIdx);
            if (!hasGapMarker && !hasReferenceMarker) return;
            const slotX = padding.left + idx * candleWidth;
            const slotWidth = Math.max(2, candleWidth);
            if (hasReferenceMarker) {
                ctx.fillStyle = "rgba(245, 158, 11, 0.12)";
                ctx.fillRect(slotX, padding.top, slotWidth, plotHeight);
            }
            if (hasGapMarker) {
                ctx.fillStyle = "rgba(34, 211, 238, 0.14)";
                ctx.fillRect(slotX, padding.top, slotWidth, plotHeight);
            }
        });

        visibleRates.forEach((bar, idx) => {
            const x = padding.left + idx * candleWidth + gap / 2;
            const open = bar.open ?? 0;
            const close = bar.close ?? 0;
            const high = bar.high ?? 0;
            const low = bar.low ?? 0;
            const up = close >= open;
            const color = up ? "#4ade80" : "#f87171";

            const yHigh = padding.top + ((max - high) / range) * plotHeight;
            const yLow = padding.top + ((max - low) / range) * plotHeight;
            const yOpen = padding.top + ((max - open) / range) * plotHeight;
            const yClose = padding.top + ((max - close) / range) * plotHeight;

            ctx.strokeStyle = color;
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(x + candleWidth / 2 - gap / 2, yHigh);
            ctx.lineTo(x + candleWidth / 2 - gap / 2, yLow);
            ctx.stroke();

            const bodyTop = Math.min(yOpen, yClose);
            const bodyHeight = Math.max(1, Math.abs(yClose - yOpen));
            ctx.fillStyle = color;
            ctx.fillRect(x, bodyTop, Math.max(1, candleWidth - gap), bodyHeight);
        });

        function drawMarkerTag(label, xCenter, yTop, fillStyle) {
            ctx.font = "10px Space Grotesk, Segoe UI, system-ui, sans-serif";
            const textWidth = ctx.measureText(label).width;
            const padX = 4;
            const tagWidth = textWidth + padX * 2;
            const tagHeight = 14;
            const tagX = clamp(xCenter - tagWidth / 2, padding.left, width - padding.right - tagWidth);
            const tagY = clamp(yTop, padding.top, height - padding.bottom - tagHeight);
            ctx.fillStyle = fillStyle;
            ctx.fillRect(tagX, tagY, tagWidth, tagHeight);
            ctx.fillStyle = "#0f172a";
            ctx.fillText(label, tagX + padX, tagY + 10);
        }

        visibleRates.forEach((bar, idx) => {
            const sourceIdx = windowInfo.start + idx;
            const hasGapMarker = markerSets.gap.has(sourceIdx);
            const hasReferenceMarker = markerSets.reference.has(sourceIdx);
            if (!hasGapMarker && !hasReferenceMarker) return;

            const xCenter = padding.left + idx * candleWidth + (candleWidth - gap) / 2;
            const high = bar.high ?? 0;
            const low = bar.low ?? 0;
            const yHigh = padding.top + ((max - high) / range) * plotHeight;
            const yLow = padding.top + ((max - low) / range) * plotHeight;

            if (hasGapMarker) {
                drawMarkerTag("G", xCenter, yHigh - 18, "#22d3ee");
            }
            if (hasReferenceMarker) {
                drawMarkerTag(checklist?.strategy === "gapchase" ? "C" : "R", xCenter, yLow + 4, "#f59e0b");
            }
        });

        function drawLine(series, color) {
            if (!series || !series.length) return;
            ctx.strokeStyle = color;
            ctx.lineWidth = 2;
            ctx.beginPath();
            let started = false;
            series.forEach((value, idx) => {
                if (value == null) return;
                const x = padding.left + idx * candleWidth + (candleWidth - gap) / 2;
                const y = padding.top + ((max - value) / range) * plotHeight;
                if (!started) {
                    ctx.moveTo(x, y);
                    started = true;
                } else {
                    ctx.lineTo(x, y);
                }
            });
            ctx.stroke();
        }

        drawLine(visibleSma, "#fbbf24");
        drawLine(visibleEma, "#38bdf8");

        function drawLevel(value, color, label) {
            const num = Number(value);
            if (!Number.isFinite(num)) return;
            const y = padding.top + ((max - num) / range) * plotHeight;
            ctx.save();
            ctx.strokeStyle = color;
            ctx.lineWidth = 1;
            ctx.setLineDash([5, 4]);
            ctx.beginPath();
            ctx.moveTo(padding.left, y);
            ctx.lineTo(width - padding.right, y);
            ctx.stroke();
            ctx.restore();
            ctx.fillStyle = color;
            ctx.font = "10px Space Grotesk, Segoe UI, system-ui, sans-serif";
            ctx.fillText(`${label} ${num.toFixed(1)}`, width - padding.right - 90, y - 3);
        }
        const levels = markerSets.levels || {};
        drawLevel(levels.stop, "#f87171", "SL");
        drawLevel(levels.target, "#4ade80", "TP");
        drawLevel(levels.trigger, "#22d3ee", "TRIG");

        ctx.strokeStyle = "rgba(148, 163, 184, 0.35)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padding.left, padding.top);
        ctx.lineTo(padding.left, height - padding.bottom);
        ctx.lineTo(width - padding.right, height - padding.bottom);
        ctx.stroke();

        ctx.fillStyle = "#94a3b8";
        ctx.font = "11px Space Grotesk, Segoe UI, system-ui, sans-serif";
        const yTicks = 5;
        for (let i = 0; i < yTicks; i += 1) {
            const value = max - (range * i) / (yTicks - 1);
            const y = padding.top + ((max - value) / range) * plotHeight;
            ctx.strokeStyle = "rgba(148, 163, 184, 0.2)";
            ctx.beginPath();
            ctx.moveTo(padding.left - 4, y);
            ctx.lineTo(padding.left, y);
            ctx.stroke();
            ctx.fillText(value.toFixed(2), 6, y + 3);
        }

        const xTicks = Math.min(5, visibleRates.length);
        if (xTicks > 0) {
            for (let i = 0; i < xTicks; i += 1) {
                const idx = xTicks === 1 ? 0 : Math.floor((i * (visibleRates.length - 1)) / (xTicks - 1));
                const bar = visibleRates[idx];
                const ts = bar?.time;
                let label = "--";
                if (Number.isFinite(ts)) {
                    label = new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
                }
                const x = padding.left + idx * candleWidth + (candleWidth - gap) / 2;
                ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
                ctx.beginPath();
                ctx.moveTo(x, height - padding.bottom);
                ctx.lineTo(x, height - padding.bottom + 4);
                ctx.stroke();
                const textWidth = ctx.measureText(label).width;
                ctx.fillText(label, x - textWidth / 2, height - 6);
            }
        }
    }

    function formatPrice(value) {
        if (value == null) return "--";
        const num = Number(value);
        return Number.isFinite(num) ? num.toFixed(5) : "--";
    }

    function formatNumber(value, digits = 2) {
        if (value == null) return "--";
        const num = Number(value);
        return Number.isFinite(num) ? num.toFixed(digits) : "--";
    }

    function formatTime(value) {
        if (!value) return "--";
        const ts = Number(value);
        if (!Number.isFinite(ts)) return "--";
        return new Date(ts * 1000).toLocaleString();
    }

    function formatLots(value) {
        if (value == null) return "--";
        const num = Number(value);
        return Number.isFinite(num) ? num.toFixed(2) : "--";
    }

    function emaMessage(message) {
        return String(message || "").replace(/\bEMA60\b/g, "EMA");
    }

    function renderLegacyChecklist(checklist) {
            if (!checklistEl) return;
            function renderStepTrackerOnly(note) {
                checklistEl.innerHTML =
                    `<div class="checklist-section">` +
                    `<h5>STEP TRACKER</h5>` +
                    `<div class="step-summary-grid">` +
                    `<div class="step-chip wait"><div class="step-chip-title">STEP 1</div><div class="step-chip-label">GAP BUILD</div><div class="step-chip-state">WAIT</div></div>` +
                    `<div class="step-chip wait"><div class="step-chip-title">STEP 2</div><div class="step-chip-label">CONFIRM + EMA</div><div class="step-chip-state">WAIT</div></div>` +
                    `<div class="step-chip wait"><div class="step-chip-title">STEP 3</div><div class="step-chip-label">BODY HOLD</div><div class="step-chip-state">WAIT</div></div>` +
                    `</div>` +
                    `</div>` +
                    `<div class="checklist-row"><span class="checklist-note">${note}</span></div>`;
            }
        if (!checklist) {
            renderStepTrackerOnly("No checklist data yet. Waiting for /api/rates...");
            return;
        }

        function row(label, value, pass) {
            const status = pass == null ? "" : (pass ? "PASS" : "FAIL");
            const statusClass = pass == null ? "" : (pass ? "checklist-pass" : "checklist-fail");
            return `<div class="checklist-row">` +
                `<span>${label}</span>` +
                `<span class="value ${statusClass}">${value}${status ? ` (${status})` : ""}</span>` +
                `</div>`;
        }

        function section(title, rows) {
            return `<div class="checklist-section">` +
                `<h5>${title}</h5>` +
                rows.join("") +
                `</div>`;
        }

        function stepChip(step, label, state) {
            const normalized = (state || "WAIT").toUpperCase();
            const cls = normalized === "PASS" ? "pass" : (normalized === "FAIL" ? "fail" : "wait");
            return `<div class="step-chip ${cls}">` +
                `<div class="step-chip-title">${step}</div>` +
                `<div class="step-chip-label">${label}</div>` +
                `<div class="step-chip-state">${normalized}</div>` +
                `</div>`;
        }

        function formatRangeList(ranges) {
            if (!Array.isArray(ranges) || !ranges.length) return "--";
            return ranges
                .map((entry) => {
                    if (!Array.isArray(entry) || entry.length < 2) return "--";
                    return `[${formatNumber(entry[0])} -> ${formatNumber(entry[1])}]`;
                })
                .join(" ");
        }

        function gapOverlapModeLabel(mode) {
            if (mode === "body_plus_directional_shadow") return "Body + directional shadow";
            if (mode === "body_only") return "Body only";
            return mode || "--";
        }

        function gapThresholdModeLabel(mode) {
            if (mode === "relative") return "Relative";
            if (mode === "absolute") return "Absolute";
            return mode || "--";
        }

        function referenceReasonLabel(reason) {
            const labels = {
                "": "--",
                reference_ready: "Reference gap ready",
                reference_not_enough_candles: "Not enough candles before gap window",
                reference_not_enough_composition_candles: "Reference needs more gap candles",
                reference_gap_not_ready: "Reference gap not ready",
                ema_missing_reference: "EMA missing for reference candle(s)",
            };
            return labels[reason] || reason || "--";
        }

        function confirmationReasonLabel(reason) {
            const labels = {
                init: "Waiting for confirmation analysis",
                not_enough_candles: "Need at least 2 closed candles",
                confirmation_flat: "Latest closed candle is flat",
                ema_missing_confirmation: "EMA missing for confirmation candle",
                ema_missing_gap: "EMA missing for gap candle(s)",
                ema_missing_reference: "EMA missing for reference candle(s)",
                confirmation_not_above_ema: "Down confirmation closed below EMA",
                confirmation_not_below_ema: "Up confirmation closed above EMA",
                gap_not_ready: "Waiting for a valid pre-confirmation gap",
                gap_not_enough_composition_candles: "Need more candles in the gap composition",
                gap_below_threshold: "Absolute gap is below threshold",
                reference_not_enough_candles: "Need more candles before the gap window",
                reference_not_enough_composition_candles: "Need more candles in the reference gap composition",
                reference_gap_not_ready: "Reference gap before gap window is not ready",
                gap_below_relative_threshold: "Gap is below dynamic relative threshold",
                retention_below_min: "Confirmation body+spike removed too much gap",
                candidate_ready: "Confirmation passed",
            };
            return labels[reason] || reason || "--";
        }

        const sections = [];
        const trend = checklist.trend || {};
        const pattern = checklist.pattern || {};
        const gapProgress = pattern.gap_progress || {};
        const confirmation = pattern.confirmation_analysis || {};
        const step1Pass = gapProgress.threshold_pass === true;
        const step2Pass = pattern.candidate_found === true || confirmation.reason === "candidate_ready";
        const step2Fail = confirmation.reason === "retention_below_min"
            || confirmation.reason === "confirmation_not_above_ema"
            || confirmation.reason === "confirmation_not_below_ema"
            || confirmation.reason === "ema_missing_confirmation"
            || confirmation.reason === "ema_missing_gap";
        const step2State = step2Pass ? "PASS" : (step2Fail ? "FAIL" : "WAIT");
        const holdTarget = Number(pattern.post_confirmation_hold_seconds);
        const holdElapsed = Number(pattern.hold_elapsed_seconds);
        const holdReady = Number.isFinite(holdTarget) && Number.isFinite(holdElapsed)
            ? holdElapsed >= holdTarget
            : null;
        const step3State = holdReady == null ? "WAIT" : (holdReady ? "PASS" : "WAIT");
        const stepSummary = `<div class="checklist-section">` +
            `<h5>STEP TRACKER</h5>` +
            `<div class="step-summary-grid">` +
            stepChip("STEP 1", "GAP BUILD", step1Pass ? "PASS" : "WAIT") +
            stepChip("STEP 2", "CONFIRM + EMA", step2State) +
            stepChip("STEP 3", "BODY HOLD", step3State) +
            `</div>` +
            `</div>`;
        sections.push(stepSummary);
        sections.push(section("Overview", [
            row("Engine state", checklist.state || "--"),
            row("Direction lock", checklist.locked_direction || "NONE"),
            row("Entry checks enabled", checklist.scheduler_open ? "Yes" : "No", checklist.scheduler_open === true)
        ]));

        if (Object.keys(pattern).length) {
            sections.push(section("STEP 1: GAP BUILD", [
                row("N limit", pattern.n ?? "--"),
                row("Direction tracked", gapProgress.direction || "--"),
                row("Side tracked", gapProgress.side || "--"),
                row("Gap candles", `${gapProgress.candle_count ?? 0} / ${pattern.n ?? "--"}`),
                row("Minimum gap candles", gapProgress.minimum_gap_candles ?? pattern.minimum_gap_candles ?? "--"),
                row("Gap indices", (gapProgress.indices || []).join(", ") || "--"),
                row("Body sizes", (gapProgress.body_sizes || []).map((value) => formatNumber(value)).join(" + ") || "--"),
                row("Current gap (raw)", formatNumber(gapProgress.raw_gap)),
                row("Current gap (absolute)", formatNumber(gapProgress.absolute_gap)),
                row("Gap anchor index", gapProgress.gap_anchor_index ?? "--"),
                row("Gap anchor price", formatPrice(gapProgress.gap_anchor_price)),
                row("Threshold mode", gapThresholdModeLabel(gapProgress.gap_threshold_mode || pattern.gap_threshold_mode)),
                row("Required gap", formatNumber(gapProgress.required_gap_threshold ?? pattern.required_gap_threshold)),
                row("Gap overlap mode", gapOverlapModeLabel(gapProgress.gap_overlap_mode || pattern.gap_overlap_mode)),
                row("Overlap removed", formatNumber(gapProgress.overlap_removed)),
                row("Shadow overlap removed", formatNumber(gapProgress.shadow_overlap_removed)),
                row("Absolute threshold", formatNumber(gapProgress.gap_threshold ?? pattern.gap_threshold)),
                row("Relative multiplier X", formatNumber(gapProgress.gap_relative_multiplier ?? pattern.gap_relative_multiplier)),
                row("Reference candles Y", gapProgress.gap_relative_reference_candles ?? pattern.gap_relative_reference_candles ?? "--"),
                row("Minimum reference candles", gapProgress.minimum_reference_gap_candles ?? pattern.minimum_reference_gap_candles ?? "--"),
                row("Reference status", referenceReasonLabel(gapProgress.reference_reason)),
                row("Reference gap", formatNumber(gapProgress.reference_absolute_gap)),
                row("Threshold pass", gapProgress.threshold_pass ? "Yes" : "No", gapProgress.threshold_pass === true),
                row("Merged ranges", formatRangeList(gapProgress.merged_ranges)),
                row("Reference merged ranges", formatRangeList(gapProgress.reference_merged_ranges)),
                row("Gap note", emaMessage(gapProgress.note) || "--")
            ]));
        }

        if (Object.keys(confirmation).length) {
            const emaQualityPass = confirmation.reason === "confirmation_not_above_ema" || confirmation.reason === "confirmation_not_below_ema"
                ? false
                : (confirmation.reason ? true : null);
            sections.push(section("STEP 2: CONFIRMATION + EMA QUALITY", [
                row("Status", confirmationReasonLabel(confirmation.reason)),
                row("EMA quality pass", emaQualityPass == null ? "--" : (emaQualityPass ? "Yes" : "No"), emaQualityPass),
                row("Confirmation time", formatTime(confirmation.confirmation_time)),
                row("Confirmation direction", confirmation.confirmation_direction || "--"),
                row("Confirmation body", formatNumber(confirmation.confirmation_body_size)),
                row("Expected gap direction", confirmation.expected_gap_direction || "--"),
                row("Candidate side", confirmation.side || "--"),
                row("Gap candles used", `${confirmation.gap_count ?? 0} / ${confirmation.n_limit ?? pattern.n ?? "--"}`),
                row("Minimum gap candles", confirmation.minimum_gap_candles ?? pattern.minimum_gap_candles ?? "--"),
                row("Gap indices", (confirmation.gap_indices || []).join(", ") || "--"),
                row("Gap bodies", (confirmation.gap_body_sizes || []).map((value) => formatNumber(value)).join(" + ") || "--"),
                row("Gap raw sum", formatNumber(confirmation.raw_gap)),
                row("Gap absolute", formatNumber(confirmation.absolute_gap)),
                row("Gap anchor index", confirmation.gap_anchor_index ?? pattern.gap_anchor_index ?? "--"),
                row("Gap anchor price", formatPrice(confirmation.gap_anchor_price ?? pattern.gap_anchor_price)),
                row("Threshold mode", gapThresholdModeLabel(confirmation.gap_threshold_mode || pattern.gap_threshold_mode)),
                row("Required gap", formatNumber(confirmation.required_gap_threshold ?? pattern.required_gap_threshold)),
                row("Gap overlap mode", gapOverlapModeLabel(confirmation.gap_overlap_mode || pattern.gap_overlap_mode)),
                row("Overlap removed", formatNumber(confirmation.overlap_removed)),
                row("Shadow overlap removed", formatNumber(confirmation.shadow_overlap_removed)),
                row("Reference status", referenceReasonLabel(confirmation.reference_reason)),
                row("Minimum reference candles", confirmation.minimum_reference_gap_candles ?? pattern.minimum_reference_gap_candles ?? "--"),
                row("Reference indices", (confirmation.reference_indices || []).join(", ") || "--"),
                row("Reference bodies", (confirmation.reference_gap_body_sizes || []).map((value) => formatNumber(value)).join(" + ") || "--"),
                row("Reference gap", formatNumber(confirmation.reference_absolute_gap)),
                row("Reference overlap removed", formatNumber(confirmation.reference_overlap_removed)),
                row("Reference shadow overlap", formatNumber(confirmation.reference_shadow_overlap_removed)),
                row("Reference merged ranges", formatRangeList(confirmation.reference_gap_merged_ranges)),
                row("Threshold pass", confirmation.threshold_pass ? "Yes" : "No", confirmation.threshold_pass === true),
                row("Opposite spike used", formatNumber(confirmation.opposite_spike)),
                row("Retained gap", formatNumber(confirmation.retained_gap)),
                row("Required retained", formatNumber(confirmation.retained_min_required)),
                row("Retention pass", confirmation.retention_pass ? "Yes" : "No", confirmation.retention_pass === true),
                row("Merged ranges", formatRangeList(confirmation.gap_merged_ranges))
            ]));
        }

        const holdStarted = pattern.hold_started_at_utc
            ? new Date(pattern.hold_started_at_utc).toLocaleString()
            : "--";
        sections.push(section("STEP 3: CONFIRMATION BODY HOLD", [
            row("Hold rule", pattern.hold_rule || "--"),
            row("Live price", formatPrice(pattern.hold_live_price)),
            row(
                "Condition met",
                pattern.hold_condition_met === true ? "Yes" : (pattern.hold_condition_met === false ? "No" : "--"),
                pattern.hold_condition_met === true ? true : (pattern.hold_condition_met === false ? false : null)
            ),
            row("Hold candle", formatTime(pattern.hold_candle_time)),
            row("Hold start", holdStarted),
            row("Hold elapsed", Number.isFinite(holdElapsed) ? `${formatNumber(holdElapsed, 3)}s` : "--"),
            row("Hold target", Number.isFinite(holdTarget) ? `${holdTarget.toFixed(0)}s` : "--"),
            row("Hold complete", holdReady == null ? "--" : (holdReady ? "Yes" : "No"), holdReady)
        ]));

        const trade = checklist.trade || {};
        sections.push(section("TRADE PREP", [
            row("Entry", formatPrice(trade.entry)),
            row("SL", formatPrice(trade.sl)),
            row("TP", formatPrice(trade.tp)),
            row("SL points", formatNumber(trade.sl_points)),
            row("TP points", formatNumber(trade.tp_points)),
            row("SL adjusted", trade.sl_adjusted ? "Yes" : "No", trade.sl_adjusted),
            row("SL original", trade.sl_original != null ? formatPrice(trade.sl_original) : "--"),
            row("SL adjusted to", trade.sl_adjusted_to != null ? formatPrice(trade.sl_adjusted_to) : "--"),
            trade.reason ? row("Trade note", trade.reason) : ""
        ].filter(Boolean)));

        const logs = checklist.log || [];
        if (logs.length) {
            const logLines = logs.map((line) => `<div class="checklist-row"><span class="checklist-note">${emaMessage(line)}</span></div>`);
            sections.push(section("Checklist Log", logLines));
        }

        checklistEl.innerHTML = sections.join("");
    }

    function renderChecklist(checklist) {
        if (!checklistEl) return;
        if (!checklist || checklist.strategy !== "gapchase") {
            renderLegacyChecklist(checklist);
            return;
        }
        const pattern = checklist.pattern || {};
        const trade = checklist.trade || {};
        const risk = checklist.risk || {};
        const phase = pattern.phase || "none";
        const reason = pattern.reason || "";

        function row(label, value, pass) {
            const status = pass == null ? "" : (pass ? "PASS" : "FAIL");
            const statusClass = pass == null ? "" : (pass ? "checklist-pass" : "checklist-fail");
            return `<div class="checklist-row"><span>${label}</span>` +
                `<span class="value ${statusClass}">${value}${status ? ` (${status})` : ""}</span></div>`;
        }
        function section(title, rows) {
            return `<div class="checklist-section"><h5>${title}</h5>${rows.filter(Boolean).join("")}</div>`;
        }
        function chip(step, label, state) {
            const normalized = (state || "WAIT").toUpperCase();
            const cls = normalized === "PASS" ? "pass" : (normalized === "FAIL" ? "fail" : "wait");
            return `<div class="step-chip ${cls}"><div class="step-chip-title">${step}</div>` +
                `<div class="step-chip-label">${label}</div><div class="step-chip-state">${normalized}</div></div>`;
        }
        const gapFail = reason === "gap_too_small" || reason === "gap_too_few";
        const gapState = pattern.gap_pass ? "PASS" : (gapFail && (pattern.gap_indices || []).length ? "FAIL" : "WAIT");
        const confirmFail = reason === "confirm_crossed_ema" || reason === "confirm_too_deep" || reason === "confirm_too_shallow";
        const confirmState = pattern.confirm_pass ? "PASS" : (confirmFail ? "FAIL" : "WAIT");
        const holdTarget = Number(pattern.post_confirmation_hold_seconds);
        const holdElapsed = Number(pattern.hold_elapsed_seconds);
        const triggerState = phase !== "armed" ? "WAIT"
            : (pattern.trigger_hit && Number.isFinite(holdElapsed) && holdElapsed >= holdTarget ? "PASS" : "WAIT");
        const planState = trade.entry != null ? "PASS" : "WAIT";
        const sideLabel = pattern.side === "BUY" ? "Long (buy)" : (pattern.side === "SELL" ? "Short (sell)" : "--");
        const direction = pattern.gap_dir > 0 ? "UP" : (pattern.gap_dir < 0 ? "DOWN" : "--");
        const sections = [];
        sections.push(`<div class="checklist-section"><h5>STEP TRACKER</h5><div class="step-summary-grid step-summary-grid--four">` +
            chip("1", "GAP", gapState) + chip("2", "CONFIRM", confirmState) +
            chip("3", "TRIGGER", triggerState) + chip("4", "PLAN", planState) + `</div></div>`);
        sections.push(section("Overview", [
            row("Engine state", checklist.state || "--"),
            row("Entry mode", checklist.entry_mode === "continuation" ? "Continuation (follow the gap)" : "Reversal (back toward the gap)"),
            row("Pattern phase", phase.toUpperCase()),
            row("Status", pattern.reason_label || reason || "--"),
            row("Entry checks enabled", checklist.scheduler_open ? "Yes" : "No", checklist.scheduler_open === true),
            row("M1 ATR", formatNumber(pattern.atr))
        ]));
        sections.push(section("1: GAP AWAY FROM THE EMA", [
            row("Direction", direction),
            row("Gap candles", `${(pattern.gap_indices || []).length} (min ${pattern.gap_min_candles ?? "--"}, max ${pattern.gap_max_candles ?? "--"})`, pattern.gap_candles_pass === true ? true : ((pattern.gap_indices || []).length ? false : null)),
            row("Gap span", formatNumber(pattern.gap_span)),
            row("Required span", `${formatNumber(pattern.gap_required)} (max of ${formatNumber(pattern.gap_min_points)} pts, ${formatNumber(pattern.gap_atr_multiple, 1)} x ATR)`),
            row("Span pass", pattern.gap_pass ? "Yes" : "No", pattern.gap_pass === true ? true : ((pattern.gap_indices || []).length ? false : null)),
            row("Gap origin / end", `${formatNumber(pattern.gap_origin)} -> ${formatNumber(pattern.gap_end)}`),
            row("Distance from EMA", `${formatNumber(pattern.ema_distance)} (${formatNumber(pattern.atr > 0 ? pattern.ema_distance / pattern.atr : null, 1)} ATR)`)
        ]));
        sections.push(section("2: COUNTER-MOVE THAT DID NOT CLOSE THE GAP", [
            row("Counter candles", `${(pattern.confirm_indices || []).length} (max ${pattern.confirm_max_candles ?? "--"})`),
            row("Retrace of the gap", `${formatNumber(pattern.confirm_retrace * 100, 1)}% (allowed ${formatNumber(pattern.confirm_min_retrace * 100, 0)}% - ${formatNumber(pattern.confirm_max_retrace * 100, 0)}%)`, pattern.confirm_pass === true ? true : (confirmFail ? false : null)),
            row("Counter extreme", formatNumber(pattern.confirm_extreme)),
            row("Pattern extreme", formatNumber(pattern.pattern_extreme)),
            row("Stayed on the gap side of the EMA", reason === "confirm_crossed_ema" ? "No" : ((pattern.confirm_indices || []).length ? "Yes" : "--"), reason === "confirm_crossed_ema" ? false : ((pattern.confirm_indices || []).length ? true : null))
        ]));
        sections.push(section("3: START OF THE MOVE BACK (TRIGGER)", [
            row("Trade side", sideLabel),
            row("Trigger rule", pattern.trigger_rule || (pattern.trigger_level != null ? `beyond ${formatNumber(pattern.trigger_level)}` : "--")),
            row("Live price", formatNumber(pattern.trigger_live_price)),
            row("Trigger hit", pattern.trigger_hit === true ? "Yes" : (pattern.trigger_hit === false ? "No" : "--"), pattern.trigger_hit === true ? true : (pattern.trigger_hit === false ? false : null)),
            row("Hold", Number.isFinite(holdElapsed) ? `${formatNumber(holdElapsed, 1)}s / ${Number.isFinite(holdTarget) ? holdTarget.toFixed(0) : "--"}s` : `-- / ${Number.isFinite(holdTarget) ? holdTarget.toFixed(0) : "--"}s`),
            row("Invalidation level", formatNumber(pattern.invalidation_level)),
            row("Planned stop", formatNumber(pattern.stop_level)),
            row("Gap-fill target", formatNumber(pattern.target_level))
        ]));
        sections.push(section("4: RISK CAPS AND PLAN", [
            row("Max loss per position", `${formatNumber((risk.max_loss_pct || 0) * 100, 2)}% of balance${risk.risk_budget != null ? ` (${formatNumber(risk.risk_budget)})` : ""}`),
            row("Max reward", `${formatNumber(risk.max_reward_multiple, 1)} x stop distance (min ${formatNumber(risk.min_reward_multiple, 1)} x)`),
            row("Entry / SL / TP", trade.entry != null ? `${formatNumber(trade.entry)} / ${formatNumber(trade.sl)} / ${formatNumber(trade.tp)}` : "--"),
            row("Lots", trade.lots != null ? formatLots(trade.lots) : "--"),
            row("Reward multiple", trade.reward_multiple != null ? `${formatNumber(trade.reward_multiple)} R` : "--", trade.reward_multiple != null ? trade.reward_multiple <= (risk.max_reward_multiple || 2) + 1e-9 : null),
            row("Planned loss / gain", trade.entry != null ? `${formatNumber(trade.planned_loss)} / ${formatNumber(trade.planned_gain)}` : "--", trade.planned_loss != null && trade.risk_budget != null ? trade.planned_loss <= trade.risk_budget + 1e-9 : null)
        ]));
        const logs = checklist.log || [];
        if (logs.length) {
            sections.push(section("Checklist Log", logs.map((line) => `<div class="checklist-row"><span class="checklist-note">${line}</span></div>`)));
        }
        checklistEl.innerHTML = sections.join("");
    }

    async function refreshRates() {
        const response = await dashboardFetch("/api/rates");
        if (!response.ok) {
            renderChecklist(null);
            return;
        }
        const data = await response.json();
        const rates = data.rates || [];
        if (ratesTimeframeEl) ratesTimeframeEl.textContent = data.timeframe || "--";
        if (ratesLookbackEl) ratesLookbackEl.textContent = data.lookback ?? "--";
        if (ratesTrendWindowEl) ratesTrendWindowEl.textContent = data.trend_window ?? "--";
        const emaSeries = data.trend_ema_series || [];
        const emaSeriesPoints = emaSeries.reduce((count, value) => {
            if (value == null) return count;
            const num = Number(value);
            return count + (Number.isFinite(num) ? 1 : 0);
        }, 0);
        if (ratesEmaSeriesEl) {
            ratesEmaSeriesEl.textContent = `${emaSeriesPoints}/${emaSeries.length}`;
        }
        const trendGate = data.strategy_checklist?.trend || {};
        if (ratesTrendEl) {
            if (trendGate.long_all_above) {
                ratesTrendEl.textContent = "Long (EMA gate)";
            } else if (trendGate.short_all_below) {
                ratesTrendEl.textContent = "Short (EMA gate)";
            } else {
                ratesTrendEl.textContent = "--";
            }
        }
        if (condTrendLongEl) condTrendLongEl.checked = trendGate.long_all_above === true;
        if (condTrendShortEl) condTrendShortEl.checked = trendGate.short_all_below === true;
        const ema60Sentiment = data.ema60_sentiment || null;
        if (condEma60LongEl) condEma60LongEl.checked = ema60Sentiment === "Long";
        if (condEma60ShortEl) condEma60ShortEl.checked = ema60Sentiment === "Short";
        if (condAgreeEl) condAgreeEl.checked = trendGate.long_all_above === true || trendGate.short_all_below === true;
        if (ratesCountEl) ratesCountEl.textContent = data.count ?? rates.length ?? "--";
        if (ratesLastTimeEl) {
            const last = rates[rates.length - 1];
            if (last && last.time) {
                ratesLastTimeEl.textContent = new Date(last.time).toLocaleString();
            } else {
                ratesLastTimeEl.textContent = "--";
            }
        }
        lastRates = rates;
        lastEmaSeries = emaSeries;
        lastSmaSeries = data.trend_sma_series || [];
        const checklist = data.strategy_checklist || {};
        lastStrategyChecklist = checklist;
        drawCandles(ratesChart, rates, lastEmaSeries, lastSmaSeries, checklist, chartState);
        const confirmReason = checklist.pattern?.confirmation_analysis?.reason || "";
        const checklistLog = checklist.log || [];
        const explicitEmaMissing =
            confirmReason === "ema_missing_confirmation"
            || confirmReason === "ema_missing_gap"
            || checklistLog.some((line) => String(line).toLowerCase().includes("ema60 series unavailable"));
        const seriesUnavailable = emaSeries.length === 0 || emaSeriesPoints === 0;
        if (emaSeriesWarningEl) {
            if (explicitEmaMissing || seriesUnavailable) {
                emaSeriesWarningEl.style.display = "block";
                emaSeriesWarningEl.textContent = "EMA series unavailable for required candles. Trading is blocked until series is available.";
            } else {
                emaSeriesWarningEl.style.display = "none";
                emaSeriesWarningEl.textContent = "";
            }
        }

        if (planActionEl) {
            if (data.strategy_action === "BUY") {
                planActionEl.textContent = "Long (buy)";
            } else if (data.strategy_action === "SELL") {
                planActionEl.textContent = "Short (sell)";
            } else if (data.strategy_action) {
                planActionEl.textContent = data.strategy_action;
            } else {
                planActionEl.textContent = "HOLD";
            }
        }
        const plan = data.strategy_plan || null;
        if (planEntryEl) planEntryEl.textContent = plan ? formatPrice(plan.entry) : "--";
        if (planSlEl) planSlEl.textContent = plan ? formatPrice(plan.sl) : "--";
        if (planTpEl) planTpEl.textContent = plan ? formatPrice(plan.tp) : "--";
        if (planLotsEl) planLotsEl.textContent = plan ? formatLots(plan.lots) : "--";
        const planRrEl = document.getElementById("plan-rr");
        if (planRrEl) {
            planRrEl.textContent = plan && plan.reward_multiple != null
                ? `${formatNumber(plan.reward_multiple)} R (cap ${formatNumber(plan.max_reward_multiple ?? 2, 1)} R)`
                : "--";
        }
        if (planReasonEl) {
            const reason = data.strategy_reason || (plan ? plan.reason : "");
            planReasonEl.textContent = emaMessage(reason) || "--";
        }
        if (planUpdatedEl) {
            planUpdatedEl.textContent = data.strategy_at ? new Date(data.strategy_at).toLocaleString() : "--";
        }
        renderChecklist(data.strategy_checklist);
    }

    renderChecklist(null);
    poll(pollTickOnce, 400, () => { quoteTime.textContent = "Quote feed reconnecting"; });
    poll(pollPositionsOnce, 2000);
    poll(pollLogsOnce, 2000);
    poll(refreshStatus, 5000);
    updateWindowCountdown();
    setInterval(updateWindowCountdown, 1_000);
    poll(refreshRates, 5000);

    if (maxSpreadEl) {
        maxSpreadEl.textContent = maxSpreadLimit > 0 ? maxSpreadLimit.toFixed(2) : "disabled";
    }

    if (ratesChart) {
        let dragActive = false;
        let dragStartX = 0;
        let dragStartOffset = 0;

        ratesChart.addEventListener("mousedown", (event) => {
            if (!lastRates.length) return;
            dragActive = true;
            dragStartX = event.clientX;
            dragStartOffset = chartState.offset;
            ratesChart.classList.add("dragging");
        });
        window.addEventListener("mouseup", () => {
            dragActive = false;
            ratesChart.classList.remove("dragging");
        });
        window.addEventListener("mousemove", (event) => {
            if (!dragActive || !lastRates.length) return;
            const rect = ratesChart.getBoundingClientRect();
            const windowInfo = getWindow(lastRates, chartState);
            if (!windowInfo.windowSize || rect.width <= 0) return;
            const deltaX = event.clientX - dragStartX;
            const barsPerPixel = windowInfo.windowSize / rect.width;
            const deltaBars = Math.round(deltaX * barsPerPixel);
            chartState.offset = clamp(dragStartOffset - deltaBars, 0, windowInfo.maxStart);
            redrawChart();
        });
        ratesChart.addEventListener("mouseleave", () => {
            dragActive = false;
            ratesChart.classList.remove("dragging");
        });
        ratesChart.addEventListener("wheel", (event) => {
            if (!lastRates.length) return;
            event.preventDefault();
            const rect = ratesChart.getBoundingClientRect();
            const ratio = rect.width ? (event.clientX - rect.left) / rect.width : 0.5;
            const zoomFactor = event.deltaY < 0 ? 1.2 : 0.83;
            applyZoom(zoomFactor, ratio);
        }, { passive: false });
    }

    if (zoomInBtn) {
        zoomInBtn.addEventListener("click", () => {
            applyZoom(1.2, 0.5);
        });
    }
    if (zoomOutBtn) {
        zoomOutBtn.addEventListener("click", () => {
            applyZoom(1 / 1.2, 0.5);
        });
    }
    if (fitBtn) {
        fitBtn.addEventListener("click", () => {
            chartState.zoom = 1;
            chartState.offset = 0;
            redrawChart();
        });
    }
})();
