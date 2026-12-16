"use strict";

(() => {
  const live = window.SDLive;
  const byId = id => document.getElementById(id);
  const views = {studio: window.SDSTUDIO, canvas: window.SDCANVAS, bench: window.SDBENCH, lab: window.SDLAB};
  const mounted = new Set();
  let active = "";
  let online = null;
  let environment = null;

  function paintStatus() {
    const running = live.jobs.filter(job => ["running", "settling"].includes(job.status)).length;
    const gates = live.jobs.filter(job => ["gate_a", "gate_b"].includes(job.status)).length;
    byId("nav-pending-badge").textContent = String(gates);
    byId("nav-pending-badge").hidden = !gates;
    byId("env-jobs").textContent = running + " 个执行中 · " + gates + " 个等待人工处理";
    byId("env-origin").textContent = location.host;
    const indicator = byId("env-trigger");
    indicator.querySelector(".status-dot").classList.toggle("ok", online === true);
    indicator.querySelector(".env-trigger-text").textContent =
      online === false ? "服务未连接" : online === null ? "连接中" : "本地服务已连接";
    if (environment) {
      const config = environment.model;
      byId("env-model").textContent = config.ready
        ? config.group + " · " + config.model
        : "配置不完整，请检查启动环境的模型、地址与密钥";
      byId("env-tracing").textContent = environment.tracing ? "已开启" : "已关闭";
      byId("env-output").textContent = environment.output;
    }
  }

  function render() {
    const name = Object.hasOwn(views, live.view) ? live.view : "studio";
    const entering = name !== active;
    if (entering && active) views[active].onHide?.();
    if (entering && active === "lab") views.lab.stopPlay?.();
    active = name;
    document.querySelectorAll(".nav-tab[data-nav]").forEach(button => {
      if (button.dataset.nav === name) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view-panel").forEach(panel => { panel.hidden = panel.dataset.view !== name; });
    paintStatus();
    if (!mounted.has(name)) {
      mounted.add(name);
      views[name].init(byId("view-" + name));
    }
    if (entering) views[name].onShow?.();
    views[name].render?.();
  }

  async function poll() {
    try {
      if (!environment) environment = await live.get("/api/environment");
      await live.refresh();
      online = true;
      byId("connection-error").hidden = true;
    } catch (error) {
      online = false;
      byId("connection-error").textContent = "无法同步本地工作台 · " + error.message + "。正在重试。";
      byId("connection-error").hidden = false;
    } finally {
      paintStatus();
      window.setTimeout(poll, document.hidden ? 5000 : 1800);
    }
  }

  const shortcutDialog = byId("shortcuts-dialog");
  window.SDNEWRUN.init(byId("new-run-dialog"));
  window.addEventListener("studio:update", render);
  window.addEventListener("studio:sessionchange", () => { environment = null; });
  document.querySelectorAll("[data-nav]").forEach(button => {
    button.addEventListener("click", () => live.navigate(button.dataset.nav));
  });
  byId("open-new-run").addEventListener("click", live.openNewRun);
  byId("open-shortcuts").addEventListener("click", () => shortcutDialog.showModal());
  byId("shortcuts-dialog-close").addEventListener("click", () => shortcutDialog.close());
  document.addEventListener("keydown", event => {
    if (event.isComposing || event.metaKey || event.ctrlKey || event.altKey ||
        event.target.closest("input, textarea, select, [contenteditable=true]")) return;
    if (shortcutDialog.open && event.key === "?") { shortcutDialog.close(); return; }
    if (document.querySelector("dialog[open]")) return;
    if (event.key === "?") shortcutDialog.showModal();
    else if (event.key.toLowerCase() === "n") live.openNewRun();
    else if (active === "canvas" && ["Delete", "Backspace"].includes(event.key)) views.canvas.deleteSelected?.();
    else return;
    event.preventDefault();
  });

  render();
  poll();
})();
