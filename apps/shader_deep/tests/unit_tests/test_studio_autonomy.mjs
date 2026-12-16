import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {test} from "node:test";
import {runInNewContext} from "node:vm";

const script = readFileSync(new URL("../../src/shader_deep/web/assets/studio-autonomy.js", import.meta.url), "utf8");

function panel(details) {
  const window = {};
  runInNewContext(script, {window});
  const controls = new Map();
  const host = {querySelector: selector => {
    if (!controls.has(selector)) controls.set(selector, {dataset: {}});
    return controls.get(selector);
  }};
  const job = {mode: "workflow", id: "run-1", details, workflow: {autonomy_can_continue: true}};
  const requests = [];
  const {render} = window.SDAUTONOMY.mount({
    host, getJob: () => job, isBusy: () => false,
    post: async (url, data) => requests.push([url, data.expected_revision]),
    refresh: async () => {},
  });
  render(job);
  return {host, job, requests, render, control: name => controls.get(`#${name}`)};
}

test("displays independent strict adoption and leaves legacy runs unchanged", () => {
  assert.equal(panel({}).host.hidden, true);
  const {host, control} = panel({strict_adoption: true});
  assert.equal(host.hidden, false);
  assert.equal(control("strict-adoption-status").hidden, false);
  assert.equal(control("autonomy-action").hidden, true);
});

test("displays stops and sends a revision-bound resume or cancellation", async () => {
  const {job, control, requests, render} = panel({
    autonomous: true, autonomy_status: "stopped", autonomy_reason: "请人工选择方案。", revision: 12,
  });
  const action = control("autonomy-action");
  const status = control("autonomy-status");
  assert.match(status.textContent, /请人工选择方案/);
  await action.onclick();
  assert.deepEqual(requests, [["/api/autonomy/run-1/run", 12]]);
  job.details = {autonomous: true, autonomy_status: "running", autonomy_run_id: "execution-1", revision: 18};
  render(job);
  await action.onclick();
  assert.deepEqual(requests[1], ["/api/autonomy/run-1/cancel", 18]);
  assert.match(status.textContent, /当前步骤结算后暂停/);
  assert.equal(action.disabled, true);
  job.details = {autonomous: true, autonomy_status: "cancelled", autonomy_reason: "已保留候选。", revision: 21};
  render(job);
  assert.match(status.textContent, /自主推进已取消.*已保留候选/);
  assert.equal(action.disabled, false);
});
