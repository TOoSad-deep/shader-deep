"use strict";

(() => {
  const labels = {
    running: "自主推进中",
    stopped: "自主推进已暂停",
    cancelled: "自主推进已取消",
  };

  function mount({host, getJob, post, refresh, isBusy}) {
    host.innerHTML = `
      <section class="panel results" aria-labelledby="autonomy-title">
        <div class="panel-heading"><h2 id="autonomy-title">工作流策略</h2></div>
        <p id="strict-adoption-status" class="hint" hidden>已启用严格采用。有差异、回归或缺证时，采用需填写理由。</p>
        <p id="autonomy-status" class="task-prompt" role="status" hidden></p>
        <button id="autonomy-action" class="btn xs secondary" type="button" hidden></button>
        <p id="autonomy-error" class="error" role="alert" hidden></p>
      </section>`;
    const strict = host.querySelector("#strict-adoption-status");
    const status = host.querySelector("#autonomy-status");
    const action = host.querySelector("#autonomy-action");
    const error = host.querySelector("#autonomy-error");
    let selected, sending = false, cancelling;

    function render(job) {
      const state = job?.details;
      host.hidden = job?.mode !== "workflow" || !(state?.strict_adoption || state?.autonomous);
      if (host.hidden) return;
      if (selected !== job.id) {
        selected = job.id;
        error.hidden = true;
      }
      strict.hidden = !state.strict_adoption;
      status.hidden = !state.autonomous;
      const running = state.autonomy_status === "running";
      const waiting = running && state.autonomy_run_id && cancelling === state.autonomy_run_id;
      const label = waiting ? "取消已请求，当前步骤结算后暂停" : labels[state.autonomy_status] || "已启用自主推进";
      status.textContent = state.autonomy_reason ? `${label}。${state.autonomy_reason}` : label;
      const command = running ? "cancel" : job.workflow?.autonomy_can_continue && !isBusy(job) ? "run" : "";
      action.hidden = !state.autonomous || !command || !Number.isSafeInteger(state.revision);
      action.disabled = sending || Boolean(waiting);
      action.textContent = running ? "取消自主推进" : "继续自主推进";
      action.dataset.command = command;
    }

    action.onclick = async () => {
      const job = getJob();
      if (!job || job.id !== selected || action.hidden || action.disabled) return;
      const command = action.dataset.command;
      sending = true;
      error.hidden = true;
      render(job);
      try {
        await post(`/api/autonomy/${encodeURIComponent(job.id)}/${command}`, {expected_revision:job.details.revision});
        if (command === "cancel") cancelling = job.details.autonomy_run_id;
        await refresh();
      } catch (failure) {
        if (getJob()?.id === job.id) {
          error.textContent = failure.message;
          error.hidden = false;
        }
      } finally {
        sending = false;
        render(getJob());
      }
    };

    return {render};
  }

  window.SDAUTONOMY = {mount};
})();
