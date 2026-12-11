// 维护只读调试面板的轨迹、用量、任务和脱敏导出。
const phaseLabels = {
    turn: "轮次", round: "模型请求", model: "模型回复", tool: "工具",
    memory: "记忆召回", stop: "结束",
};
const statusLabels = {
    start: "开始", answered: "已回复", failed: "失败", request: "请求",
    ok: "成功", recalled: "已召回", running: "进行中",
};
const taskLabels = {
    queued: "排队", running: "执行中", done: "已完成", failed: "失败",
    timeout: "超时", cancelled: "已取消", interrupted: "已中断",
};

export function bindDebug({ api, getThread, safely, textNode }) {
    const el = (id) => document.getElementById(id);
    const state = { summary: null, threadId: null, detail: null, digest: "" };

    function time(value) {
        return value ? new Date(value).toLocaleString() : "";
    }

    function text(value) {
        return typeof value === "string" ? value : JSON.stringify(value);
    }

    // 把一条轨迹事件压缩成一行可读文本。
    function describe(event) {
        const detail = event.detail || {};
        if (event.phase === "round") {
            const tools = detail.tools?.length ? " · " + detail.tools.join("、") : "";
            return "第 " + detail.round + " 轮" + (detail.final ? "（最终回复）" : "") + tools;
        }
        if (event.phase === "model") {
            return "第 " + detail.round + " 轮 · " + (detail.duration_ms ?? "?") + " ms · 输入 "
                + (detail.prompt_tokens ?? "未提供") + " / 输出 " + (detail.completion_tokens ?? "未提供");
        }
        if (event.phase === "tool") {
            return "第 " + detail.round + " 轮 · " + detail.name + " · " + (detail.duration_ms ?? "?")
                + " ms · " + (detail.arguments || "无参数") + " · 结果 " + (detail.result_chars ?? 0) + " 字符";
        }
        if (event.phase === "memory") {
            return "召回 " + (detail.count ?? 0) + " 条";
        }
        if (event.phase === "turn") {
            return "渠道 " + text(detail.channel) + " · 输入 " + (detail.text_chars ?? 0) + " 字符";
        }
        if (event.phase === "stop") {
            return event.status === "answered"
                ? "回复 " + (detail.reply_chars ?? 0) + " 字符"
                : "失败类型 " + text(detail.kind || "");
        }
        return text(detail);
    }

    function eventRow(event) {
        const row = document.createElement("div");
        row.className = "debug-event";
        row.append(
            textNode("span", phaseLabels[event.phase] || event.phase, "debug-phase"),
            textNode("span", statusLabels[event.status] || event.status || "", "debug-status"),
            textNode("span", describe(event), "debug-detail"),
            textNode("time", time(event.created_at), "debug-time"),
        );
        return row;
    }

    // 汇总最近一轮的工具数和模型用量。
    function usage(turns) {
        let tools = 0;
        let prompt = 0;
        let completion = 0;
        for (const turn of turns) {
            for (const event of turn.events) {
                if (event.phase === "tool") tools += 1;
                if (event.phase === "model") {
                    prompt += Number(event.detail?.prompt_tokens) || 0;
                    completion += Number(event.detail?.completion_tokens) || 0;
                }
            }
        }
        return { tools, prompt, completion };
    }

    function stat(label, value) {
        const card = document.createElement("div");
        card.className = "debug-card";
        card.append(textNode("span", label, "muted"), textNode("strong", String(value)));
        return card;
    }

    function drawTurns(turns) {
        const list = el("debug-turns");
        if (!turns.length) {
            list.replaceChildren(textNode("p", "这个会话还没有轨迹。发送一条消息后刷新。", "muted"));
            return;
        }
        const items = turns.slice().reverse().map((turn, index) => {
            const box = document.createElement("details");
            box.className = "debug-turn";
            box.open = index === 0;
            const summary = document.createElement("summary");
            summary.append(
                textNode("strong", time(turn.started_at)),
                textNode("span", " · " + (statusLabels[turn.status] || turn.status), "muted"),
                textNode("span", " · " + turn.events.length + " 条事件", "muted"),
            );
            box.append(summary, ...turn.events.map(eventRow));
            const recall = turn.events
                .filter((event) => event.phase === "memory")
                .flatMap((event) => event.detail?.references || []);
            if (recall.length) {
                const details = document.createElement("details");
                details.append(
                    textNode("summary", "本轮记忆摘录"),
                    ...recall.map((item) => textNode("p", item, "memory-card")),
                );
                box.append(details);
            }
            return box;
        });
        list.replaceChildren(...items);
    }

    function drawRecords(target, items, render, empty) {
        target.replaceChildren(...(items.length ? items.map(render) : [textNode("p", empty, "muted")]));
    }

    function drawDetail(detail) {
        state.detail = detail;
        const turns = detail.turns || [];
        const counts = usage(turns);
        el("debug-summary").replaceChildren(
            stat("最近轮次", turns.length),
            stat("工具调用", counts.tools),
            stat("输入用量", counts.prompt || "未提供"),
            stat("输出用量", counts.completion || "未提供"),
        );
        el("debug-digest").textContent = state.digest ? "最近导出摘要 " + state.digest : "尚未导出。";
        el("debug-feedback-digest").value = state.digest;
        drawTurns(turns);
        drawRecords(el("debug-messages"), detail.messages || [], (message) => {
            const item = document.createElement("article");
            item.className = "record";
            item.append(
                textNode("header", message.role === "user" ? "用户" : "助手"),
                textNode("div", message.text),
            );
            return item;
        }, "这个会话还没有消息。");
        drawRecords(el("debug-tasks"), detail.tasks || [], (task) => {
            const item = document.createElement("article");
            item.className = "record";
            item.append(
                textNode("header", (taskLabels[task.state] || task.state) + " · " + task.id),
                textNode("div", task.prompt),
            );
            if (task.result) item.append(textNode("pre", task.result));
            return item;
        }, "这个会话还没有后台任务。");
        drawRecords(el("debug-memory"), detail.memory || [], (memory) => {
            const item = document.createElement("article");
            item.className = "record";
            item.append(
                textNode("header", memory.kind === "note" ? "笔记" : "日记"),
                textNode("div", memory.content),
            );
            return item;
        }, "这个会话还没有长期记忆。");
        drawRecords(el("debug-feedback"), detail.feedback || [], (note) => {
            const item = document.createElement("article");
            item.className = "record";
            item.append(
                textNode("header", note.digest.slice(0, 12) + "…"),
                textNode("div", note.note),
                textNode("p", time(note.created_at), "muted"),
            );
            return item;
        }, "还没有反馈标注。");
    }

    function drawThreads(summary) {
        const select = el("debug-thread");
        const previous = state.threadId || select.value || getThread?.()?.id;
        select.replaceChildren(...summary.threads.map((thread) => {
            const option = document.createElement("option");
            option.value = thread.id;
            option.textContent = thread.title || "新对话";
            return option;
        }));
        const available = summary.threads.map((thread) => thread.id);
        state.threadId = available.includes(previous) ? previous : available[0] || null;
        if (state.threadId) select.value = state.threadId;
        select.disabled = !available.length;
        el("debug-export").disabled = !state.threadId || !summary.export_enabled;
        el("debug-retention").textContent = summary.export_enabled
            ? "轨迹保留 " + summary.retention_days + " 天，可在导出后添加反馈标注。"
            : "本机已关闭轨迹导出，仍可查看面板。";
    }

    async function loadThread() {
        if (!state.threadId) {
            el("debug-turns").replaceChildren(textNode("p", "先创建一条浏览器会话。", "muted"));
            return;
        }
        const detail = await api("/api/debug/threads/" + encodeURIComponent(state.threadId));
        if (detail.thread.id !== state.threadId) return;
        drawDetail(detail);
    }

    async function refresh() {
        const summary = await api("/api/debug/summary");
        state.summary = summary;
        drawThreads(summary);
        await loadThread();
    }

    // 导出只在用户点击时生成，摘要用于追溯反馈样本。
    async function exportTrace() {
        if (!state.threadId) return;
        const sample = await api("/api/debug/threads/" + encodeURIComponent(state.threadId) + "/export");
        state.digest = sample.digest;
        const blob = new Blob([JSON.stringify(sample, null, 2)], { type: "application/json;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "kamten-trace-" + sample.digest.slice(0, 8) + ".json";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 500);
        el("debug-digest").textContent = "最近导出摘要 " + sample.digest;
        el("debug-feedback-digest").value = sample.digest;
        el("debug-feedback-note").focus();
    }

    async function submitFeedback(event) {
        event.preventDefault();
        if (!state.threadId) return;
        const digest = el("debug-feedback-digest").value.trim();
        const note = el("debug-feedback-note").value.trim();
        await api("/api/debug/feedback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ thread_id: state.threadId, digest, note }),
        });
        el("debug-feedback-note").value = "";
        await loadThread();
    }

    function bind() {
        el("debug-refresh").addEventListener("click", safely(refresh));
        el("debug-export").addEventListener("click", safely(exportTrace));
        el("debug-thread").addEventListener("change", safely(async () => {
            state.threadId = el("debug-thread").value;
            state.digest = "";
            await loadThread();
        }));
        el("debug-feedback-form").addEventListener("submit", safely(submitFeedback));
    }

    bind();
    return {
        // 打开调试视图时由主页面调用。
        refresh,
    };
}
