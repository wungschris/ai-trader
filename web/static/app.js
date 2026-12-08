(function () {
    const engineStatus = document.getElementById("engine-status");
    const schedulerStatus = document.getElementById("scheduler-status");
    let nextWindowOpen = NaN;
    const bidEl = document.getElementById("tick-bid");
    const askEl = document.getElementById("tick-ask");
    const spreadEl = document.getElementById("tick-spread");
    const spreadIndexEl = document.getElementById("tick-spread-index");
    const ratesTimeframeEl = document.getElementById("rates-timeframe");
    const ratesLookbackEl = document.getElementById("rates-lookback");
    const ratesTrendEl = document.getElementById("rates-trend");
    const ratesCountEl = document.getElementById("rates-count");
    const ratesLastTimeEl = document.getElementById("rates-last-time");
    const ratesChart = document.getElementById("rates-chart");
    const zoomInBtn = document.getElementById("chart-zoom-in");
    const zoomOutBtn = document.getElementById("chart-zoom-out");
    const fitBtn = document.getElementById("chart-fit");
    const condTrendLongEl = document.getElementById("cond-trend-long");
    const condTrendShortEl = document.getElementById("cond-trend-short");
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
        if (checklist?.strategy === "adaptive") checklist = checklist.gapfade || {};
        const pattern = checklist?.pattern || {};
        if (checklist?.strategy === "gapfade") {
            // Shade today's cash session; draw the open, the target (yesterday's close) and the stop.
            const setup = checklist.setup || {};
            const from = Date.parse(setup.window_start_utc || "");
            const until = Date.parse(setup.exit_utc || "");
            const session = new Set();
            if (Number.isFinite(from)) {
                lastRates.forEach((bar, idx) => {
                    const t = Date.parse(bar.time);
                    if (t >= from && (!Number.isFinite(until) || t < until)) session.add(idx);
                });
            }
            return {
                gap: session,
                reference: new Set(),
                levels: {
                    trigger: setup.today_open,
                    stop: setup.stop,
                    target: setup.target ?? setup.prev_close
                },
                labels: { trigger: "OPEN", stop: "SL", target: setup.target != null ? "TP" : "PREV CLOSE" },
                side: setup.side || null
            };
        }
        {
            const armed = pattern.phase === "armed";
            return {
                gap: toIndexSet(pattern.trend_indices),
                reference: toIndexSet(pattern.pullback_indices),
                levels: armed ? {
                    trigger: pattern.trigger_level,
                    stop: pattern.stop_level,
                    target: pattern.target_level,
                    invalidation: pattern.invalidation_level
                } : {},
                side: armed ? pattern.side : null
            };
        }
        return { gap: new Set(), reference: new Set(), levels: {}, side: null };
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
                drawMarkerTag("C", xCenter, yLow + 4, "#f59e0b");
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
        const labels = markerSets.labels || {};
        drawLevel(levels.stop, "#f87171", labels.stop || "SL");
        drawLevel(levels.target, "#4ade80", labels.target || "TP");
        drawLevel(levels.trigger, "#22d3ee", labels.trigger || "TRIG");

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

    function renderChecklist(checklist) {
        if (!checklistEl) return;
        if (!checklist) {
            checklistEl.innerHTML = `<div class="checklist-row"><span class="checklist-note">Waiting for the first candles...</span></div>`;
            return;
        }
        if (checklist.strategy === "gapfade") {
            renderGapFadeChecklist(checklist);
            return;
        }
        if (checklist.strategy === "adaptive") {
            renderAdaptiveChecklist(checklist);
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
        const inTrade = phase === "in_trade";
        const trendCount = (pattern.trend_indices || []).length;
        const pullbackCount = (pattern.pullback_indices || []).length;
        const colour = pattern.trend_dir > 0 ? "green" : (pattern.trend_dir < 0 ? "red" : "mixed");
        const trendState = inTrade ? "PASS" : pattern.trend_pass ? "PASS" : (reason === "trend_too_short" || reason === "trend_too_small" || reason === "trend_not_prominent" || reason === "no_trend" ? "FAIL" : "WAIT");
        const pullbackFail = reason === "pullback_too_deep" || reason === "pullback_too_long";
        const pullbackState = inTrade ? "PASS" : pattern.pullback_pass ? "PASS" : (pullbackFail ? "FAIL" : "WAIT");
        const holdTarget = Number(pattern.post_confirmation_hold_seconds);
        const holdElapsed = Number(pattern.hold_elapsed_seconds);
        const resumeState = inTrade ? "PASS" : phase !== "armed" ? "WAIT"
            : (pattern.trigger_hit && Number.isFinite(holdElapsed) && holdElapsed >= holdTarget ? "PASS" : "WAIT");
        const planState = inTrade ? "PASS" : (trade.entry != null ? "PASS" : "WAIT");
        const sideLabel = pattern.side === "BUY" ? "Long (buy)" : (pattern.side === "SELL" ? "Short (sell)" : "--");
        const sections = [];
        sections.push(`<div class="checklist-section"><h5>STEP TRACKER</h5><div class="step-summary-grid step-summary-grid--four">` +
            chip("1", "TREND", trendState) + chip("2", "PULLBACK", pullbackState) +
            chip("3", "RESUME", resumeState) + chip("4", "PLAN", planState) + `</div></div>`);
        sections.push(section("Overview", [
            row("Engine state", checklist.state || "--"),
            row("What we see", pattern.reason_label || reason || "--"),
            row("Entry checks enabled", checklist.scheduler_open ? "Yes" : "No", checklist.scheduler_open === true)
        ]));
        if (inTrade) {
            sections.push(section("IN A TRADE", [
                row("Position", pattern.position_side || "--"),
                row("Rule", "Stop at -x, stop to breakeven after +x, out at 2x")
            ]));
        } else {
            sections.push(section("1: TREND (a run of same-colour candles)", [
                row("Run", trendCount ? `${trendCount} ${colour} candles in a row (need ${pattern.trend_min_candles ?? "--"})` : "No run yet", pattern.trend_pass === true ? true : (trendCount ? false : null)),
                row("Run size vs recent candles", trendCount && pattern.atr > 0 ? `${formatNumber(pattern.trend_span / pattern.atr, 1)} typical candles (need ${formatNumber(pattern.trend_atr_multiple, 1)})` : "--", pattern.trend_pass === true ? true : (reason === "trend_too_small" ? false : null)),
                row("Stands out vs the candles before it", trendCount && pattern.context_range > 0 ? `${formatNumber(pattern.trend_prominence * 100, 0)}% of the previous ${pattern.context_candles ?? "--"} candles' range${pattern.trend_prominence_required > 0 ? ` (need ${formatNumber(pattern.trend_prominence_required * 100, 0)}%)` : ""}` : "--", pattern.trend_pass === true ? true : (reason === "trend_not_prominent" ? false : null)),
                row("Run from / to", trendCount ? `${formatNumber(pattern.trend_start)} -> ${formatNumber(pattern.trend_end)}` : "--")
            ]));
            sections.push(section("2: SMALL PULLBACK (opposite colour, gives back little)", [
                row("Pullback candles", `${pullbackCount} (max ${pattern.confirm_max_candles ?? "--"})`, pattern.pullback_pass === true ? true : (pullbackFail ? false : null)),
                row("Gave back", pullbackCount ? `${formatNumber(pattern.pullback_retrace * 100, 0)}% of the run (max ${formatNumber((pattern.confirm_max_retrace || 0) * 100, 0)}%)` : "--"),
                row("Pullback extreme", formatNumber(pattern.pullback_extreme)),
                row("Resume candles closed", `${(pattern.resume_indices || []).length}`)
            ]));
            sections.push(section("3: RESUME (jump in as the run continues)", [
                row("Trade side", sideLabel),
                row("Trigger rule", pattern.trigger_rule || (pattern.trigger_level != null ? `beyond ${formatNumber(pattern.trigger_level)}` : "--")),
                row("Live price", formatNumber(pattern.trigger_live_price)),
                row("Trigger hit", pattern.trigger_hit === true ? "Yes" : (pattern.trigger_hit === false ? "No" : "--"), pattern.trigger_hit === true ? true : (pattern.trigger_hit === false ? false : null)),
                row("Hold", Number.isFinite(holdElapsed) ? `${formatNumber(holdElapsed, 1)}s / ${Number.isFinite(holdTarget) ? holdTarget.toFixed(0) : "--"}s` : `-- / ${Number.isFinite(holdTarget) ? holdTarget.toFixed(0) : "--"}s`),
                row("Give up if price passes", formatNumber(pattern.invalidation_level)),
                row("Planned stop", formatNumber(pattern.stop_level))
            ]));
        }
        sections.push(section("4: RISK (lose at most x, breakeven after +x, take 2x)", [
            row("x = max loss per position", `${formatNumber((risk.max_loss_pct || 0) * 100, 2)}% of balance${risk.risk_budget != null ? ` (${formatNumber(risk.risk_budget)})` : ""}`),
            row("Target", `${formatNumber(risk.max_reward_multiple, 1)}x the stop distance`),
            row("Breakeven", risk.breakeven_after_r > 0 ? `stop moves to entry after +${formatNumber(risk.breakeven_after_r, 1)}x` : "Off"),
            row("Entry / SL / TP", trade.entry != null ? `${formatNumber(trade.entry)} / ${formatNumber(trade.sl)} / ${formatNumber(trade.tp)}` : "--"),
            row("Lots", trade.lots != null ? formatLots(trade.lots) : "--"),
            row("Planned loss / gain", trade.entry != null ? `${formatNumber(trade.planned_loss)} / ${formatNumber(trade.planned_gain)}` : "--", trade.planned_loss != null && trade.risk_budget != null ? trade.planned_loss <= trade.risk_budget + 1e-9 : null)
        ]));
        const logs = checklist.log || [];
        if (logs.length) {
            sections.push(section("Checklist Log", logs.map((line) => `<div class="checklist-row"><span class="checklist-note">${line}</span></div>`)));
        }
        checklistEl.innerHTML = sections.join("");
    }


    function escapeHtml(value) {
        return String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    }

    function localTime(iso) {
        const t = Date.parse(iso || "");
        return Number.isFinite(t) ? new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "--";
    }

    function renderAdaptiveChecklist(checklist) {
        const m = checklist.model || {};
        const trade = checklist.trade || {};
        const settings = m.settings || {};
        const ev = m.evidence || {};
        const row = (label, value) => `<div class="checklist-row"><span>${label}</span><span class="value">${escapeHtml(value)}</span></div>`;
        const pts = (v) => (v == null ? "--" : `${v >= 0 ? "+" : ""}${formatNumber(v, 1)} pts`);
        const rows = [
            row("Engine state", checklist.state || "--"),
            row("Last decision", (checklist.log || []).slice(-1)[0] || "--"),
            row("Model expects (buy / sell)", `${pts(m.buy_points)} / ${pts(m.sell_points)}`),
            row("Trades when better than", pts(m.threshold_points)),
            row("Target / stop", settings.tp_atr != null ? `${settings.tp_atr} / ${settings.sl_atr} ATR (ATR ${formatNumber(m.atr, 1)} pts)` : "--"),
            row("Time exit", settings.hold_bars != null ? `${settings.hold_bars * 5} minutes` : "--"),
            row("Trained", m.trained_utc ? `${new Date(m.trained_utc).toLocaleString()} on the last ${settings.train_days || "all"} days (${m.samples} bars)` : "Not trained"),
            row("Unseen-history test", ev.trades_per_day != null ? `${ev.trades_per_day}/day, ${formatNumber(ev.win_rate * 100, 0)}% won, ${pts(ev.points_per_trade)} per trade` : "--")
        ];
        if (trade.entry != null) {
            rows.push(row("Order", `${trade.side} ${trade.lots} lot at ${formatNumber(trade.entry)}, target ${formatNumber(trade.tp)}, stop ${formatNumber(trade.sl)}, out after ${trade.hold_minutes} min`));
        }
        const modelHtml = `<div class="checklist-section"><h5>ADAPTIVE MODEL (every 5-minute candle while the market is open)</h5>${rows.join("")}</div>`;
        if (checklist.gapfade && checklist.gapfade.strategy === "gapfade") {
            renderGapFadeChecklist(checklist.gapfade);
            checklistEl.innerHTML = modelHtml + checklistEl.innerHTML;
        } else {
            checklistEl.innerHTML = modelHtml;
        }
    }

    function renderGapFadeChecklist(checklist) {
        const s = checklist.setup || {};
        const trade = checklist.trade || {};
        const risk = checklist.risk || {};
        const evidence = checklist.evidence || null;
        const inTrade = checklist.state === "POSITION_OPEN";
        function row(label, value, pass) {
            const status = pass == null ? "" : (pass ? "PASS" : "FAIL");
            const cls = pass == null ? "" : (pass ? "checklist-pass" : "checklist-fail");
            return `<div class="checklist-row"><span>${label}</span>` +
                `<span class="value ${cls}">${escapeHtml(value)}${status ? ` (${status})` : ""}</span></div>`;
        }
        function section(title, rows) {
            return `<div class="checklist-section"><h5>${title}</h5>${rows.filter(Boolean).join("")}</div>`;
        }
        function chip(step, label, state) {
            const cls = state === "PASS" ? "pass" : (state === "FAIL" ? "fail" : "wait");
            return `<div class="step-chip ${cls}"><div class="step-chip-title">${step}</div>` +
                `<div class="step-chip-label">${label}</div><div class="step-chip-state">${state}</div></div>`;
        }
        const gapState = s.gap_pass === true ? "PASS" : (s.gap_pass === false ? "FAIL" : "WAIT");
        const rsiState = s.rsi_pass === true ? "PASS" : (s.rsi_pass === false ? "FAIL" : "WAIT");
        const windowState = inTrade ? "PASS" : s.window_state === "open" ? "OPEN"
            : (s.window_state === "closed" ? "DONE" : "WAIT");
        const planState = inTrade || trade.entry != null ? "PASS"
            : (s.gap_pass === false || s.rsi_pass === false ? "SKIP" : "WAIT");
        const gapText = s.gap_pct != null
            ? `${s.gap_points > 0 ? "Up" : "Down"} ${formatNumber(Math.abs(s.gap_points), 1)} pts = ${formatNumber(s.gap_pct, 3)}% (trade ${formatNumber(s.gap_min_pct, 2)}-${formatNumber(s.gap_max_pct, 2)}%)`
            : "Waiting for the 09:30 open";
        const sideText = s.side === "SELL" ? "Sell the gap up" : (s.side === "BUY" ? "Buy the gap down" : "--");
        const sections = [];
        sections.push(`<div class="checklist-section"><h5>TODAY (${escapeHtml(s.today || "--")}, New York)</h5><div class="step-summary-grid step-summary-grid--four">` +
            chip("1", "GAP SIZE", gapState) + chip("2", "REGIME", rsiState) +
            chip("3", "09:30 WINDOW", windowState) + chip("4", "PLAN", planState) + `</div></div>`);
        sections.push(section("Decision", [
            row("Engine state", checklist.state || "--"),
            row("What we see", s.reason_label || "--"),
            row("Entry checks enabled", checklist.scheduler_open ? "Yes" : "No", checklist.scheduler_open === true)
        ]));
        sections.push(section("1: GAP (09:30 open vs yesterday's cash close)", [
            row("Yesterday's close", s.prev_close != null ? `${formatNumber(s.prev_close)} (${s.prev_day || "--"})` : "--"),
            row("Today's 09:30 open", s.today_open != null ? formatNumber(s.today_open) : "Not yet"),
            row("Gap", gapText, s.gap_pass ?? null)
        ]));
        sections.push(section("2: REGIME (skip right after a sell-off)", [
            row(`${s.rsi_period || 5}-day RSI of cash closes`, s.rsi != null ? `${formatNumber(s.rsi, 0)} (need ${formatNumber(s.rsi_min, 0)}+)` : "--", s.rsi_pass ?? null)
        ]));
        sections.push(section("3: ENTRY WINDOW (your local time)", [
            row("Window", `${localTime(s.window_start_utc)} - ${localTime(s.window_end_utc)}`),
            row("Status", s.window_state === "open" ? "Open now" : (s.window_state === "closed" ? "Closed for today" : (s.window_state === "weekend" ? "Weekend" : "Not yet"))),
            row("Trade", sideText),
            row("Time exit", localTime(s.exit_utc))
        ]));
        sections.push(section("4: PLAN AND RISK", [
            row("Target (gap filled)", s.target != null ? formatNumber(s.target) : "--"),
            row("Stop (2.5 gaps beyond the open)", s.stop != null ? `${formatNumber(s.stop)} (${formatNumber(s.stop_distance, 0)} pts)` : "--"),
            row("Max loss per trade", `${formatNumber((risk.max_loss_pct || 0) * 100, 2)}% of balance${risk.risk_budget != null ? ` (${formatNumber(risk.risk_budget)})` : ""}`),
            row("Entry / SL / TP", trade.entry != null ? `${formatNumber(trade.entry)} / ${formatNumber(trade.sl)} / ${formatNumber(trade.tp)}` : "--"),
            row("Lots", trade.lots != null ? formatLots(trade.lots) : "--"),
            row("Planned loss / gain", trade.entry != null ? `${formatNumber(trade.planned_loss)} / ${formatNumber(trade.planned_gain)}` : "--",
                trade.planned_loss != null && trade.risk_budget != null ? trade.planned_loss <= trade.risk_budget + 1e-9 : null)
        ]));
        if (evidence) {
            sections.push(section("BACKTEST (see the evidence panel below)", [
                row("Win rate", `${formatNumber((evidence.win_rate || 0) * 100, 0)}% of ${evidence.trades} trades`),
                row("Average result", `${evidence.avg_r >= 0 ? "+" : ""}${formatNumber(evidence.avg_r, 3)} R per trade, profit factor ${formatNumber(evidence.profit_factor, 2)}`)
            ]));
        }
        const logs = checklist.log || [];
        if (logs.length) {
            sections.push(section("Checklist Log", logs.map((line) => `<div class="checklist-row"><span class="checklist-note">${escapeHtml(line)}</span></div>`)));
        }
        checklistEl.innerHTML = sections.join("");
    }

    // region evidence panel
    const evidenceEl = document.getElementById("evidence");
    let lastEvidence = null;

    function pct(value, digits = 0) {
        return value == null ? "--" : `${formatNumber(value * 100, digits)}%`;
    }

    function signed(value, digits = 2) {
        return value == null ? "--" : `${value >= 0 ? "+" : ""}${formatNumber(value, digits)}`;
    }

    function drawEvidenceCurve(summary) {
        const canvas = document.getElementById("evidence-curve");
        if (!canvas || !summary?.curve?.length) return;
        const dpr = window.devicePixelRatio || 1;
        const rect = canvas.getBoundingClientRect();
        canvas.width = Math.max(1, rect.width * dpr);
        canvas.height = Math.max(1, rect.height * dpr);
        const ctx = canvas.getContext("2d");
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        const w = rect.width, h = rect.height;
        const pad = { top: 10, right: 12, bottom: 22, left: 64 };
        const start = summary.curve_balance;
        const points = [{ day: summary.period?.[0], equity: start }, ...summary.curve];
        const values = points.map((p) => p.equity);
        const min = Math.min(...values), max = Math.max(...values);
        const span = max - min || 1;
        const x = (i) => pad.left + (i / Math.max(1, points.length - 1)) * (w - pad.left - pad.right);
        const y = (v) => pad.top + ((max - v) / span) * (h - pad.top - pad.bottom);
        ctx.clearRect(0, 0, w, h);
        ctx.font = "11px Space Grotesk, Segoe UI, system-ui, sans-serif";
        ctx.fillStyle = "#8b9bb4";
        ctx.strokeStyle = "rgba(148, 163, 184, 0.18)";
        for (let i = 0; i < 4; i += 1) {
            const v = max - (span * i) / 3;
            ctx.beginPath(); ctx.moveTo(pad.left, y(v)); ctx.lineTo(w - pad.right, y(v)); ctx.stroke();
            ctx.fillText(formatNumber(v, 0), 4, y(v) + 4);
        }
        // Start balance reference.
        ctx.setLineDash([4, 4]);
        ctx.strokeStyle = "rgba(148, 163, 184, 0.5)";
        ctx.beginPath(); ctx.moveTo(pad.left, y(start)); ctx.lineTo(w - pad.right, y(start)); ctx.stroke();
        ctx.setLineDash([]);
        ctx.strokeStyle = "#22d3ee";
        ctx.lineWidth = 2;
        ctx.beginPath();
        points.forEach((p, i) => (i ? ctx.lineTo(x(i), y(p.equity)) : ctx.moveTo(x(i), y(p.equity))));
        ctx.stroke();
        ctx.lineWidth = 1;
        ctx.fillStyle = "#8b9bb4";
        ctx.fillText(points[0].day || "", pad.left, h - 6);
        const lastLabel = points[points.length - 1].day || "";
        ctx.fillText(lastLabel, w - pad.right - ctx.measureText(lastLabel).width, h - 6);
    }

    function renderEvidence(summary) {
        if (!evidenceEl || !summary) return;
        lastEvidence = summary;
        const rule = summary.rule || {};
        const lead = document.getElementById("evidence-lead");
        lead.textContent = `Replayed on OANDA US30 5-minute bars from ${summary.period[0]} to ${summary.period[1]} ` +
            `(${summary.sessions} sessions) with real spreads and slippage. The rule was tuned on data before ` +
            `${summary.test.from} and then checked on the months after it, which it never saw.`;
        const tiles = [
            ["Win rate", pct(summary.win_rate), `${summary.trades} trades, about ${summary.trades_per_month} a month`],
            ["Average result", `${signed(summary.avg_r, 3)} R`, `win ${signed(summary.avg_win_r, 2)} R, loss ${signed(summary.avg_loss_r, 2)} R`],
            ["Profit factor", formatNumber(summary.profit_factor, 2), "gross won / gross lost"],
            ["Worst drawdown", `${formatNumber(summary.max_drawdown_r, 1)} R`, "1 R = one full stop"],
            ["Tuning months", pct(summary.train.win_rate), `${summary.train.n} trades, ${signed(summary.train.avg_r, 3)} R each`],
            ["Unseen months", pct(summary.test.win_rate), `${summary.test.n} trades, ${signed(summary.test.avg_r, 3)} R each`]
        ];
        document.getElementById("evidence-tiles").innerHTML = tiles.map(([label, value, note]) =>
            `<div class="evidence-tile"><div class="tile-label">${label}</div><div class="tile-value">${escapeHtml(value)}</div><div class="tile-note">${escapeHtml(note)}</div></div>`).join("");
        const riskText = `${formatNumber((summary.risk_pct ?? 0.003) * 100, 1)}%`;
        document.getElementById("evidence-curve-caption").textContent =
            `Account balance from ${formatNumber(summary.curve_balance, 0)}, compounding at ${riskText} risk per trade`;
        document.getElementById("evidence-months").innerHTML = (summary.monthly || []).map((m) =>
            `<div class="evidence-month ${m.sum_r >= 0 ? "up" : "down"}" title="${m.n} trades, ${pct(m.win_rate)} won">` +
            `${escapeHtml(m.month)}<strong>${signed(m.sum_r, 1)} R</strong>${m.n} tr, ${pct(m.win_rate)}</div>`).join("");
        const accounts = Object.entries(summary.accounts || {}).sort((a, b) => Number(a[0]) - Number(b[0]));
        document.getElementById("evidence-accounts").innerHTML =
            `<thead><tr><th>Start balance</th><th>Trades taken</th><th>Skipped (stop too wide)</th><th>Result</th><th>Worst dip</th></tr></thead><tbody>` +
            accounts.map(([, a]) => `<tr><td>${formatNumber(a.start, 0)}</td><td>${a.taken}</td>` +
                `<td class="${a.skipped_unaffordable ? "bad-text" : ""}">${a.skipped_unaffordable}</td>` +
                `<td class="${a.return_pct >= 0 ? "ok-text" : "bad-text"}">${signed(a.return_pct, 1)}%</td><td>${formatNumber(a.max_drawdown_pct, 1)}%</td></tr>`).join("") + `</tbody>`;
        const ticks = summary.tick_check || {};
        const tickRows = (ticks.rows || []).filter((r) => r.r != null);
        document.getElementById("evidence-ticks").innerHTML = tickRows.length
            ? `<thead><tr><th>Day</th><th>Side</th><th>Gap</th><th>Spread</th><th>Exit</th><th>R</th></tr></thead><tbody>` +
              tickRows.map((r) => `<tr><td>${escapeHtml(r.day)}</td><td>${escapeHtml(r.side)}</td><td>${formatNumber(r.gap_pct, 2)}%</td>` +
                `<td>${formatNumber(r.spread, 1)}</td><td>${escapeHtml(r.outcome)}</td><td class="${r.r >= 0 ? "ok-text" : "bad-text"}">${signed(r.r, 2)}</td></tr>`).join("") +
              `<tr><th colspan="5">${ticks.wins}/${ticks.n} won</th><th>${signed(ticks.sum_r, 2)}</th></tr></tbody>`
            : `<tbody><tr><td>No cached tick days with a setup yet.</td></tr></tbody>`;
        document.getElementById("evidence-note").textContent =
            `Costs: ${summary.costs}. Rule: gaps ${rule.gap_pct?.[0]}-${rule.gap_pct?.[1]}%, 5-day RSI at least ${rule.rsi_min}, ` +
            `target ${formatNumber((rule.fill || 1) * 100, 0)}% of the gap, stop ${rule.stop_gap} gaps, exit ${rule.exit_time_ny} New York. ` +
            `At ${riskText} risk the minimum lot needs a balance of about ${formatNumber(summary.balance_needed_for_all_trades, 0)} to take every setup ` +
            `(median ${formatNumber(summary.balance_needed_for_median_trade, 0)}); smaller balances skip the wider stops. ` +
            `A backtest is evidence, not a promise: months with a strong sell-off lose.`;
        drawEvidenceCurve(summary);
    }

    async function refreshEvidence() {
        if (!evidenceEl) return;
        const response = await dashboardFetch("/api/evidence");
        if (!response.ok) {
            document.getElementById("evidence-lead").textContent =
                "No backtest yet. Run: python tools/gapfade_backtest.py";
            return;
        }
        renderEvidence(await response.json());
    }
    window.addEventListener("resize", () => lastEvidence && drawEvidenceCurve(lastEvidence));
    // endregion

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
        const gapChecklist = data.strategy_checklist?.strategy === "adaptive"
            ? data.strategy_checklist.gapfade : data.strategy_checklist;
        const isGapFade = gapChecklist?.strategy === "gapfade";
        if (isGapFade) {
            const setup = gapChecklist.setup || {};
            if (ratesTrendEl) {
                ratesTrendEl.textContent = setup.gap_points != null
                    ? `Gap ${setup.gap_points > 0 ? "up" : "down"} ${formatNumber(setup.gap_pct, 2)}%`
                    : "Waiting for 09:30";
            }
            if (condTrendLongEl) condTrendLongEl.checked = setup.gap_pass === true;
            if (condTrendShortEl) condTrendShortEl.checked = setup.rsi_pass === true;
        } else {
            const trendGate = data.strategy_checklist?.trend || {};
            if (ratesTrendEl) {
                ratesTrendEl.textContent = trendGate.long_all_above ? "Up (green run)" : (trendGate.short_all_below ? "Down (red run)" : "--");
            }
            if (condTrendLongEl) condTrendLongEl.checked = trendGate.long_all_above === true;
            if (condTrendShortEl) condTrendShortEl.checked = trendGate.short_all_below === true;
        }
        if (ratesCountEl) ratesCountEl.textContent = data.count ?? rates.length ?? "--";
        if (ratesLastTimeEl) {
            const last = rates[rates.length - 1];
            if (last && last.time) {
                ratesLastTimeEl.textContent = new Date(last.time).toLocaleString();
            } else {
                ratesLastTimeEl.textContent = "--";
            }
        }
        if (isGapFade && !chartState.initialised && rates.length > 200) {
            // Start on roughly the last day of 5-minute bars instead of all of them.
            chartState.zoom = rates.length / 200;
            chartState.offset = rates.length;
            chartState.initialised = true;
        }
        lastRates = rates;
        lastEmaSeries = [];
        lastSmaSeries = [];
        const checklist = data.strategy_checklist || {};
        lastStrategyChecklist = checklist;
        drawCandles(ratesChart, rates, lastEmaSeries, lastSmaSeries, checklist, chartState);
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
    poll(refreshEvidence, 60000);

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
