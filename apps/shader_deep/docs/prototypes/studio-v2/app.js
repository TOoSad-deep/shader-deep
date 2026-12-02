"use strict";

// 主路由与全局交互协调器（第二轮升级：半屏自适应收折 + 全局快捷键与 ? 帮助面板）
(function () {
  const { state, pendingRuns, currentRun, selectRun, subscribe, setView, toast } = window.SD;

  const studioEl = document.getElementById("view-studio");
  const canvasEl = document.getElementById("view-canvas");
  const benchEl = document.getElementById("view-bench");
  const labEl = document.getElementById("view-lab");
  const newRunDialog = document.getElementById("new-run-dialog");
  const artifactDialog = document.getElementById("artifact-dialog");
  const shortcutsDialog = document.getElementById("shortcuts-dialog");

  let labMounted = false;
  let canvasMounted = false;

  // 遵循 modern-web-guidance (light-dismiss-a-dialog)：不支持 closedby 的浏览器降级为点击外部关闭
  function installDialogLightDismissFallback(dialog) {
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) dialog.close();
    });
  }
  installDialogLightDismissFallback(newRunDialog);
  installDialogLightDismissFallback(artifactDialog);
  installDialogLightDismissFallback(shortcutsDialog);

  // Item 5: 900px–1120px 半屏开发视口自动收折左栏，最大化中间画布
  window.addEventListener("resize", () => {
    if (state.navUserToggled) return;
    const shouldCollapse = window.innerWidth <= 1120;
    if (state.navCollapsed !== shouldCollapse) {
      state.navCollapsed = shouldCollapse;
      if (state.view === "studio") window.SDSTUDIO.render();
    }
  });

  function syncTopbar() {
    document.querySelectorAll(".nav-tab[data-nav]").forEach((btn) => {
      if (btn.dataset.nav === state.view) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    const pendingCount = pendingRuns().length;
    const badge = document.getElementById("nav-pending-badge");
    badge.textContent = String(pendingCount);
    badge.hidden = pendingCount === 0;

    studioEl.hidden = state.view !== "studio";
    canvasEl.hidden = state.view !== "canvas";
    benchEl.hidden = state.view !== "bench";
    labEl.hidden = state.view !== "lab";

    if (state.view === "canvas") {
      if (!canvasMounted) {
        canvasMounted = true;
        window.SDCANVAS.init(canvasEl);
      }
      window.SDCANVAS.onShow();
    }

    if (state.view === "lab" && !labMounted) {
      labMounted = true;
      window.SDLAB.initDom(labEl);
    } else if (state.view !== "lab" && labMounted) {
      window.SDLAB.stopPlay();
    }
  }

  window.SDSTUDIO.init(studioEl);
  window.SDBENCH.init(benchEl);
  window.SDNEWRUN.init(newRunDialog);

  subscribe(() => {
    syncTopbar();
    if (state.view === "studio") window.SDSTUDIO.render();
    if (state.view === "bench") window.SDBENCH.render();
  });

  document.querySelectorAll("[data-nav]").forEach((btn) => {
    btn.addEventListener("click", () => setView(btn.dataset.nav));
  });
  document.getElementById("open-new-run").addEventListener("click", () => window.SDNEWRUN.open());
  document.getElementById("open-shortcuts").addEventListener("click", () => {
    try { document.getElementById("env-popover")?.hidePopover(); } catch {}
    shortcutsDialog.showModal();
  });
  document.getElementById("shortcuts-dialog-close").addEventListener("click", () => shortcutsDialog.close());

  document.getElementById("artifact-dialog-close").addEventListener("click", () => artifactDialog.close());
  document.getElementById("artifact-dialog-copy").addEventListener("click", async (e) => {
    const payload = e.currentTarget.dataset.copyPayload || "";
    try {
      await navigator.clipboard.writeText(payload);
      e.currentTarget.textContent = "已复制 ✓";
      toast("已复制到剪贴板");
    } catch {
      toast("浏览器拒绝自动复制，请手动全选");
    }
  });

  // Item 10: 全局键盘快捷键
  document.addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.target.closest("input, textarea, select, [contenteditable='true']")) return;
    if (newRunDialog.open || artifactDialog.open) return;

    if (e.key === "?") {
      e.preventDefault();
      try { document.getElementById("env-popover")?.hidePopover(); } catch {}
      if (shortcutsDialog.open) shortcutsDialog.close();
      else shortcutsDialog.showModal();
      return;
    }
    if (shortcutsDialog.open) return;

    const k = e.key.toLowerCase();
    if (k === "n") {
      e.preventDefault();
      window.SDNEWRUN.open();
      return;
    }
    if (state.view === "canvas" && (e.key === "Delete" || e.key === "Backspace")) {
      e.preventDefault();
      window.SDCANVAS.deleteSelected();
      return;
    }
    if (state.view === "lab") {
      if (["1", "2", "3", "4"].includes(e.key)) {
        const modes = ["single", "side", "wipe", "diff4"];
        const btn = labEl.querySelector(`[data-lab-cmp="${modes[Number(e.key) - 1]}"]`);
        if (btn) { e.preventDefault(); btn.click(); }
        return;
      }
      if (k === "b") {
        e.preventDefault();
        const order = ["grid", "dark", "black", "white"];
        const nextBg = order[(order.indexOf(state.labBg || "grid") + 1) % order.length];
        labEl.querySelector(`[data-lab-bg="${nextBg}"]`)?.click();
        return;
      }
    }
    if (state.view === "studio") {
      const insp = studioEl.querySelector("shader-inspector-v2");
      if (["1", "2", "3", "4"].includes(e.key) && insp) {
        const btn = insp.querySelector(`[data-mode="${Number(e.key) - 1}"]`);
        if (btn && !btn.disabled) { e.preventDefault(); btn.click(); }
        return;
      }
      if (k === "b" && insp) {
        e.preventDefault();
        const order = ["grid", "dark", "black", "white"];
        const nextBg = order[(order.indexOf(insp.bg || "grid") + 1) % order.length];
        insp.querySelector(`[data-bg="${nextBg}"]`)?.click();
        return;
      }
      if (k === "d") {
        e.preventDefault();
        const sizes = ["collapsed", "normal", "expanded"];
        state.drawerSize = sizes[(sizes.indexOf(state.drawerSize) + 1) % sizes.length];
        window.SDSTUDIO.render();
        return;
      }
      if (e.key === "[" || e.key === "]") {
        e.preventDefault();
        const run = currentRun();
        const stages = run.stages || [];
        const dir = e.key === "]" ? 1 : -1;
        const list = dir > 0 ? stages : [...stages].reverse();
        const target = list.find((s) => (dir > 0 ? s.index > state.cursor : s.index < state.cursor));
        if (target) { state.cursor = target.index; window.SDSTUDIO.render(); }
        return;
      }
      if ((k === "j" || k === "k") && state.reviewQueue) {
        e.preventDefault();
        const q = state.reviewQueue;
        const idx = q.runIds.indexOf(state.activeRunId);
        const nextId = q.runIds[idx + (k === "j" ? 1 : -1)];
        if (nextId) selectRun(nextId, true);
      }
    }
  });

  const params = new URLSearchParams(location.search);
  const initRun = params.get("run");
  if (initRun && window.SD.records.has(initRun)) {
    state.activeRunId = initRun;
    state.cursor = window.SD.records.get(initRun).defaultAt ?? 0;
  }
  const initView = params.get("view");
  if (["studio", "canvas", "bench", "lab"].includes(initView)) state.view = initView;

  syncTopbar();
  window.SDSTUDIO.render();
  window.SDBENCH.render();
})();
