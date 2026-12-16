"use strict";

(() => {
  const relationships = {
    same_implementation: "同一种画法",
    different_implementation: "另一种画法",
    unconfirmed: "待人工确认",
  };
  const versions = {
    parameter_version: "新参数版本",
    implementation_revision: "同一画法的代码修订",
    same_version: "既有版本的再次验证",
    new_implementation: "新画法",
  };

  function element(tag, text, className) {
    const item = document.createElement(tag);
    if (text) item.textContent = text;
    if (className) item.className = className;
    return item;
  }

  function field(text, input) {
    const label = element("label", text);
    label.append(input);
    return label;
  }

  function picker(title, allowUnconfirmed) {
    const select = element("select");
    const placeholder = new Option(title, "");
    placeholder.disabled = true;
    select.add(placeholder);
    for (const [value, label] of Object.entries(relationships)) {
      if (allowUnconfirmed || value !== "unconfirmed") select.add(new Option(label, value));
    }
    select.value = "";
    select.required = true;
    return select;
  }

  function note(rows) {
    const text = element("textarea");
    text.rows = rows;
    text.required = true;
    text.maxLength = 4096;
    return text;
  }

  function budgetInput(title) {
    const input = element("input");
    input.type = "number";
    input.min = "1";
    input.step = "1";
    return [field(title, input), input];
  }

  function policy(title) {
    const input = element("input");
    input.type = "checkbox";
    input.style.width = "auto";
    const label = element("label");
    label.style.display = "flex";
    label.append(input, document.createTextNode(title));
    return [label, input];
  }

  function makeForm(title, fields, submit) {
    const form = element("form", "", "exploration-form");
    const button = element("button", title, "btn secondary");
    const feedback = element("p", "", "tiny");
    feedback.setAttribute("role", "status");
    button.type = "submit";
    form.append(...fields, button, feedback);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (button.disabled) return;
      button.disabled = true;
      feedback.textContent = "";
      try {
        await submit();
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    return form;
  }

  function sourceSummary(status, sourceJob, select) {
    const source = status.source;
    const group = status.group;
    const frame = source.frame;
    const box = element("section");
    box.append(
      element("h3", "探索来源"),
      element("p", "原交付候选 " + source.candidate_id + " · " + frame.width + " × " + frame.height + " · t = " + frame.time, "tiny"),
      element("p", "本轮意图 · " + status.request.intention, "tiny"),
      element("p", "画法分组 · " + relationships[group.relationship] + (versions[group.version_kind] ? " · " + versions[group.version_kind] : ""), "tiny")
    );
    if (status.selection) {
      box.append(element("p", "原路线 " + routeName(source) + " · 起始探索路线 " + routeName(status.selection), "tiny"));
    }
    if (!source.group_id && !group.group_id) box.append(element("p", "来源在发起时尚未分组。确认同一种画法前，请先核对来源的分组。", "tiny"));
    if (group.reason) box.append(element("p", "确认理由 · " + group.reason, "tiny"));
    if (sourceJob) {
      const link = element("button", "打开原交付", "btn xs secondary");
      link.type = "button";
      link.onclick = () => select(sourceJob);
      box.append(link);
    }
    return box;
  }

  function routeName(route) {
    return route.sketch_id + (route.alternative_index == null ? " 默认" : " 备选 " + (route.alternative_index + 1));
  }

  function fixedRoutes(record) {
    const source = record.details || {};
    const pick = element("select");
    pick.setAttribute("aria-label", "本轮规划路线");
    const placeholder = new Option("选择本轮规划路线", "");
    placeholder.disabled = true;
    pick.add(placeholder);
    function add(sketch, alternative, name) {
      const value = {sketch_id: sketch.id, alternative_index: alternative};
      const original = sketch.id === source.sketch_id && alternative === (source.alternative_index ?? null);
      pick.add(new Option(routeName(value) + " · " + name + (original ? " · 原交付路线" : ""), JSON.stringify(value)));
    }
    for (const sketch of record.workflow?.sketches || []) {
      add(sketch, null, sketch.name);
      (sketch.alternatives || []).forEach((item, index) => add(sketch, index, item.reason || sketch.name));
    }
    pick.value = "";
    return {pick, count: pick.options.length - 1};
  }

  function mount({host, getJob, post, refresh, select, isBusy}) {
    let displayed = "";

    function requireCurrent(record) {
      const current = getJob();
      if (current?.id !== record.id || current.status !== record.status) throw new Error("运行已改变，请重新核对后提交。");
      if (isBusy()) throw new Error("工作台正在执行其他操作，请稍后提交。");
      return current.workflow;
    }

    function startForm(record) {
      let lastPayload = "", requestId = "";
      const relationship = picker("选择探索方式", true);
      const intention = note(3);
      const {pick: route, count} = fixedRoutes(record);
      const routeField = field("本轮规划路线", route);
      const routeNote = element("p", "原规划仅有一条路线，本轮可在该路线下探索实现。需要新方案时，可在评审后显式重新规划。", "tiny");
      function syncRouteChoice() {
        const alternative = ["different_implementation", "unconfirmed"].includes(relationship.value);
        routeField.hidden = !alternative || count < 2;
        route.required = relationship.value === "different_implementation" && count > 1;
        routeNote.hidden = !alternative || count !== 1;
      }
      relationship.onchange = syncRouteChoice;
      syncRouteChoice();
      const budgets = element("details");
      const [callsField, calls] = budgetInput("模型调用上限");
      const [tokensField, tokens] = budgetInput("输出 token 上限");
      const [attemptsField, attempts] = budgetInput("每轮渲染尝试上限");
      budgets.append(element("summary", "设置独立预算"), callsField, tokensField, attemptsField);
      const [adoptionField, adoption] = policy("严格采用。有差异、回归或缺证时填写人工采用理由。");
      const [autonomyField, autonomy] = policy("自主推进。在本次预算内执行可自动判断的步骤，交付由人确认。");
      const fields = [field("画法关系", relationship), routeField, routeNote, field("想尝试什么", intention), budgets, adoptionField, autonomyField];
      const form = makeForm("开始探索", fields, async () => {
        if (!requireCurrent(record)?.exploration_available) throw new Error("需要一份已接受的整图交付。");
        const budget = {};
        for (const [name, input] of [["max_model_calls", calls], ["max_output_tokens", tokens], ["max_scene_attempts", attempts]]) {
          if (input.value) budget[name] = Number(input.value);
        }
        const payload = {
          relationship: relationship.value, intention: intention.value.trim(), budget,
          strict_adoption: adoption.checked, autonomous: autonomy.checked,
        };
        if (!routeField.hidden && route.value) payload.selection = JSON.parse(route.value);
        if (!payload.relationship || !payload.intention) throw new Error("请选择画法关系并填写本轮意图。");
        const key = JSON.stringify(payload);
        if (key !== lastPayload) {
          lastPayload = key;
          requestId = crypto.randomUUID();
        }
        const result = await post("/api/explore/" + encodeURIComponent(record.id), {...payload, request_id: requestId});
        await refresh();
        select(result.id);
      });
      const card = element("details");
      card.append(element("summary", "从已交付版本继续探索"), form);
      return card;
    }

    function classificationForm(record, candidateId) {
      const relationship = picker("选择实际画法关系", false);
      const reason = note(2);
      return makeForm("确认画法关系", [field("实际画法关系", relationship), field("确认理由", reason)], async () => {
        const status = requireCurrent(record)?.exploration;
        if (status?.delivered_candidate_id !== candidateId || status.group?.relationship !== "unconfirmed") {
          throw new Error("正式交付候选或现有分组已变化，请核对后重新提交。");
        }
        const decision = {relationship: relationship.value, reason: reason.value.trim(), expected_candidate_id: candidateId};
        if (!decision.relationship || !decision.reason) throw new Error("请选择关系并写下确认理由。");
        await post("/api/explore/" + encodeURIComponent(record.id) + "/classify", decision);
        await refresh();
      });
    }

    function render() {
      const record = getJob();
      const workflow = record?.workflow;
      const status = workflow?.exploration;
      const key = JSON.stringify([record?.id, record?.status, workflow?.exploration_available, workflow?.sketches, status, record?.source]);
      if (key === displayed) return;
      displayed = key;
      host.replaceChildren();
      host.hidden = !status && !workflow?.exploration_available;
      if (status) {
        host.append(sourceSummary(status, workflow.exploration_source_job_id || record.source, select));
        if (status.delivered_candidate_id && status.group.relationship === "unconfirmed") {
          host.append(classificationForm(record, status.delivered_candidate_id));
        }
      }
      if (workflow?.exploration_available) host.append(startForm(record));
    }

    return {render};
  }

  window.SDEXPLORATION = {mount};
})();
