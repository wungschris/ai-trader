(() => {
    const el = id => document.getElementById("jev-" + id);
    const select = el("selection");
    const fmt = n => Number.isFinite(n) ? n.toFixed(2) : "\u2014";
    let data;
    let submitting = false;
    let submissionError = "";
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
            const response = await fetch("/api/demo-tests/" + crypto.randomUUID(), {
                method: "POST", headers: {"X-Dashboard-Action": "demo-test"}
            });
            if (!response.ok) throw Error((await response.json()).detail || "Request failed");
            data = await (await fetch("/api/jev", {cache:"no-store"})).json();
        } catch (error) {
            submissionError = error.message;
        } finally {
            submitting = false;
            renderTest();
        }
    });
    function render() {
        renderTest();
        const row = data.decisions.find(r => String(r.bar) === select.value) || data.decisions[0];
        el("status").textContent = data.status;
        el("rule").textContent = row ? row.side + " confirmed" : "Waiting for DEE2";
        const plan = row?.inputs.plan;
        el("levels").textContent = plan ? `Planned entry ${fmt(plan.entry)} / stop ${fmt(plan.sl)} / target ${fmt(plan.tp)}` : data.strategy_reason || "";
        el("score").textContent = Number.isFinite(row?.score) ? (row.score * 100).toFixed(1) + "%" : "\u2014";
        el("score-detail").textContent = Number.isFinite(row?.score) ? (row.score >= 0.5 ? "Passed the 50% threshold" : "Below the 50% threshold") : "";
        el("outcome").textContent = row ? row.state : "Waiting for a broker order";
        const broker = row?.result;
        el("result").textContent = [row?.reason, row?.ticket && "Order " + row.ticket,
            broker?.deal && `Deal ${broker.deal} at ${fmt(broker.price)} for ${broker.volume} lots`,
            Number.isFinite(row?.pnl) && "Realized A$" + fmt(row.pnl)].filter(Boolean).join(" / ");
        el("record").textContent = row ? JSON.stringify(row, null, 2) : "No strategy entry has qualified yet.";
        const r = data.research;
        el("comparison").textContent = `Jev selected ${r.jev.count} of ${r.dee2.count} measured DEE2 setups. Selected total ${fmt(r.jev_points)} points. Expected total for the same number drawn uniformly from all eligible setups: ${fmt(r.baseline_points)} points.`;
        el("opening").textContent = `Two-candle setups after the NY opening range: ${r.two.count}, mean ${fmt(r.two.mean_points)} points. Of these, ${r.opening.count} crossed the opening range, mean ${fmt(r.opening.mean_points)} points.`;
        el("measurements").textContent = r.latest.length ? JSON.stringify(r.latest, null, 2) : "Awaiting setups.";
    }
    async function refresh() {
        try {
            const response = await fetch("/api/jev", {cache:"no-store"});
            if (!response.ok) throw Error();
            data = await response.json();
            const previous = select.value;
            select.replaceChildren(new Option("Latest decision",""), ...data.decisions.map(r =>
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
