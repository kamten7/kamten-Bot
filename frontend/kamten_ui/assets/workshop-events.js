// 显示仓库事件、离线回放和需要用户确认的模拟发布。
const labels = {
    github: "GitHub", github_demo: "GitHub 演示", qzone_demo: "QQ 空间模拟账号",
    draft: "待确认", ready: "待发布", sending: "发送中", failed: "发布失败",
    published: "已发布到模拟账号", cancelled: "已取消",
};

export function bindWorkshopEvents({ api, base, getThread, safely, textNode }) {
    const el = (id) => document.getElementById(id);
    let draftKey = null;

    // 向当前会话提交一次明确的写操作。
    async function write(thread, path, body) {
        return api(base(thread) + "/workshop/social" + path, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
    }

    // 创建与当前卡片绑定的按钮。
    function button(label, action) {
        const control = textNode("button", label, "link");
        control.type = "button";
        control.addEventListener("click", safely(action));
        return control;
    }

    // 轮询当前会话的数据，不跨会话显示回复。
    async function refresh(thread) {
        const data = await api(base(thread) + "/workshop/social");
        if (getThread()?.id !== thread.id) return;
        const repo = el("workshop-repository");
        const picked = repo.value;
        repo.replaceChildren(...data.allowed.map((name) => new Option(name, name)));
        if (data.allowed.includes(picked)) repo.value = picked;
        el("workshop-watch").disabled = !data.allowed.length;
        el("workshop-watch-info").textContent = data.allowed.length ? "" : "可以先重放固定演示事件。";
        el("workshop-watch-list").replaceChildren(...data.watches.map((watch) => {
            const row = document.createElement("div");
            row.className = "focus-row";
            row.append(
                textNode("span", watch.repo + (watch.error ? " · " + watch.error : "")),
                button("停止监控", async () => {
                    await write(thread, "/watch/remove", { repository: watch.repo });
                    await refresh(thread);
                })
            );
            return row;
        }));

        el("workshop-event-list").replaceChildren(...data.events.map((event) => {
            const card = document.createElement("section");
            card.className = "memory-card";
            card.append(
                textNode("strong", (event.read_at ? "" : "未读 · ") + labels[event.source]),
                textNode("p", event.summary),
                textNode("p", "事件 " + event.event_id + (event.run_id ? " · 已关联工坊运行" : ""), "muted")
            );
            if (!event.read_at) card.append(button("标为已读", async () => {
                const { source, target, event_id } = event;
                await write(thread, "/events/read", { source, target, event_id });
                await refresh(thread);
            }));
            return card;
        }));

        el("workshop-publications").replaceChildren(...data.publications.map((draft) => {
            const card = document.createElement("section");
            card.className = "memory-card";
            card.append(textNode("strong", labels[draft.state]), textNode("p", draft.body));
            if (draft.error) card.append(textNode("p", draft.error, "muted"));
            if (draft.receipt) card.append(textNode("p", "回执 " + draft.receipt, "muted"));
            const change = async (action) => {
                await write(thread, "/publications/" + encodeURIComponent(draft.id) + "/" + action);
                await refresh(thread);
            };
            if (draft.state === "draft") card.append(button("确认模拟发布", async () => {
                if (window.confirm("将预览正文发布到模拟 QQ 空间账号？")) await change("confirm");
            }));
            if (draft.state === "failed") card.append(button("重试模拟发布", async () => {
                if (window.confirm("以相同发布编号重试？")) await change("retry");
            }));
            if (["draft", "ready", "failed"].includes(draft.state)) {
                card.append(button("取消发布", () => change("cancel")));
            }
            return card;
        }));
    }

    el("workshop-watch").addEventListener("click", safely(async () => {
        const thread = getThread();
        const name = el("workshop-repository").value;
        if (!thread || !name) return;
        await write(thread, "/watch", { repository: name });
        await refresh(thread);
    }));

    for (const source of ["github", "qzone"]) {
        el("workshop-fixture-" + source).addEventListener("click", safely(async () => {
            const thread = getThread();
            if (!thread) throw Error("请先创建或选择对话。");
            const result = await write(thread, "/fixtures/" + source);
            el("workshop-fixture-result").textContent = result.inserted ? "收到一条事件。" : "同一事件已经登记。";
            await refresh(thread);
        }));
    }

    el("workshop-draft").addEventListener("submit", safely(async (event) => {
        event.preventDefault();
        const thread = getThread();
        if (!thread) throw Error("请先创建或选择对话。");
        const body = el("workshop-draft-body").value.trim();
        const fail = el("workshop-draft-fail").checked;
        if (draftKey?.thread !== thread.id || draftKey.body !== body || draftKey.fail !== fail) {
            draftKey = { thread: thread.id, body, fail, key: crypto.randomUUID() };
        }
        await write(thread, "/drafts", { key: draftKey.key, body, simulate_failure: fail });
        draftKey = null;
        el("workshop-draft-body").value = "";
        await refresh(thread);
    }));

    return { refresh };
}
