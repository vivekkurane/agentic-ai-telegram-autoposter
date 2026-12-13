// Node tests for the external scheduler Worker. Run: `node --test` in this folder (Node 18+). No network is used:
// every request goes to a fake fetch.
import { test } from "node:test";
import assert from "node:assert/strict";
import worker from "./worker.js";
import { CRON, dispatch, dispatchRequest, onSchedule, retryable, slotFor } from "./lib.js";

const TOKEN = "fake-dispatch-token-for-tests-0001";
const ENV = { GH_REPO: "owner/repo", GH_WORKFLOW: "autopost.yml", GH_REF: "main", LIVE: "false", GH_DISPATCH_TOKEN: TOKEN };
const at = (iso) => Date.parse(iso);

function fakeFetch(statuses) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    const next = statuses.shift();
    if (next instanceof Error) throw next;
    return { status: next };
  };
  return { calls, fetchImpl };
}

function harness(statuses, env = ENV) {
  const lines = [];
  const sleeps = [];
  const { calls, fetchImpl } = fakeFetch(statuses);
  const deps = { fetchImpl, sleep: async (ms) => { sleeps.push(ms); }, log: (line) => lines.push(line) };
  return { env, lines, sleeps, calls, deps };
}

test("the cron covers the three slots and their retries", () => {
  assert.equal(CRON, "30,45 4,8,13 * * *");
  const expected = {
    "04:30": ["am", false], "04:45": ["am", true], "08:30": ["mid", false],
    "08:45": ["mid", true], "13:30": ["pm", false], "13:45": ["pm", true],
  };
  for (const [hm, [slot, retry]] of Object.entries(expected)) {
    assert.deepEqual(slotFor(at(`2026-12-14T${hm}:00Z`)), { slot, retry }, hm);
  }
  for (const hm of ["04:31", "05:30", "09:45", "13:00", "23:30", "00:00"]) {
    assert.equal(slotFor(at(`2026-12-14T${hm}:00Z`)), null, hm);
  }
});

test("the request: dry run unless LIVE is exactly true", () => {
  const dry = dispatchRequest(ENV, "am");
  assert.equal(dry.url, "https://api.github.com/repos/owner/repo/actions/workflows/autopost.yml/dispatches");
  assert.deepEqual(dry.body, { ref: "main", inputs: { scheduled_slot: "am", dry_run: "true" } });
  for (const live of ["TRUE", "yes", "1", " true-ish", ""]) {
    assert.equal(dispatchRequest({ ...ENV, LIVE: live }, "pm").body.inputs.dry_run, "true", live);
  }
  assert.equal(dispatchRequest({ ...ENV, LIVE: "true" }, "pm").body.inputs.dry_run, "false");
  assert.equal(dispatchRequest({ GH_REPO: "owner/repo" }, "mid").body.ref, "main");
  assert.throws(() => dispatchRequest({ ...ENV, GH_REPO: "owner/repo/../x" }, "am"));
  assert.throws(() => dispatchRequest({ ...ENV, GH_WORKFLOW: "../../x" }, "am"));
  assert.throws(() => dispatchRequest(ENV, "night"));
});

test("a successful dispatch sends the token only in the Authorization header and never logs it", async () => {
  const h = harness([204]);
  const result = await dispatch(h.env, "am", false, h.deps);
  assert.deepEqual(result, { ok: true, status: 204, attempts: 1, reason: "" });
  assert.equal(h.calls.length, 1);
  const { init } = h.calls[0];
  assert.equal(init.method, "POST");
  assert.equal(init.headers.Authorization, `Bearer ${TOKEN}`);
  assert.equal(init.headers.Accept, "application/vnd.github+json");
  assert.ok(!init.body.includes(TOKEN));
  assert.deepEqual(JSON.parse(init.body), { ref: "main", inputs: { scheduled_slot: "am", dry_run: "true" } });
  assert.ok(h.lines.every((line) => !line.includes(TOKEN) && !line.includes("Bearer")));
});

test("no token: nothing is sent", async () => {
  for (const token of [undefined, "", "   "]) {
    const h = harness([], { ...ENV, GH_DISPATCH_TOKEN: token });
    const result = await dispatch(h.env, "mid", false, h.deps);
    assert.equal(result.ok, false);
    assert.equal(result.reason, "no token");
    assert.equal(h.calls.length, 0);
  }
});

test("network errors, timeouts, 429 and 5xx are retried up to 3 attempts with backoff", async () => {
  const abort = Object.assign(new Error("aborted"), { name: "AbortError" });
  const h = harness([new TypeError("fetch failed"), abort, 503]);
  const result = await dispatch(h.env, "pm", false, h.deps);
  assert.deepEqual(result, { ok: false, status: 503, attempts: 3, reason: "HTTP 503" });
  assert.equal(h.calls.length, 3);
  assert.deepEqual(h.sleeps, [5000, 20000]);
  const ok = harness([429, 502, 204]);
  assert.equal((await dispatch(ok.env, "pm", true, ok.deps)).ok, true);
  assert.equal(ok.calls.length, 3);
});

test("only network errors, timeouts, 429 and 5xx are retryable", () => {
  for (const status of [429, 500, 502, 503, 504]) assert.equal(retryable(status), true, String(status));
  for (const status of [200, 301, 400, 401, 403, 404, 409, 422]) assert.equal(retryable(status), false, String(status));
});

test("refusals that a retry cannot fix are not retried", async () => {
  for (const status of [301, 400, 401, 403, 404, 409, 422]) {
    const h = harness([status, 204]);
    const result = await dispatch(h.env, "am", false, h.deps);
    assert.equal(result.ok, false, String(status));
    assert.equal(h.calls.length, 1, String(status));
    assert.ok(h.lines.every((line) => !line.includes(TOKEN)));
  }
});

test("the scheduled handler: main trigger dispatches, dry-run retry is skipped unless asked for", async () => {
  const main = harness([204]);
  assert.equal((await onSchedule(at("2026-12-14T04:30:00Z"), main.env, main.deps)).ok, true);
  assert.equal(JSON.parse(main.calls[0].init.body).inputs.scheduled_slot, "am");

  const retry = harness([204]);
  assert.deepEqual(await onSchedule(at("2026-12-14T04:45:00Z"), retry.env, retry.deps), { ok: true, skipped: "dry-run retry" });
  assert.equal(retry.calls.length, 0);

  const asked = harness([204], { ...ENV, DRY_RUN_RETRY: "true" });
  await onSchedule(at("2026-12-14T08:45:00Z"), asked.env, asked.deps);
  assert.equal(JSON.parse(asked.calls[0].init.body).inputs.scheduled_slot, "mid");

  const live = harness([204], { ...ENV, LIVE: "true" });
  await onSchedule(at("2026-12-14T13:45:00Z"), live.env, live.deps);
  assert.deepEqual(JSON.parse(live.calls[0].init.body).inputs, { scheduled_slot: "pm", dry_run: "false" });

  const other = harness([204]);
  assert.deepEqual(await onSchedule(at("2026-12-14T06:00:00Z"), other.env, other.deps), { ok: true, skipped: "no slot" });
  assert.equal(other.calls.length, 0);
});

test("a failed dispatch fails the invocation without the token in the error", async () => {
  const h = harness([401]);
  await assert.rejects(onSchedule(at("2026-12-14T13:30:00Z"), h.env, h.deps), (err) => {
    assert.ok(!String(err.message).includes(TOKEN));
    assert.match(err.message, /slot=pm retry=false HTTP 401/);
    return true;
  });
});

test("the entry module exports only a default object with a scheduled handler and no fetch handler", async () => {
  assert.deepEqual(Object.keys(await import("./worker.js")), ["default"]);
  assert.deepEqual(Object.keys(worker), ["scheduled"]);
  assert.equal(typeof worker.scheduled, "function");
});

test("the entry point passes the cron time and env to the handler", async () => {
  // A 06:00 UTC controller time is no slot: nothing is sent and no network is touched.
  await worker.scheduled({ scheduledTime: Date.parse("2026-12-14T06:00:00Z") }, ENV, {});
});
