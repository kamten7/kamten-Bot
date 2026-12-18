"use strict";

import { bindFocus } from "./focus.js";
import { bindWorkshop } from "./workshop.js";
import { bindWorkshopEvents } from "./workshop-events.js";
import { bindDebug } from "./debug.js";

const $ = (id) => document.getElementById(id);
const labels = { chat: "新对话", memory: "记忆", create: "创作", tasks: "任务", focus: "聚焦", workshop: "工坊", debug: "调试", settings: "设置" };
// 调谐带上的台位顺序，用于把指针滑到当前页。
const stations = ["chat", "memory", "create", "tasks", "focus", "workshop", "debug", "settings"];
const state = { active: null, view: "chat", threads: [], config: null, files: [], busy: false,
    opening: null, retry: null, refs: new Map(), version: 0, loadedVersion: 0 };

async function readResponse(response) {
    // 代理在后端未启动时可能返回空正文或 HTML，统一转换为可操作的提示。
    let data;
    try {
        data = await response.json();
    } catch {
        throw new Error(response.ok
            ? "服务返回了不完整的响应，请稍后重试"
            : "后端服务暂不可用，请确认后端和数据库已启动后重试");
    }
    if (!response.ok) throw new Error(data?.error || "暂时无法完成操作");
    if (data === null || typeof data !== "object") {
        throw new Error("服务返回了无效的响应，请稍后重试");
    }
    return data;
}

async function api(path, options = {}) {
    // 修改类请求由本机网页发起，浏览器自动为上传表单设置边界。
    const response = await fetch(path, { ...options, headers: { "X-Kamten-Request": "1", ...options.headers } });
    return readResponse(response);
}

function base(thread = state.active) {
    return "/api/threads/" + encodeURIComponent(thread.id);
}

function textNode(tag, text, className) {
    const item = document.createElement(tag);
    item.textContent = text;
    if (className) item.className = className;
    return item;
}

function notice(message = "", error = false) {
    const item = $("notice");
    item.hidden = !message;
    item.textContent = message;
    item.classList.toggle("error", error);
}

function safely(action) {
    return async (event) => {
        try { await action(event); }
        catch (error) { notice(error.message, true); }
    };
}

// 窄屏只打开一个抽屉，关闭时同步按钮和遮罩状态。
function drawer(id, action, visible) {
    if (visible) {
        const other = id === "sidebar" ? "context" : "sidebar";
        const otherAction = id === "sidebar" ? "toggle-context" : "toggle-nav";
        $(other).classList.remove("open");
        $(otherAction).setAttribute("aria-expanded", "false");
    }
    $(id).classList.toggle("open", visible);
    $(action).setAttribute("aria-expanded", String(visible));
    $("drawer-backdrop").hidden = !document.querySelector(".log.open, .signal.open");
}

// 关闭抽屉时将焦点放回可见的入口，键盘和手机均可继续操作。
function closeDrawers(restoreFocus = false) {
    const contextOpen = $("context").classList.contains("open");
    const sidebarOpen = $("sidebar").classList.contains("open");
    drawer("sidebar", "toggle-nav", false);
    drawer("context", "toggle-context", false);
    if (restoreFocus) {
        const toggle = contextOpen ? $("toggle-context") : sidebarOpen ? $("toggle-nav") : null;
        if (toggle?.offsetWidth) toggle.focus();
    }
}

function title() {
    $("title").textContent = state.view === "chat" ? state.active?.title || labels.chat : labels[state.view];
}

function drawThreads() {
    $("threads").replaceChildren(...state.threads.map((thread) => {
        const item = textNode("button", thread.title, "thread");
        item.type = "button";
        item.title = thread.title;
        if (thread.id === state.active?.id) item.setAttribute("aria-current", "true");
        item.addEventListener("click", safely(async () => {
            drawer("sidebar", "toggle-nav", false);
            await openThread(thread);
        }));
        return item;
    }));
}

async function syncThreads() {
    state.threads = await api("/api/threads");
    drawThreads();
}

function drawEnergy(energy) {
    $("energy-label").textContent = "精力 · " + (energy?.label || "暂无对话");
    $("energy").value = energy?.percent || 0;
    // 信号表的格数跟随精力，低耗时只剩两三格。
    const level = Math.round((energy?.percent || 0) / 100 * 12);
    document.querySelectorAll(".meter i").forEach((bar, index) => {
        bar.classList.toggle("on", index < level);
    });
}

function drawReferences() {
    const notes = state.refs.get(state.active?.id) || [];
    $("references").replaceChildren(...(notes.length ? notes.map((note) => textNode("p", note, "memory-card"))
        : [textNode("p", "发送消息后，这里会显示本轮参考的记忆。", "muted")]));
}

function row(role, value, waiting = false) {
    const item = document.createElement("article");
    item.className = "message " + (role === "user" ? "user" : "assistant") + (waiting ? " waiting" : "");
    const body = document.createElement("div");
    body.className = "message-body";
    // 字幕式的说话人标签：用户固定为「你」，助手取当前角色名。
    const who = role === "user" ? "你" : (state.config?.name || "KAMTEN");
    body.append(textNode("div", who, "who"), textNode("div", value, "bubble"));
    item.append(body);
    return item;
}

function markReference(element, references) {
    // 回复落地后补一个入口，打开右侧的参考记忆抽屉。
    if (!references?.length || !element || element.querySelector(".reference-button")) return;
    const button = textNode("button", "参考记忆", "reference-button");
    button.type = "button";
    button.addEventListener("click", () => {
        drawer("context", "toggle-context", true);
        $("references").setAttribute("tabindex", "-1");
        $("references").focus({ preventScroll: true });
    });
    element.querySelector(".message-body").append(button);
}

class Typewriter {
    // 把网络分片平滑成打字机效果：待显示字符逐帧追加，避免一次跳出整段。
    constructor(node) {
        this.node = node;
        this.pending = "";
        this.frame = 0;
    }

    push(text) {
        if (!text) return;
        this.pending += text;
        if (!this.frame) this.frame = requestAnimationFrame(() => this.tick());
    }

    tick() {
        this.frame = 0;
        if (!this.pending) return;
        // 每帧最多追加两个字符，中文约一百二十字每秒，长回复也不会等太久。
        const step = Math.min(2, this.pending.length);
        this.node.textContent += this.pending.slice(0, step);
        this.pending = this.pending.slice(step);
        if (this.pending) this.frame = requestAnimationFrame(() => this.tick());
    }

    finish(text) {
        // 用最终文本收尾，网络分片和动画进度不一致时以服务端结果为准。
        if (this.frame) cancelAnimationFrame(this.frame);
        this.frame = 0;
        this.pending = "";
        if (text !== undefined) this.node.textContent = text;
    }
}

async function streamReply(path, form, onDelta, signal) {
    // fetch 读事件流：EventSource 只支持 GET，而这里要带表单和图片。
    const response = await fetch(path, {
        method: "POST", body: form, signal,
        headers: { "X-Kamten-Request": "1", Accept: "text/event-stream" },
    });
    if (!response.ok) return readResponse(response);
    // 服务端没有启用流式时仍返回一次性 JSON，直接沿用原来的处理方式。
    const type = response.headers.get("content-type") || "";
    if (!type.includes("text/event-stream")) return readResponse(response);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let name = "message";
    let data = [];
    let result = null;
    const dispatch = () => {
        // 一帧以空行结束，data 可能分多行，这里按行拼接后再解析。
        if (!data.length) { name = "message"; return; }
        const payload = JSON.parse(data.join("\n"));
        data = [];
        const current = name;
        name = "message";
        if (current === "delta") onDelta(payload.text);
        else if (current === "done") result = payload;
        else if (current === "error") throw new Error(payload.error || "回复没有完成");
    };
    for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf("\n")) >= 0) {
            const line = buffer.slice(0, index).replace(/\r$/, "");
            buffer = buffer.slice(index + 1);
            if (!line) { dispatch(); continue; }
            if (line.startsWith(":")) continue;
            if (line.startsWith("event:")) name = line.slice(6).trim();
            else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
        }
    }
    if (!result) throw new Error("回复没有完成，请重试");
    return result;
}

function drawMessages(messages) {
    $("welcome").hidden = messages.length > 0;
    const rows = messages.map((message) => {
        const item = row(message.role, message.text);
        item.dataset.messageId = message.id;
        return item;
    });
    const references = state.refs.get(state.active?.id) || [];
    if (rows.length && messages.at(-1).role === "assistant") markReference(rows.at(-1), references);
    $("messages").replaceChildren(...rows);
    $("timeline").scrollTop = $("timeline").scrollHeight;
}

function show(view) {
    if (state.view === "focus" && view !== "focus") focusUI.hide();
    state.view = view;
    notice();
    document.body.classList.toggle("debug-mode", view === "debug");
    Object.keys(labels).forEach((key) => { $(key + "-view").hidden = key !== view; });
    document.querySelectorAll("[data-view]").forEach((nav) => {
        if (nav.dataset.view === view) nav.setAttribute("aria-current", "page");
        else nav.removeAttribute("aria-current");
    });
    // 指针滑到当前台位，位置取每格的中心。
    const needle = $("needle");
    const index = stations.indexOf(view);
    if (needle && index >= 0) needle.style.left = ((index + 0.5) / stations.length * 100) + "%";
    closeDrawers();
    title();
}

// 仅把当前会话版本对应的历史写入页面，避免迟到的请求覆盖新会话。
async function loadThread(thread, version) {
    const snapshot = await api(base(thread));
    if (version !== state.version) return;
    state.active = snapshot.thread;
    title();
    drawMessages(snapshot.messages);
    drawEnergy(snapshot.energy);
    state.loadedVersion = version;
}

// 切换会话时清空旧画面，并按新的版本读取历史。
async function openThread(thread) {
    state.active = thread;
    $("task-notice").hidden = true;
    selectedTask = null;
    $("task-detail").replaceChildren();
    const version = ++state.version;
    localStorage.setItem("kamten-thread", thread.id);
    show("chat");
    drawThreads();
    drawReferences();
    drawMessages([]);
    drawEnergy();
    await loadThread(thread, version);
    if (version !== state.version) return;
    await refreshNotices();
}

// 显式新建和首次发送共用正在进行的创建请求。
function createThread() {
    if (!state.opening) {
        state.opening = api("/api/threads", { method: "POST" }).then(async (thread) => {
            await openThread(thread);
            await syncThreads();
            return thread;
        }).finally(() => { state.opening = null; });
    }
    return state.opening;
}

// 如果用户已经发起新建请求，后续发送应使用该请求创建的会话。
async function obtainThread() {
    return state.opening || state.active || createThread();
}

function drawFiles() {
    $("attachments").replaceChildren(...state.files.map((file, index) => {
        const chip = document.createElement("div");
        chip.className = "attachment-chip";
        const remove = textNode("button", "×");
        remove.type = "button";
        remove.setAttribute("aria-label", "移除 " + file.name);
        remove.addEventListener("click", () => {
            state.files.splice(index, 1);
            drawFiles();
        });
        chip.append(textNode("span", file.name), remove);
        return chip;
    }));
}

function resizeInput() {
    const field = $("chat-input");
    // 依据实际换行后的高度展开，长中文输入也不会被裁掉。
    field.style.height = "auto";
    field.style.height = field.scrollHeight + "px";
}

// 发送期间允许切换会话，已确认的回复与后续列表同步分别处理。
async function sendMessage(event) {
    event.preventDefault();
    if (state.busy) return;
    const field = $("chat-input");
    const text = field.value.trim();
    if (!text && !state.files.length) return;
    const submitted = state.files.slice();
    // 提交后立刻清空输入框：消息已经发出，不该在等待回复时还留在框里。
    if (field.value.trim() === text) field.value = "";
    resizeInput();
    state.busy = true;
    $("send").disabled = true;
    notice();
    let preview;
    let waiting;
    let typing = null;
    let confirmed = false;
    try {
        const thread = await obtainThread();
        const version = state.version;
        const form = new FormData();
        form.set("text", text);
        const previous = state.retry;
        const same = previous?.thread === thread.id && previous.text === text &&
            previous.files.length === submitted.length && previous.files.every((file, index) => file === submitted[index]);
        if (!same) state.retry = { thread: thread.id, text, files: submitted, key: crypto.randomUUID() };
        form.set("request_key", state.retry.key);
        submitted.forEach((file) => form.append("images", file));
        preview = row("user", text || submitted.map((file) => file.name).join("、"));
        waiting = row("assistant", "", true);
        const bubble = waiting.querySelector(".bubble");
        bubble.classList.add("streaming");
        typing = new Typewriter(bubble);
        const scroll = () => {
            if (state.active?.id === thread.id && waiting.isConnected) {
                $("timeline").scrollTop = $("timeline").scrollHeight;
            }
        };
        if (state.active?.id === thread.id) {
            $("welcome").hidden = true;
            $("messages").append(preview, waiting);
        }
        scroll();
        // 回复最多等两分钟；超时就恢复输入框，避免一直卡在「正在回复」。
        const result = await streamReply(base(thread) + "/messages/stream", form,
            (chunk) => {
                waiting.classList.remove("waiting");
                typing.push(chunk);
                scroll();
            },
            AbortSignal.timeout(120000));
        confirmed = true;
        state.retry = null;
        state.refs.set(thread.id, result.references);
        typing.finish(result.reply.text);
        state.files = state.files.filter((file) => !submitted.includes(file));
        drawFiles();
        resizeInput();
        if (state.active?.id === thread.id) {
            // 切回会话时原有节点可能已被历史刷新替换，待回复结束后重新读取完整历史。
            const reload = version !== state.version || state.loadedVersion !== state.version
                || !waiting.isConnected;
            const historyVersion = reload ? ++state.version : state.version;
            state.active = result.thread;
            title();
            drawReferences();
            drawEnergy(result.energy);
            const currentRows = Array.from($("messages").children);
            const alreadyLoaded = currentRows.some((item) => item.dataset.messageId === result.reply.id);
            // 等待期间切换过会话时，重新加载的记录可能已包含这一轮。
            if (alreadyLoaded) {
                waiting.remove();
                preview.remove();
                markReference(currentRows.find((item) => item.dataset.messageId === result.reply.id), result.references);
            } else {
                // 直接复用正在打字的这一行，避免先整段消失再重新出现。
                waiting.classList.remove("waiting");
                bubble.classList.remove("streaming");
                waiting.dataset.messageId = result.reply.id;
                markReference(waiting, result.references);
                if (!preview.isConnected || !waiting.isConnected) {
                    $("messages").append(preview, waiting);
                }
                $("welcome").hidden = true;
            }
            scroll();
            if (reload) await loadThread(thread, historyVersion);
        } else {
            // 已经切到别的会话，丢弃这一行并停止打字动画。
            preview.remove();
            waiting.remove();
        }
        await syncThreads();
    } catch (error) {
        if (confirmed) {
            // 服务端已经确认本轮完成，列表或历史读取失败时保留消息和已清空的输入。
            notice("回复已保存，但会话同步失败，请稍后重新打开会话。", true);
            return;
        }
        typing?.finish("");
        preview?.remove();
        waiting?.remove();
        $("welcome").hidden = Boolean($("messages").childElementCount);
        // 发送失败时把原文放回输入框，方便直接重试；用户已经输入新内容就不覆盖。
        if (!field.value.trim() && text) {
            field.value = text;
            resizeInput();
        }
        const reason = error.name === "TimeoutError" ? "等太久了，先停一下。要重发吗？" : error.message;
        notice(reason, true);
    } finally {
        state.busy = false;
        $("send").disabled = false;
        if (state.view === "chat") field.focus();
    }
}

async function refreshMemory(query = "") {
    const area = $("memory-list");
    if (!state.config?.persistent) {
        area.replaceChildren(textNode("p", "使用本地存储配置启动后，可在这里管理记忆。", "muted"));
        $("note-input").disabled = true;
        $("note-form").querySelector("button").disabled = true;
        return;
    }
    if (!state.active) {
        area.replaceChildren(textNode("p", "先开始一段对话，或添加一条笔记。", "muted"));
        return;
    }
    const thread = state.active;
    const values = await api(base(thread) + "/memory?q=" + encodeURIComponent(query));
    if (state.active?.id !== thread.id || state.view !== "memory") return;
    area.replaceChildren(...(values.length ? values.map((item) => {
        const record = document.createElement("article");
        record.className = "record";
        record.append(textNode("header", item.kind === "note" ? "笔记" : "日记"), textNode("div", item.content));
        return record;
    }) : [textNode("p", query ? "没有匹配的记忆。" : "这个会话还没有记忆。", "muted")]));
}

const taskLabels = {queued:"排队", running:"执行中", done:"已完成", failed:"失败",
    timeout:"超时", cancelled:"已取消", interrupted:"已中断"};
let tasksLoading = false;
let selectedTask = null;
let nextNotice = null;

function taskStatus(value) {
    return taskLabels[value] || value;
}

async function refreshNotices() {
    if (!state.active || !state.config?.tasks) return;
    const thread = state.active;
    const entries = await api(base(thread) + "/task-notices");
    if (state.active?.id !== thread.id) return;
    nextNotice = entries[0] || null;
    const button = $("task-notice");
    button.hidden = !nextNotice;
    if (nextNotice) button.textContent = entries.length + " 条任务结果";
}

async function showTask(thread, id) {
    // 及时切换会话时仅把请求结果显示在其所属页面。
    const result = await api(base(thread) + "/tasks/" + encodeURIComponent(id));
    if (state.active?.id !== thread.id || state.view !== "tasks" || selectedTask !== id) return;
    const panel = document.createElement("article");
    panel.className = "record";
    panel.append(textNode("header", taskStatus(result.state) + " · " + result.id));
    if (result.result) {
        panel.append(textNode("div", result.result));
        const download = textNode("button", "下载文本报告", "link");
        download.addEventListener("click", () => {
            const url = URL.createObjectURL(new Blob([result.result], {type:"text/plain;charset=utf-8"}));
            const link = document.createElement("a");
            link.href = url;
            link.download = "kamten-task-" + result.id + ".txt";
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 500);
        });
        panel.append(download);
    }
    const trace = document.createElement("details");
    trace.append(textNode("summary", "状态记录"), ...result.events.map((event) =>
        textNode("p", new Date(event.created_at).toLocaleTimeString() + " · " + taskStatus(event.state))));
    panel.append(trace);
    $("task-detail").replaceChildren(panel);
    if (!["queued","running"].includes(result.state)) {
        await api(base(thread) + "/task-notices/" + id + "/ack",{method:"POST"});
        await refreshNotices();
    }
}

async function refreshTasks() {
    const list = $("task-list");
    $("task-submit").disabled = !state.config?.tasks;
    if (!state.config?.tasks || !state.active) {
        list.replaceChildren(textNode("p", state.config?.tasks ? "这个会话还没有任务。" : "使用本地数据库配置启动后可提交后台任务。", "muted"));
        return;
    }
    if (tasksLoading) return;
    tasksLoading = true;
    const thread = state.active;
    try {
        const tasks = await api(base(thread) + "/tasks");
        if (state.active?.id !== thread.id || state.view !== "tasks") return;
        list.replaceChildren(...(tasks.length ? tasks.map((task) => {
            const row = document.createElement("article");
            row.className = "record";
            const open = textNode("button", taskStatus(task.state) + " · " + task.prompt.slice(0,55), "link");
            open.addEventListener("click", safely(async () => {
                selectedTask = task.id;
                await showTask(thread, task.id);
            }));
            row.append(open);
            if (task.state === "queued" || task.state === "running") {
                const cancel = textNode("button", "取消任务", "link task-cancel");
                cancel.addEventListener("click", safely(async () => {
                    await api(base(thread) + "/tasks/" + task.id + "/cancel", {method:"POST"});
                    await refreshTasks();
                }));
                row.append(cancel);
            }
            return row;
        }) : [textNode("p", "这个会话还没有任务。", "muted")]));
        if (selectedTask) await showTask(thread, selectedTask);
    } finally { tasksLoading = false; }
}

async function submitTask(event) {
    event.preventDefault();
    $("task-submit").disabled = true;
    try {
        const thread = await obtainThread();
        show("tasks");
        const form = new URLSearchParams({text:$("task-input").value,request_key:crypto.randomUUID()});
        if ($("task-demo").checked) form.set("demo_seconds","8");
        const task = await api(base(thread) + "/tasks", {method:"POST",body:form});
        selectedTask = task.id;
        $("task-input").value = "";
        notice("任务已排队。你可以继续聊天。");
        await refreshTasks();
    } finally { $("task-submit").disabled = false; }
}

async function navigate(view) {
    show(view);
    if (view === "memory") await refreshMemory();
    if (view === "tasks") await refreshTasks();
    if (view === "focus") await focusUI.refresh();
    if (view === "workshop") await workshopUI.refresh();
    if (view === "debug") await debugUI.refresh();
}

function bind() {
    $("toggle-nav").addEventListener("click", () => drawer("sidebar", "toggle-nav", !$("sidebar").classList.contains("open")));
    $("toggle-context").addEventListener("click", () => drawer("context", "toggle-context", !$("context").classList.contains("open")));
    $("drawer-backdrop").addEventListener("click", () => closeDrawers(true));
    document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") closeDrawers(true);
    });
    for (const width of [760, 1100]) {
        matchMedia(`(max-width: ${width}px)`).addEventListener("change", () => closeDrawers());
    }
    window.addEventListener("resize", resizeInput);
    $("open-memory").addEventListener("click", safely(async () => {
        drawer("context", "toggle-context", false);
        await navigate("memory");
    }));
    $("new-thread").addEventListener("click", safely(async () => {
        $("new-thread").disabled = true;
        try {
            await createThread();
            if (!state.busy) {
                $("chat-input").value = "";
                state.files = [];
                drawFiles();
                resizeInput();
            }
            $("chat-input").focus();
        } finally { $("new-thread").disabled = false; }
    }));
    document.querySelectorAll("[data-view]").forEach((nav) => nav.addEventListener("click", safely(() => navigate(nav.dataset.view))));
    $("chat-form").addEventListener("submit", sendMessage);
    $("task-form").addEventListener("submit", safely(submitTask));
    $("task-notice").addEventListener("click", safely(async () => {
        if (!state.active || !nextNotice) return;
        selectedTask = nextNotice.id;
        await navigate("tasks");
    }));
    setInterval(() => {
        if (state.view === "tasks") safely(refreshTasks)();
        if (state.view === "focus") safely(focusUI.refresh)();
        if (state.view === "workshop") safely(workshopUI.refresh)();
        safely(refreshNotices)();
    }, 2000);
    $("chat-input").addEventListener("input", resizeInput);
    $("chat-input").addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
            event.preventDefault();
            $("chat-form").requestSubmit();
        }
    });
    $("image-input").addEventListener("change", () => {
        const files = Array.from($("image-input").files);
        $("image-input").value = "";
        if (state.files.length + files.length > 3 || files.some((file) => file.size > 8 * 1024 * 1024)) {
            notice("每轮最多 3 张图片，每张不超过 8 MB。", true);
            return;
        }
        state.files.push(...files);
        drawFiles();
        notice();
    });
    $("memory-search").addEventListener("submit", safely(async (event) => {
        event.preventDefault();
        await refreshMemory($("memory-query").value);
    }));
    $("note-form").addEventListener("submit", safely(async (event) => {
        event.preventDefault();
        const origin = state.view;
        const thread = await obtainThread();
        if (state.view === "chat" && origin === "memory") show("memory");
        const form = new URLSearchParams({ text: $("note-input").value });
        await api(base(thread) + "/memory", { method: "POST", body: form });
        $("note-input").value = "";
        notice("笔记已保存。");
        await refreshMemory();
    }));
    $("create-form").addEventListener("submit", safely(async (event) => {
        event.preventDefault();
        $("create-button").disabled = true;
        $("create-output").replaceChildren();
        try {
            const thread = await obtainThread();
            show("create");
            notice("正在生成图片…");
            const form = new FormData();
            form.set("text", $("create-input").value);
            if ($("reference-file").files[0]) form.set("reference", $("reference-file").files[0]);
            const result = await api(base(thread) + "/images", { method: "POST", body: form });
            const image = document.createElement("img");
            image.src = result.url;
            image.alt = "创作结果";
            const link = textNode("a", "保存图片");
            link.href = result.url;
            link.download = "kamten.jpg";
            $("create-output").replaceChildren(image, link);
            notice();
        } finally { $("create-button").disabled = false; }
    }));
}

async function start() {
    bind();
    state.config = await api("/api/state");
    $("greeting").textContent = "你好，我是 " + state.config.name + "。";
    $("model-state").lastElementChild.textContent = state.config.offline ? "离线模型" : "在线模型已配置";
    $("model-state").classList.toggle("offline", state.config.offline);
    $("sidebar-state").textContent = state.config.persistent ? "本地持久化已启用" : "本地临时会话";
    $("create-mode").textContent = state.config.offlineImages ? "离线预览" : "图像服务已配置";
    $("settings-list").replaceChildren(...[
        ["角色", state.config.name],
        ["聊天模型", state.config.offline ? "离线模型" : "在线模型已配置"],
        ["会话与记忆", state.config.persistent ? "本地数据库持久化" : "仅保存于当前进程"],
        ["图像创作", state.config.offlineImages ? "离线预览" : "图像服务已配置"],
    ].map(([label, value]) => {
        const item = document.createElement("div");
        item.className = "setting";
        item.append(textNode("strong", label), textNode("span", value));
        return item;
    }));
    await syncThreads();
    const saved = state.threads.find((thread) => thread.id === localStorage.getItem("kamten-thread"));
    if (saved) await openThread(saved);
    // 允许用 #记忆 这样的地址直达台位，方便收藏和刷新后回到原处。
    const initial = location.hash.replace("#", "");
    if (initial && labels[initial]) await navigate(initial);
}
const focusUI = bindFocus({ api, base, obtainThread, getThread: () => state.active, show, safely, textNode });
const workshopUI = bindWorkshop({ api, base, obtainThread, getThread: () => state.active, show, safely, textNode, available: () => Boolean(state.config?.workshop) });
const workshopEvents = bindWorkshopEvents({ api, base, getThread: () => state.active, safely, textNode });
const debugUI = bindDebug({ api, getThread: () => state.active, safely, textNode });
workshopUI.onEvents(workshopEvents.refresh);
safely(start)();
