"use strict";

// 只在服务确认后更新任务目录。用户当前所选任务随页面地址保存。
(() => {
  const sessionMeta = document.querySelector('meta[name="shader-token"]');
  let jobs = [];
  let selectedId = new URL(location.href).searchParams.get("run") || "";
  let latestRequest = 0;
  const live = {
    get jobs() { return jobs; },
    get selectedId() { return selectedId; },
    get view() { return new URL(location.href).searchParams.get("view") || "studio"; },
    get: path => request(path),
    post: (path, body = {}) => request(path, body),
    select, navigate, refresh, toast,
    emit: () => window.dispatchEvent(new Event("studio:update")),
    openNewRun: () => window.SDNEWRUN.open(),
  };

  async function request(path, body) {
    const url = new URL(path, location.origin);
    if (url.origin !== location.origin) throw new Error("请使用本地工作台地址");
    const options = body === undefined ? {} : {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Shader-Token": sessionMeta.content},
      body: JSON.stringify(body),
    };
    const response = await fetch(url, { ...options, cache: "no-store", redirect: "error" });
    const data = await response.json();
    if (!response.ok) {
      if (body !== undefined && response.status === 403 && data.code === "stale_session") {
        await renewSession();
      }
      const error = new Error(data.error || ("本地服务返回 " + response.status));
      if (data.code === "stale_session" && sessionMeta.content !== options.headers?.["X-Shader-Token"]) {
        error.message = "工作台已重新连接。已保留你的输入，请核对后再次提交。";
      }
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function renewSession() {
    // 复用同源首页的令牌签发；用户核对表单后再提交，避免在另一服务实例自动派发。
    const response = await fetch("/", {cache: "no-store", redirect: "error"});
    if (!response.ok) return;
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const fresh = page.querySelector('meta[name="shader-token"]')?.content;
    if (fresh) {
      sessionMeta.content = fresh;
      window.dispatchEvent(new Event("studio:sessionchange"));
    }
  }

  async function refresh() {
    const serial = ++latestRequest;
    const records = await request("/api/jobs");
    if (serial !== latestRequest) return;
    if (!Array.isArray(records)) throw new Error("任务目录格式无效");
    jobs = records;
    if (!jobs.some(job => job.id === selectedId)) select(jobs[0]?.id || "", false);
    live.emit();
    return jobs;
  }

  function select(id, notify = true) {
    selectedId = String(id || "");
    const url = new URL(location.href);
    if (selectedId) url.searchParams.set("run", selectedId);
    else url.searchParams.delete("run");
    history.replaceState(null, "", url);
    if (notify) live.emit();
  }

  function navigate(view) {
    if (!["studio", "bench", "canvas", "lab"].includes(view)) return;
    const url = new URL(location.href);
    if (view === "studio") url.searchParams.delete("view");
    else url.searchParams.set("view", view);
    if (url.href !== location.href) history.pushState(null, "", url);
    live.emit();
  }

  function toast(message) {
    const note = document.createElement("div");
    note.className = "toast";
    note.textContent = String(message);
    document.getElementById("toast-region").append(note);
    window.setTimeout(() => note.remove(), 4500);
  }

  window.addEventListener("popstate", () => {
    selectedId = new URL(location.href).searchParams.get("run") || jobs[0]?.id || "";
    live.emit();
  });
  window.SDLive = live;
})();
