(function () {
    const snapshotSelect = document.getElementById("snapshot-select");
    const snapshotMessage = document.getElementById("snapshot-message");
    const snapshotDownload = document.getElementById("snapshot-download");
    const replayStart = document.getElementById("replay-start");
    const replayStop = document.getElementById("replay-stop");
    const replayMessage = document.getElementById("replay-message");
    const replayStatus = document.getElementById("replay-status");
    const replayProgress = document.getElementById("replay-progress");
    const summaryTable = document.getElementById("summary-table");
    const tradesTable = document.getElementById("trades-table");

    async function apiPost(path, payload) {
        const response = await fetch(path, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload || {})
        });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || "Request failed");
        }
        return response.json().catch(() => ({}));
    }

    async function apiGet(path) {
        const response = await fetch(path);
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.detail || "Request failed");
        }
        return response.json().catch(() => ({}));
    }

    function toUtcIso(value) {
        if (!value) return null;
        const cleaned = value.endsWith("Z") ? value : `${value}Z`;
        const dt = new Date(cleaned);
        if (Number.isNaN(dt.getTime())) return null;
        return dt.toISOString();
    }

    function formatTime(value) {
        if (!value) return "--";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return "--";
        return date.toISOString().replace("T", " ").replace("Z", " UTC");
    }

    function formatNumber(value, digits = 2) {
        if (value == null) return "--";
        const num = Number(value);
        return Number.isFinite(num) ? num.toFixed(digits) : "--";
    }

    function renderSnapshots(list) {
        if (!snapshotSelect) return;
        snapshotSelect.innerHTML = "";
        if (!list.length) {
            const option = document.createElement("option");
            option.value = "";
            option.textContent = "No snapshots available";
            snapshotSelect.appendChild(option);
            return;
        }
        list.forEach((snap) => {
            const option = document.createElement("option");
            option.value = snap.id;
            option.textContent = `${snap.symbol} ${snap.timeframe} ${formatTime(snap.start_utc)} -> ${formatTime(snap.end_utc)} (${snap.bars})`;
            snapshotSelect.appendChild(option);
        });
    }

    async function refreshSnapshots() {
        try {
            const data = await apiGet("/api/snapshots");
            renderSnapshots(data.snapshots || []);
        } catch (err) {
            if (snapshotMessage) snapshotMessage.textContent = err.message;
        }
    }

    if (snapshotDownload) {
        snapshotDownload.addEventListener("click", async () => {
            const symbol = document.getElementById("snapshot-symbol").value.trim();
            const timeframe = document.getElementById("snapshot-timeframe").value;
            const start = document.getElementById("snapshot-start").value;
            const end = document.getElementById("snapshot-end").value;
            if (!symbol || !start || !end) {
                if (snapshotMessage) snapshotMessage.textContent = "Symbol, start, and end are required.";
                return;
            }
            if (snapshotMessage) snapshotMessage.textContent = "Downloading...";
            try {
                const startIso = toUtcIso(start);
                const endIso = toUtcIso(end);
                if (!startIso || !endIso) {
                    throw new Error("Invalid start or end time");
                }
                await apiPost("/api/snapshots", {
                    symbol,
                    timeframe,
                    start_utc: startIso,
                    end_utc: endIso
                });
                if (snapshotMessage) snapshotMessage.textContent = "Snapshot saved.";
                refreshSnapshots();
            } catch (err) {
                if (snapshotMessage) snapshotMessage.textContent = err.message;
            }
        });
    }

    if (replayStart) {
        replayStart.addEventListener("click", async () => {
            const snapshotId = snapshotSelect.value;
            const speed = Number(document.getElementById("replay-speed").value || "200");
            const balance = Number(document.getElementById("replay-balance").value || "10000");
            if (!snapshotId) {
                if (replayMessage) replayMessage.textContent = "Select a snapshot first.";
                return;
            }
            try {
                await apiPost("/api/replay/start", {
                    snapshot_id: snapshotId,
                    speed,
                    starting_balance: balance
                });
                if (replayMessage) replayMessage.textContent = "Running...";
            } catch (err) {
                if (replayMessage) replayMessage.textContent = err.message;
            }
        });
    }

    if (replayStop) {
        replayStop.addEventListener("click", async () => {
            try {
                await apiPost("/api/replay/stop");
                if (replayMessage) replayMessage.textContent = "Stopping...";
            } catch (err) {
                if (replayMessage) replayMessage.textContent = err.message;
            }
        });
    }

    function renderSummary(summary) {
        if (!summaryTable) return;
        summaryTable.innerHTML = "";
        const row = document.createElement("tr");
        row.innerHTML = `
            <td>${summary.trades ?? 0}</td>
            <td>${summary.wins ?? 0}</td>
            <td>${summary.losses ?? 0}</td>
            <td>${formatNumber(summary.win_rate, 2)}%</td>
            <td>${formatNumber(summary.net_pnl, 2)}</td>
            <td>${formatNumber(summary.avg_win, 2)}</td>
            <td>${formatNumber(summary.avg_loss, 2)}</td>
            <td>${formatNumber(summary.balance_start, 2)}</td>
            <td>${formatNumber(summary.balance_end, 2)}</td>
        `;
        summaryTable.appendChild(row);
    }

    function renderTrades(trades) {
        if (!tradesTable) return;
        tradesTable.innerHTML = trades
            .map((trade) => {
                const hasPnl = trade.pnl != null;
                const pnlValue = hasPnl ? Number(trade.pnl) : null;
                const pnlClass = pnlValue != null && pnlValue >= 0 ? "pnl-pos" : "pnl-neg";
                return `
                <tr>
                    <td>${formatTime(trade.entry_time)}</td>
                    <td>${trade.symbol}</td>
                    <td>${trade.ticket}</td>
                    <td>${trade.side}</td>
                    <td>${formatNumber(trade.volume, 2)}</td>
                    <td>${formatNumber(trade.entry_price, 2)}</td>
                    <td>${formatNumber(trade.sl, 2)}</td>
                    <td>${formatNumber(trade.tp, 2)}</td>
                    <td>${formatTime(trade.exit_time)}</td>
                    <td>${formatNumber(trade.exit_price, 2)}</td>
                    <td class="${pnlClass}">${hasPnl ? formatNumber(trade.pnl, 2) : "--"}</td>
                    <td class="${pnlClass}">${hasPnl ? `${formatNumber(trade.pnl_pct, 2)}%` : "--"}</td>
                    <td>${trade.result || "OPEN"}</td>
                </tr>`;
            })
            .join("");
    }

    function renderStatus(status) {
        if (!status) return;
        if (replayMessage) replayMessage.textContent = status.message || "Idle";
        const progress = status.progress || {};
        const idx = progress.index ?? 0;
        const total = progress.total ?? 0;
        const pct = total ? Math.round((idx / total) * 100) : 0;
        if (replayProgress) {
            replayProgress.style.width = `${pct}%`;
        }
        if (replayStatus) {
            const openTrade = status.open_trade;
            let openText = "";
            if (openTrade) {
                openText = ` | Open: ${openTrade.side} ${openTrade.symbol} @ ${formatNumber(openTrade.entry_price, 2)}`;
            }
            replayStatus.textContent = `Bars: ${idx} / ${total} (${pct}%)` +
                (progress.current_time ? ` | ${formatTime(progress.current_time)}` : "") +
                openText;
        }
        renderSummary(status.summary || {});
        const trades = Array.isArray(status.trades) ? status.trades.slice() : [];
        const openTrade = status.open_trade;
        if (openTrade) {
            trades.push({
                ticket: openTrade.ticket,
                symbol: openTrade.symbol,
                side: openTrade.side,
                volume: openTrade.volume,
                entry_time: openTrade.entry_time,
                entry_price: openTrade.entry_price,
                sl: openTrade.sl,
                tp: openTrade.tp,
                exit_time: null,
                exit_price: null,
                pnl: null,
                pnl_pct: null,
                result: "OPEN"
            });
        }
        renderTrades(trades);
    }

    async function pollStatus() {
        try {
            const data = await apiGet("/api/replay/status");
            renderStatus(data.status || {});
        } catch (err) {
            if (replayMessage) replayMessage.textContent = err.message;
        }
    }

    refreshSnapshots();
    pollStatus();
    setInterval(pollStatus, 1000);
})();
