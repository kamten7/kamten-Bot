// 在用户点击后采集本地画面，撤销时停止轨道并释放文件预览。
export function bindFrames({ el, api, context, safely, json }) {
    const preview = el("focus-video-preview");
    const result = el("focus-frame-result");
    let stream = null;
    let permit = null;
    let version = 0;
    let busy = false;

    // 撤销指定采集授权，防止迟到请求撤销下一次授权。
    function revoke(ticket) {
        return api(ticket.origin + "/frames/consent", {
            ...json({ enabled: false, capture: ticket.capture }),
            headers: { "Content-Type": "application/json", "X-Kamten-Focus": ticket.ticket },
            keepalive: true,
        });
    }

    // 停止设备轨道，并清除用户选择的附件和分析结果。
    function stop() {
        version += 1;
        stream?.getTracks().forEach((track) => track.stop());
        stream = null;
        preview.srcObject = null;
        preview.hidden = true;
        el("focus-frame-capture").disabled = true;
        el("focus-frame-images").value = "";
        el("focus-frame-video").value = "";
        result.textContent = "";
        if (permit) void revoke(permit).catch(() => {});
        permit = null;
    }

    // 用当前聚焦编号申请新采集许可，防止页面切换时遗留授权。
    async function allow() {
        const turn = version;
        const ticket = context();
        const authorization = await api(ticket.origin + "/frames/consent", {
            ...json({ enabled: true }),
            headers: { "Content-Type": "application/json", "X-Kamten-Focus": ticket.ticket },
        });
        if (version !== turn) {
            void revoke({ ...ticket, capture: authorization.capture }).catch(() => {});
            throw Error("聚焦输入已撤销。");
        }
        permit = { ...ticket, capture: authorization.capture };
        return permit;
    }

    // 只提交用户主动选择的帧，回显前再次确认前端授权。
    async function upload(files, ticket) {
        if (permit !== ticket) throw Error("聚焦输入已撤销。");
        const form = new FormData();
        for (const file of files) form.append("images", file, "frame.jpg");
        const report = await api(ticket.origin + "/frames", {
            method: "POST", body: form,
            headers: { "X-Kamten-Focus": ticket.ticket, "X-Kamten-Capture": ticket.capture },
        });
        if (permit !== ticket) return;
        const sizes = report.frames.map((frame) => frame.width + "×" + frame.height).join("、");
        result.textContent = "已处理 " + report.frames.length + " 帧，有 " + report.distinct + " 帧内容不同 · " + sizes;
    }

    // 缩小视频画面并编码为 JPEG，限制上传体积。
    function frame(video) {
        if (!video.videoWidth) throw Error("视频还没有可读取的画面。");
        const canvas = document.createElement("canvas");
        const scale = Math.min(1, 960 / Math.max(video.videoWidth, video.videoHeight));
        canvas.width = Math.round(video.videoWidth * scale);
        canvas.height = Math.round(video.videoHeight * scale);
        canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
        return new Promise((accept, reject) => {
            canvas.toBlob((blob) => blob ? accept(blob) : reject(Error("读取画面失败。")), "image/jpeg", .82);
        });
    }

    // 使用媒体事件确认帧已就绪，读不到帧时返回提示。
    function ready(video, event, trigger) {
        return new Promise((accept, reject) => {
            function finish(success) {
                clearTimeout(timer);
                video.removeEventListener(event, loaded);
                video.removeEventListener("error", failed);
                if (success) accept();
                else reject(Error("浏览器无法解码或定位这段视频。"));
            }
            const loaded = () => finish(true);
            const failed = () => finish(false);
            const timer = setTimeout(failed, 6000);
            video.addEventListener(event, loaded, { once: true });
            video.addEventListener("error", failed, { once: true });
            trigger();
        });
    }

    // 序列化采集操作，避免多次点击同时占用设备。
    function click(id, handler) {
        el(id).addEventListener("click", safely(async () => {
            if (busy) return;
            busy = true;
            try { await handler(); }
            finally { busy = false; }
        }));
    }

    click("focus-camera-open", async () => {
        if (!navigator.mediaDevices?.getUserMedia) throw Error("这个浏览器无法读取相机，可改用测试视频。");
        stop();
        const turn = version;
        const input = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
        if (version !== turn) {
            input.getTracks().forEach((track) => track.stop());
            return;
        }
        stream = input;
        try {
            await allow();
            preview.srcObject = stream;
            preview.hidden = false;
            await preview.play();
            el("focus-frame-capture").disabled = false;
        } catch (error) {
            stop();
            throw error;
        }
    });

    click("focus-frame-capture", async () => {
        if (!stream || !permit) throw Error("请先授权并开启相机。");
        const ticket = permit;
        const files = [];
        for (let i = 0; i < 3; i++) {
            if (permit !== ticket) return;
            files.push(await frame(preview));
            if (i < 2) await new Promise((done) => setTimeout(done, 400));
        }
        await upload(files, ticket);
    });

    click("focus-frame-upload", async () => {
        const files = Array.from(el("focus-frame-images").files);
        if (files.length < 2 || files.length > 3 || files.some((file) => file.size > 8 * 1024 * 1024)) {
            throw Error("请选择两到三张测试图片，每张不超过 8 MB。");
        }
        await upload(files, await allow());
        el("focus-frame-images").value = "";
    });

    click("focus-video-upload", async () => {
        const file = el("focus-frame-video").files[0];
        if (!file) throw Error("请选择测试视频。");
        const ticket = await allow();
        const video = document.createElement("video");
        video.muted = true;
        video.preload = "auto";
        const url = URL.createObjectURL(file);
        try {
            await ready(video, "loadeddata", () => { video.src = url; });
            if (!Number.isFinite(video.duration) || video.duration <= 0) throw Error("视频时长无效。");
            const files = [await frame(video)];
            for (const fraction of [.35, .7]) {
                if (permit !== ticket) return;
                await ready(video, "seeked", () => { video.currentTime = video.duration * fraction; });
                files.push(await frame(video));
            }
            await upload(files, ticket);
        } finally {
            video.removeAttribute("src");
            video.load();
            URL.revokeObjectURL(url);
            el("focus-frame-video").value = "";
        }
    });

    el("focus-camera-stop").addEventListener("click", stop);
    window.addEventListener("pagehide", stop);
    return { stop };
}
