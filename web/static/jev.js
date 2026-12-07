(() => {
    const el = id => document.getElementById("jev-" + id);
    const select = el("selection");
    const fmt = n => Number.isFinite(n) ? n.toFixed(2) : "—";
    const pct = n => Number.isFinite(n) ? (n * 100).toFixed(1) + "%" : "—";
    let data;
    let previousPayload;
    let submitting = false;
    let submissionError = "";
    let replayBusy = false;
    let replayMessage = "";

    function dashboardPost(url, action, body) {
        return fetch(url, {
            method: "POST",
            headers: {"X-Dashboard-Action": action, "Content-Type": "application/json"},
            body: body ? JSON.stringify(body) : undefined
        });
    }

    function renderTest() {
        const test = data.dashboard_test;
        const busy = test && !["closed", "rejected", "skipped"].includes(test.state);
        el("test").disabled = submitting || Boolean(busy);
        const entry = test?.result && JSON.parse(test.result);
        const exits = test?.exit_details && JSON.parse(test.exit_details);
        const lastExit = Array.isArray(exits) && exits.at(-1);
        el("test-result").textContent = submissionError || [
            submitting && "Submitting request", test?.state, test?.reason,
            entry?.deal && ("Entry deal " + entry.deal + " at " + fmt(entry.price)),
            lastExit && ("Exit deal " + lastExit.ticket + " at " + fmt(lastExit.price)),
            Number.isFinite(test?.pnl) && ("Net A$" + fmt(test.pnl))
        ].filter(Boolean).join(" / ");
    }

    el("test").addEventListener("click", async () => {
        if (el("test").disabled) return;
        submitting = true;
        submissionError = "";
        renderTest();
        try {
            const response = await dashboardPost("/api/demo-tests/" + crypto.randomUUID(), "demo-test");
            if (!response.ok) throw Error((await response.json()).detail || "Request failed");
            data = await (await fetch("/api/jev", {cache: "no-store"})).json();
        } catch (error) {
            submissionError = error.message;
        } finally {
            submitting = false;
            renderTest();
        }
    });

    function renderModel() {
        const model = data.local_model;
        if (!model) {
            el("model-status").textContent = "Local model unavailable.";
            el("model-detail").textContent = "";
        } else if (!model.trained) {
            el("model-status").textContent = `Local model not trained yet: ${model.samples ?? 0} of ${model.min_samples} samples. Until then Jev scores alone.`;
            el("model-detail").textContent = JSON.stringify(model, null, 2);
        } else {
            el("model-status").textContent = `Local model trained on ${model.samples} samples (${pct(model.base_rate)} base hit rate). ` +
                `Cross-validated log loss ${fmt(model.cv_log_loss)}, accuracy ${pct(model.cv_accuracy)}; ` +
                `setups it would have selected hit ${pct(model.cv_selected_hit_rate)} (${model.cv_selected} selected). Trained ${new Date(model.trained_at).toLocaleString()}.`;
            el("model-detail").textContent = JSON.stringify(model.weights, null, 2);
        }
        const replay = data.replay || {};
        el("replay").disabled = replayBusy || Boolean(replay.running);
        el("retrain").disabled = replayBusy;
        const summary = replay.summary;
        const text = [replayMessage || replay.message,
            summary && `${summary.trades} trades, ${pct(summary.win_rate)} wins, net A$${fmt(summary.pnl)}, mean ${fmt(summary.mean_r)} R, drawdown A$${fmt(summary.max_drawdown)} over ${summary.days} sessions (${replay.entry_mode || "preset"} mode)`,
            replay.samples_added != null && `${replay.samples_added} new model samples`
        ].filter(Boolean).join(" / ");
        el("replay-status").textContent = text;
        el("replay-detail").textContent = summary ? JSON.stringify({summary, trades: replay.trades}, null, 2) : "No replay yet.";
    }

    el("replay").addEventListener("click", async () => {
        replayBusy = true;
        replayMessage = "Starting replay";
        renderModel();
        try {
            const response = await dashboardPost("/api/replay", "replay", {
                days: Number(el("replay-days").value) || 20,
                train: el("replay-train").checked
            });
            if (!response.ok) throw Error((await response.json()).detail || "Request failed");
            replayMessage = "";
        } catch (error) {
            replayMessage = error.message;
        } finally {
            replayBusy = false;
            previousPayload = null;
        }
    });

    el("retrain").addEventListener("click", async () => {
        replayBusy = true;
        renderModel();
        try {
            const response = await dashboardPost("/api/model/retrain", "model-retrain");
            if (!response.ok) throw Error((await response.json()).detail || "Request failed");
            replayMessage = "Local model retrained";
        } catch (error) {
            replayMessage = error.message;
        } finally {
            replayBusy = false;
            previousPayload = null;
        }
    });

    function render() {
        renderTest();
        const row = data.decisions.find(r => String(r.bar) === select.value) || data.decisions[0];
        el("status").textContent = data.status;
        el("rule").textContent = row ? `${row.side} armed${row.inputs?.entry_mode ? ` (${row.inputs.entry_mode})` : ""}` : "Waiting for a setup";
        const plan = row?.inputs?.plan;
        el("levels").textContent = plan
            ? `Planned entry ${fmt(plan.entry)} / stop ${fmt(plan.sl)} / target ${fmt(plan.tp)}${plan.reward_multiple != null ? ` / ${fmt(plan.reward_multiple)} R` : ""}${plan.lots != null ? ` / ${fmt(plan.lots)} lots` : ""}`
            : data.strategy_reason || "";
        el("score").textContent = Number.isFinite(row?.score) ? pct(row.score) : "—";
        const parts = [];
        if (Number.isFinite(row?.jev_score)) parts.push(`Jev ${pct(row.jev_score)}`);
        if (Number.isFinite(row?.local_score)) parts.push(`local ${pct(row.local_score)}`);
        if (row?.score_source) parts.push(`source ${row.score_source}`);
        parts.push(Number.isFinite(row?.score) ? (row.score >= 0.5 ? "passed the 50% threshold" : "below the 50% threshold") : "");
        el("score-detail").textContent = parts.filter(Boolean).join(" / ");
        el("outcome").textContent = row ? row.state : "Waiting for a broker order";
        const broker = row?.result;
        el("result").textContent = [row?.reason, row?.ticket && "Order " + row.ticket,
            broker?.deal && `Deal ${broker.deal} at ${fmt(broker.price)} for ${broker.volume} lots`,
            Number.isFinite(row?.pnl) && "Realized A$" + fmt(row.pnl)].filter(Boolean).join(" / ");
        el("record").textContent = row ? JSON.stringify(row, null, 2) : "No strategy entry has qualified yet.";
        const r = data.research;
        el("comparison").textContent = `Scores selected ${r.jev.count} of ${r.dee2.count} measured strategy setups. Selected total ${fmt(r.jev_points)} points. Expected total for the same number drawn uniformly from all eligible setups: ${fmt(r.baseline_points)} points.`;
        el("opening").textContent = `Two-candle setups after the NY opening range: ${r.two.count}, mean ${fmt(r.two.mean_points)} points. Of these, ${r.opening.count} crossed the opening range, mean ${fmt(r.opening.mean_points)} points.`;
        el("measurements").textContent = r.latest.length ? JSON.stringify(r.latest, null, 2) : "Awaiting setups.";
        renderModel();
    }

    async function refresh() {
        try {
            const response = await fetch("/api/jev", {cache: "no-store", signal: AbortSignal.timeout(4000)});
            if (!response.ok) throw Error();
            const payload = await response.text();
            if (payload === previousPayload) {
                el("status").textContent = data.status;
                return;
            }
            data = JSON.parse(payload);
            previousPayload = payload;
            const previous = select.value;
            select.replaceChildren(new Option("Latest decision", ""), ...data.decisions.map(r =>
                new Option(new Date(r.utc).toLocaleString() + " / " + r.side + " / " + r.state, String(r.bar))));
            select.value = previous;
            select.disabled = !data.decisions.length;
            render();
        } catch {
            el("status").textContent = "Broker status unavailable";
        } finally {
            setTimeout(refresh, 3000);
        }
    }

    select.addEventListener("change", render);
    refresh();
})();
