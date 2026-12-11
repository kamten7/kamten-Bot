// 维护当前会话的工坊设置、运行状态和报告。
const labels = {
    waiting: "待派发", queued: "排队", running: "执行中", paused: "已暂停",
    done: "已归档", failed: "未完成", cancelled: "已取消",
    planned: "已规划", delegated: "已交给 worker", resumed: "已恢复",
    reviewed: "已复核", archived: "已归档", timeout: "超时", interrupted: "中断",
};
const origins = { manual: "手动", schedule: "时段", event: "事件" };
const settingsFlags = ["enabled", "paused", "scheduled", "events"];
const settingNumbers = ["start_hour", "end_hour", "cooldown", "daily_limit", "demo_seconds"];

export function bindWorkshop({ api, base, obtainThread, getThread, show, safely, textNode, available }) {
    const el = (id) => document.getElementById(id);
    const form = el("workshop-options");
    let initialized = null;
    let requested = null;
    let selectedRun = null;
    let eventRefresh = null;

    // 统一编码设置和触发请求，交由同源 API 执行。
    function json(body) {
        return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
    }

    // 只从当前真实会话构造路径。
    function endpoint(thread) {
        return base(thread) + "/workshop";
    }

    // 从已配置数据初始化表单，轮询时保留用户正在编辑的内容。
    function apply(options) {
        for (const key of settingsFlags) form.elements.namedItem(key).checked = options[key];
        for (const key of [...settingNumbers, "prompt", "policy"]) form.elements.namedItem(key).value = options[key];
    }

    // 读取有固定类型的用户设置。
    function values() {
        const result = Object.fromEntries(settingsFlags.map((key) => [key, form.elements.namedItem(key).checked]));
        for (const key of settingNumbers) result[key] = form.elements.namedItem(key).valueAsNumber;
        for (const key of ["prompt", "policy"]) result[key] = form.elements.namedItem(key).value;
        return result;
    }

    // 打开这一轮报告，按同会话记录一次已读。
    async function detail(thread, id) {
        selectedRun = id;
        const path = endpoint(thread) + "/runs/" + encodeURIComponent(id);
        const run = await api(path);
        if (getThread()?.id !== thread.id || selectedRun !== id) return;
        const report = el("workshop-report");
        const title = textNode("h3", "运行记录");
        const phases = run.trace.map((item) =>
            textNode("p", new Date(item.observed_at).toLocaleTimeString() + " · " + (labels[item.phase] || item.phase), "muted")
        );
        report.replaceChildren(title, ...phases);
        if (run.report) report.append(textNode("pre", run.report));
        if (run.buffered) report.append(textNode("p", "已合并 " + run.buffered + " 条前台发言记录。"));
        if (run.state === "done") {
            const download = textNode("a", "下载报告", "link");
            download.href = path + "/report";
            report.append(download);
        }
        if (run.finished_at && !run.read_at) {
            await api(path + "/read", { method: "POST" });
            await refresh();
        }
    }

    // 轮询持久进度，并提供对当前会话的取消和查看操作。
    async function refresh() {
        const thread = getThread();
        el("workshop-unavailable").hidden = available();
        form.hidden = !available();
        el("workshop-start").disabled = !available();
        el("workshop-social").hidden = !available() || !thread;
        if (!available()) return;
        if (!thread) {
            initialized = null;
            el("workshop-runs").replaceChildren();
            el("workshop-report").replaceChildren();
            return;
        }
        const snapshot = await api(endpoint(thread));
        if (getThread()?.id !== thread.id) return;
        if (initialized !== thread.id) {
            initialized = thread.id;
            selectedRun = null;
            el("workshop-report").replaceChildren();
            el("workshop-fixture-result").textContent = "";
            apply(snapshot.settings);
        }
        el("workshop-unread").textContent = snapshot.unread ? "未读报告 " + snapshot.unread : "";
        el("workshop-runs").replaceChildren(...snapshot.runs.map((item) => {
            const card = document.createElement("section");
            card.className = "memory-card";
            const phase = item.state === "queued" && item.task_state === "running" ? "running" : item.state;
            card.append(
                textNode("strong", origins[item.trigger] + " · " + labels[phase]),
                textNode("p", item.prompt)
            );
            const open = textNode("button", "查看记录", "link");
            open.type = "button";
            open.addEventListener("click", safely(() => detail(thread, item.id)));
            card.append(open);
            if (["waiting", "queued", "paused"].includes(item.state)) {
                const cancel = textNode("button", "取消运行", "link");
                cancel.type = "button";
                cancel.addEventListener("click", safely(async () => {
                    await api(endpoint(thread) + "/runs/" + encodeURIComponent(item.id) + "/cancel", { method: "POST" });
                    await refresh();
                }));
                card.append(cancel);
            }
            return card;
        }));
        if (eventRefresh) await eventRefresh(thread);
    }

    form.addEventListener("submit", safely(async (event) => {
        event.preventDefault();
        const options = values();
        const thread = await obtainThread();
        show("workshop");
        await api(endpoint(thread) + "/settings", json(options));
        await refresh();
    }));

    el("workshop-start").addEventListener("click", safely(async () => {
        const button = el("workshop-start");
        button.disabled = true;
        try {
            const thread = await obtainThread();
            show("workshop");
            const prompt = el("workshop-objective").value.trim() || null;
            if (requested?.thread !== thread.id || requested.prompt !== prompt) {
                requested = { thread: thread.id, prompt, key: crypto.randomUUID() };
            }
            await api(endpoint(thread) + "/runs", json({ key: requested.key, prompt }));
            requested = null;
            await refresh();
        } finally {
            button.disabled = false;
        }
    }));

    return { refresh, onEvents: (callback) => { eventRefresh = callback; } };
}
