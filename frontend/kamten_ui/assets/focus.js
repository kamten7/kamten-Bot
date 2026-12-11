// 聚焦操作始终携带当前会话和本次进入时的授权编号。
import { bindFrames } from "./frames.js";

const modeNames = { creative: "创作项目", browser: "浏览器演示", android: "Android 演示", camera: "相机与视频帧" };
const reasons = { exited: "手动退出", timeout: "空闲超时", switched: "切换模式" };
const demoLabels = { ready: "待标记", selected: "已标记", done: "已确认" };

// 绑定聚焦面板的会话状态和交互事件。
export function bindFocus({ api, base, obtainThread, getThread, show, safely, textNode }) {
    const el = (id) => document.getElementById(id);
    let current = null;
    let threadId = null;
    let projectId = null;
    let steps = [];
    let screenshotUrl = null;

    // 操作只能引用面板当前显示的会话和授权。
    function context() {
        const thread = getThread();
        if (!thread || thread.id !== threadId || !current?.token) throw Error("请先进入聚焦模式。");
        return { origin: base(thread) + "/focus", ticket: current.token };
    }

    // 将授权随请求发送，实际权限仍由后端复核。
    function action(path, options = {}) {
        const { origin, ticket } = context();
        return api(origin + path, { ...options, headers: { ...options.headers, "X-Kamten-Focus": ticket } });
    }

    // 将显式的状态变更编码为 JSON 请求。
    function json(value) {
        return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) };
    }

    // 快照被替换或隐藏时释放对象 URL。
    function releasePreview() {
        if (screenshotUrl) URL.revokeObjectURL(screenshotUrl);
        screenshotUrl = null;
        el("focus-screenshot").removeAttribute("src");
        el("focus-screenshot").hidden = true;
    }

    // 模式或会话换代后清空工作区域的临时状态。
    function draw(snapshot, id) {
        const changed = threadId !== id || current?.token !== snapshot?.token;
        current = snapshot;
        threadId = id;
        if (changed) {
            projectId = null;
            steps = [];
            releasePreview();
            media.stop();
            el("focus-demo-feedback").textContent = "";
            el("focus-projects").replaceChildren();
            el("focus-role").replaceChildren(new Option("无需参考图", ""));
            el("focus-creative-image").hidden = true;
            el("focus-creative-image").removeAttribute("src");
        }
        el("focus-status").textContent = snapshot?.mode
            ? modeNames[snapshot.mode] + " · 剩余 " + Math.ceil(snapshot.expires_in) + " 秒"
            : "未进入聚焦模式";
        el("focus-tool-list").textContent = snapshot?.tools?.length
            ? "聚焦工具：" + snapshot.tools.join("、") : "";
        el("focus-summary").textContent = snapshot?.summary?.length
            ? snapshot.summary.join(" · ")
            : snapshot?.previous
                ? reasons[snapshot.previous.reason] + " · " + (snapshot.previous.summary.join(" · ") || "无操作")
                : "";
        el("focus-exit").disabled = !snapshot?.token;
        el("focus-creative").hidden = snapshot?.mode !== "creative";
        el("focus-demo").hidden = !["browser", "android"].includes(snapshot?.mode);
        el("focus-camera").hidden = snapshot?.mode !== "camera";
        return changed;
    }

    // 按后端返回的控件树绘制可访问按钮和回放记录。
    function renderDemo(view) {
        steps = view.steps;
        el("focus-android-connect").hidden = !view.connectable || view.native;
        el("focus-demo-source").textContent = current.mode === "android"
            ? (view.native ? "本机 Android 模拟器" : "Android 离线演示") : "浏览器演示页面";
        el("focus-demo-state").textContent = demoLabels[view.state];
        el("focus-demo-controls").replaceChildren(...view.controls.map((control) => {
            const button = textNode("button", control.label, "primary");
            button.type = "button";
            button.disabled = !control.enabled;
            button.dataset.action = control.id;
            button.addEventListener("click", safely(async () => {
                renderDemo(await action("/demo/action", json({ action: control.id })));
                await refresh();
            }));
            return button;
        }));
        el("focus-demo-steps").textContent = steps.length ? JSON.stringify(steps, null, 2) : "";
    }

    // 读取选中的项目及其角色参考图。
    async function openProject(id) {
        const project = await action("/projects/" + encodeURIComponent(id));
        projectId = project.id;
        el("focus-title").value = project.title;
        el("focus-prompt").value = project.prompt;
        el("focus-role").replaceChildren(new Option("无需参考图", ""), ...project.assets.map(
            (item) => new Option(item.label, item.id)
        ));
        const image = el("focus-creative-image");
        image.hidden = !project.image_url;
        if (project.image_url) image.src = project.image_url;
        else image.removeAttribute("src");
    }

    // 更新当前会话的项目下拉选项。
    async function loadProjects() {
        const items = await action("/projects");
        const select = el("focus-projects");
        select.replaceChildren(new Option("选择项目", ""), ...items.map((item) => new Option(item.title, item.id)));
        select.value = projectId || "";
    }

    // 状态轮询只显示进度和超时，不重复执行动作。
    async function refresh() {
        const thread = getThread();
        if (!thread) { draw(null, null); return; }
        const snapshot = await api(base(thread) + "/focus");
        if (getThread()?.id !== thread.id) return;
        if (draw(snapshot, thread.id)) {
            if (snapshot.mode === "creative") await loadProjects();
            if (["browser", "android"].includes(snapshot.mode)) renderDemo(await action("/demo"));
        }
    }

    // 将操作异常交给工作台统一提示。
    function click(id, run) {
        el(id).addEventListener("click", safely(run));
    }

    click("focus-enter", async () => {
        const thread = await obtainThread();
        show("focus");
        const snapshot = await api(base(thread) + "/focus", json({ mode: el("focus-mode").value }));
        draw(snapshot, thread.id);
        if (snapshot.mode === "creative") await loadProjects();
        if (["browser", "android"].includes(snapshot.mode)) renderDemo(await action("/demo"));
    });

    click("focus-android-connect", async () => {
        renderDemo(await action("/demo/connect", { method: "POST" }));
        await refresh();
    });

    click("focus-exit", async () => {
        const { origin, ticket } = context();
        draw(await api(origin + "/exit", json({ token: ticket })), threadId);
    });

    click("focus-project-create", async () => {
        const project = await action("/projects", json({
            title: el("focus-title").value, prompt: el("focus-prompt").value,
        }));
        await openProject(project.id);
        await loadProjects();
    });
    el("focus-projects").addEventListener("change", safely(async () => {
        const id = el("focus-projects").value;
        if (id) await openProject(id);
    }));
    click("focus-extract", async () => {
        el("focus-prompt").value = (await action("/projects/prompt")).prompt;
    });
    click("focus-role-add", async () => {
        if (!projectId || !el("focus-role-file").files[0]) throw Error("请先选择项目和图片。");
        const form = new FormData();
        form.set("label", el("focus-role-name").value);
        form.set("image", el("focus-role-file").files[0]);
        const item = await action("/projects/" + projectId + "/assets", { method: "POST", body: form });
        await openProject(projectId);
        el("focus-role").value = item.id;
        el("focus-role-file").value = "";
    });
    click("focus-render", async () => {
        if (!projectId) throw Error("请先选择或新建创作项目。");
        const button = el("focus-render");
        button.disabled = true;
        try {
            const result = await action("/projects/" + projectId + "/render", json({
                prompt: el("focus-prompt").value, asset: el("focus-role").value || null,
            }));
            const image = el("focus-creative-image");
            image.src = result.url;
            image.hidden = false;
            await refresh();
        } finally { button.disabled = false; }
    });

    // 宏记录按浏览器会话、对话和演示模式保存。
    function macroKey() { return "kamten.focus.macro." + threadId + "." + current.mode; }

    click("focus-macro-save", async () => {
        if (!steps.length) throw Error("当前没有可保存的步骤。");
        sessionStorage.setItem(macroKey(), JSON.stringify(steps));
        el("focus-demo-feedback").textContent = "已保存 " + steps.length + " 个步骤";
    });
    click("focus-macro-play", async () => {
        const saved = sessionStorage.getItem(macroKey());
        if (!saved) throw Error("请先保存宏。");
        renderDemo(await action("/demo/replay", json({ steps: JSON.parse(saved) })));
        el("focus-demo-feedback").textContent = "回放与复核完成";
        await refresh();
    });
    click("focus-capture", async () => {
        const { origin, ticket } = context();
        const response = await fetch(origin + "/demo/screenshot", { headers: { "X-Kamten-Focus": ticket } });
        if (!response.ok) throw Error("演示快照不可用。");
        const blob = await response.blob();
        if (current?.token !== ticket) return;
        releasePreview();
        screenshotUrl = URL.createObjectURL(blob);
        el("focus-screenshot").src = screenshotUrl;
        el("focus-screenshot").hidden = false;
    });

    const media = bindFrames({ el, api, context, safely, json });
    return { refresh, hide: () => { releasePreview(); media.stop(); } };
}
