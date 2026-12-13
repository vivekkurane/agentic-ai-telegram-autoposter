// Autopost external scheduler (P1.2c Option B): the logic of the Cloudflare Worker (worker.js) that starts the Autopost
// workflow on time through GitHub's workflow_dispatch API, because GitHub delivers its own cron events hours late.
// worker.js only exports the Cron Trigger handler; everything here is plain functions, tested by worker.test.js.
//
// Times (UTC; Cloudflare cron is always UTC):   04:30 / 08:30 / 13:30  = 10:00 / 14:00 / 19:00 IST (the slot)
//                                               04:45 / 08:45 / 13:45  = the retry 15 minutes later
// Each dispatch sets the workflow input `scheduled_slot` (am, mid or pm). The workflow decides everything else: the
// ledger makes a second dispatch for a slot that is already handled do nothing, and a dispatch that starts more than
// 90 minutes late posts nothing (autopost/eventslot.py). Approval in Telegram is required as always.
//
// Safe by default:
// - Dry run unless the variable LIVE is exactly "true": the workflow drafts but publishes nothing.
// - In dry-run mode only the main trigger is sent (each dry run drafts a post and spends API credit, and a dry run
//   never writes the ledger, so a retry could not be recognised as a repeat). DRY_RUN_RETRY="true" sends it as well.
// - Without the secret GH_DISPATCH_TOKEN nothing is sent.
// - The token is only ever put in the Authorization header. Logs carry the slot, retry flag, dry-run flag, attempt
//   number and HTTP status, never headers, the token, or the request body.
// - There is no fetch() handler (worker.js): the Worker cannot be called from the internet.

export const CRON = "30,45 4,8,13 * * *";
export const SLOT_BY_UTC_HOUR = { 4: "am", 8: "mid", 13: "pm" };
export const MAIN_MINUTE = 30;
export const RETRY_MINUTE = 45;
export const MAX_ATTEMPTS = 3;
export const BACKOFF_MS = [0, 5000, 20000]; // wait before attempt 1, 2, 3
export const TIMEOUT_MS = 15000;

/** Only a network error, a timeout, HTTP 429 or a 5xx is tried again; any other refusal (401 bad token, 403 no
 * access, 404 wrong repo or workflow, 422 bad input, ...) cannot be fixed by trying again. */
export function retryable(status) {
  return status === 429 || status >= 500;
}

/** Which slot a cron time is for: {slot, retry}, or null for any other time. */
export function slotFor(when) {
  const date = new Date(when);
  const slot = SLOT_BY_UTC_HOUR[date.getUTCHours()];
  const minute = date.getUTCMinutes();
  if (!slot || (minute !== MAIN_MINUTE && minute !== RETRY_MINUTE)) return null;
  return { slot, retry: minute === RETRY_MINUTE };
}

export function isLive(env) {
  return String(env.LIVE ?? "").trim() === "true";
}

/** The workflow_dispatch request (without the token). */
export function dispatchRequest(env, slot) {
  const repo = String(env.GH_REPO ?? "").trim();
  const workflow = String(env.GH_WORKFLOW ?? "").trim() || "autopost.yml";
  const ref = String(env.GH_REF ?? "").trim() || "main";
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)) throw new Error("GH_REPO must be owner/name");
  if (!/^[A-Za-z0-9_.-]+\.ya?ml$/.test(workflow)) throw new Error("GH_WORKFLOW must be a workflow file name");
  if (!["am", "mid", "pm"].includes(slot)) throw new Error("unknown slot");
  return {
    url: `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
    body: { ref, inputs: { scheduled_slot: slot, dry_run: isLive(env) ? "false" : "true" } },
  };
}

function headers(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
    "User-Agent": "autopost-scheduler",
  };
}

const realSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function fetchWithTimeout(fetchImpl, url, init, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetchImpl(url, { ...init, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Send one workflow_dispatch, with up to MAX_ATTEMPTS tries on network errors, timeouts, 429 and 5xx.
 * Returns {ok, status, attempts, reason}. Never throws, never logs the token.
 */
export async function dispatch(env, slot, retry, { fetchImpl = fetch, sleep = realSleep, log = console.log } = {}) {
  const live = isLive(env);
  const token = String(env.GH_DISPATCH_TOKEN ?? "").trim();
  const tag = `slot=${slot} retry=${retry} dry_run=${!live}`;
  if (!token) {
    log(`autopost-scheduler ${tag}: GH_DISPATCH_TOKEN is not set; nothing dispatched`);
    return { ok: false, status: 0, attempts: 0, reason: "no token" };
  }
  let request;
  try {
    request = dispatchRequest(env, slot);
  } catch (err) {
    log(`autopost-scheduler ${tag}: bad configuration (${err.message}); nothing dispatched`);
    return { ok: false, status: 0, attempts: 0, reason: "bad configuration" };
  }
  let status = 0;
  let reason = "";
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    if (BACKOFF_MS[attempt - 1]) await sleep(BACKOFF_MS[attempt - 1]);
    try {
      const response = await fetchWithTimeout(
        fetchImpl, request.url, { method: "POST", headers: headers(token), body: JSON.stringify(request.body) }, TIMEOUT_MS,
      );
      status = response.status;
      if (status === 204 || status === 200) {
        log(`autopost-scheduler ${tag} attempt=${attempt} status=${status}: dispatched`);
        return { ok: true, status, attempts: attempt, reason: "" };
      }
      reason = `HTTP ${status}`;
      log(`autopost-scheduler ${tag} attempt=${attempt} status=${status}: refused`);
      if (!retryable(status)) return { ok: false, status, attempts: attempt, reason };
    } catch (err) {
      status = 0;
      reason = err && err.name === "AbortError" ? "timeout" : "network error";
      log(`autopost-scheduler ${tag} attempt=${attempt}: ${reason}`);
    }
  }
  return { ok: false, status, attempts: MAX_ATTEMPTS, reason };
}

/** The Cron Trigger handler. */
export async function onSchedule(scheduledTime, env, deps = {}) {
  const log = deps.log || console.log;
  const which = slotFor(scheduledTime);
  if (!which) {
    log(`autopost-scheduler: no slot at ${new Date(scheduledTime).toISOString()}; nothing dispatched`);
    return { ok: true, skipped: "no slot" };
  }
  if (which.retry && !isLive(env) && String(env.DRY_RUN_RETRY ?? "").trim() !== "true") {
    log(`autopost-scheduler slot=${which.slot} retry=true dry_run=true: retry not sent in dry-run mode`);
    return { ok: true, skipped: "dry-run retry" };
  }
  const result = await dispatch(env, which.slot, which.retry, deps);
  if (!result.ok) {
    // Marks this cron invocation as failed in the Cloudflare dashboard. No token or header in the message.
    throw new Error(`autopost dispatch failed: slot=${which.slot} retry=${which.retry} ${result.reason}`);
  }
  return result;
}
