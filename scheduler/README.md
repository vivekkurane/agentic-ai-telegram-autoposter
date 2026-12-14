# Autopost external scheduler (Cloudflare Worker)

GitHub delivers the Autopost workflow's cron events many hours late (15 to 17 hours in December 2026), so they
cannot start posts on time. This Worker starts the workflow on time instead. It is P1.2c **Option B**; Option A
(`autopost/eventslot.py`) makes late GitHub events harmless.

**Status: source only. Nothing here is deployed, and no token exists yet.** Each step below is done by the owner,
after review.

## What it does

A Cloudflare Cron Trigger (`30,45 4,8,13 * * *`, UTC) runs `worker.js`:

| UTC   | IST   | Sends                                   |
|-------|-------|-----------------------------------------|
| 04:30 | 10:00 | `scheduled_slot=am`                     |
| 04:45 | 10:15 | `scheduled_slot=am` again (the retry)   |
| 08:30 | 14:00 | `scheduled_slot=mid`                    |
| 08:45 | 14:15 | `scheduled_slot=mid` again              |
| 13:30 | 19:00 | `scheduled_slot=pm`                     |
| 13:45 | 19:15 | `scheduled_slot=pm` again               |

Each one is a `POST /repos/{GH_REPO}/actions/workflows/autopost.yml/dispatches` with
`{"ref": "main", "inputs": {"scheduled_slot": "<slot>", "dry_run": "<true|false>"}}`.

The workflow does the rest, with every existing safeguard: admin approval in Telegram (always), the ledger (a slot
that is already handled is not posted again, so the retry is a no-op when the first run worked), posting hours, the
attempt limit, failure alerts and the watchdog. A dispatch whose run starts more than 90 minutes after the slot time,
or after the slot's window closed, posts nothing.

- **Dry run by default.** `dry_run` is `"true"` unless the variable `LIVE` is exactly `"true"`. In dry-run mode the
  retry is not sent (each dry run drafts a post and spends API credit; set `DRY_RUN_RETRY = "true"` to send it too).
- **No token, no dispatch.** Without the secret `GH_DISPATCH_TOKEN` the Worker logs that and sends nothing.
- **HTTP failures.** Up to 3 attempts (after 0 s, 5 s, 20 s) on network errors, timeouts (15 s), HTTP 429 and 5xx.
  Any other refusal (401 bad token, 403 no access, 404 wrong repository or workflow, 422 bad input, ...) is not
  retried: a retry cannot fix it. The worst case is about 70 s, well inside the 15-minute wall-time limit. A failed dispatch
  marks that cron invocation as failed in the Cloudflare dashboard; the 15-minute retry is the next chance.
- **No secrets in logs.** Log lines carry only the slot, retry flag, dry-run flag, attempt number and HTTP status.
- **Not reachable from the internet.** No `fetch()` handler and `workers_dev = false`.

## Cost: ₹0 a month

Cloudflare Workers Free plan (limits as published at developers.cloudflare.com/workers/platform/limits, checked
13 Dec 2026): 5 Cron Triggers per account (this uses 1), 100,000 requests a day (this uses at most 6 invocations a
day), 10 ms CPU per invocation (waiting for GitHub does not count), 50 subrequests per invocation (at most 3 used),
15 minutes wall time per scheduled invocation (at most about 1 minute used). GitHub's `workflow_dispatch` API and
the Actions minutes of a public repository are free. A fine-grained personal access token is free.

The workflow runs themselves cost what they cost today (Anthropic and Tavily usage per drafted post). In dry-run
mode with `DRY_RUN_RETRY = "true"` that is up to 6 drafts a day instead of 3.

## One-time setup (owner only, after review)

1. **Merge first.** The workflow on `main` must already have the `scheduled_slot` input (Option A + B merged), or
   every dispatch is refused with HTTP 422.
2. **Cloudflare account.** Free plan. Install Wrangler (`npm install -g wrangler`) and run `wrangler login`.
3. **GitHub token** (github.com → Settings → Developer settings → Personal access tokens → Fine-grained tokens):
   - Token name: `autopost-scheduler`
   - Expiration: **90 days**
   - Resource owner: your account. Repository access: **Only select repositories** → this repository only.
   - Repository permissions: **Actions: Read and write**. (Metadata: Read-only is added automatically.) Nothing else.
   - Copy the token once. Do not paste it into any file, chat, issue or commit.
4. **Store it as a Worker secret** (from this folder; Wrangler asks for the value, so it is not in your shell history):

   ```powershell
   wrangler secret put GH_DISPATCH_TOKEN
   ```

5. **Check, then deploy** (from this folder). The first two commands send nothing to GitHub: the dry-run build
   checks the bundle, and the local test fires the handler at the current time (normally not a slot time, so it only
   logs "no slot").

   ```powershell
   wrangler deploy --dry-run
   ```

   ```powershell
   wrangler deploy
   ```

   Wrangler may say there is no route or workers.dev URL; that is intended (`workers_dev = false`). The Cron Trigger is
   still deployed: check it under the Worker's Settings → Triggers.

   For a first setup, `LIVE` must be `"false"` in `wrangler.toml`, so every dispatch is a dry run. (It is `"true"`
   in this repository since the Worker went live on 2026-12-14; set it back to `"false"` before setting it up again.)

## Dry-run day, then go live

How late a run is gets measured when `main.py` starts, after checkout, installing and the tests, so the 90-minute
limit includes those minutes. Note how long they take on the dry-run day (the post step's first log line minus the
dispatch time).

1. Leave `LIVE = "false"` for at least one full day. At each slot time check in GitHub → Actions → Autopost that a
   `workflow_dispatch` run started within a few minutes, that its "Show what triggered this run" step says
   `External scheduler slot: am` (or mid / pm), and that the post step logs
   `External scheduler run (scheduled_slot=am) for slot …, … late.` with `dry_run=True`. Nothing is posted.
2. Check Cloudflare → Workers → autopost-scheduler → Logs / Cron events: three successful invocations, three
   skipped retries ("retry not sent in dry-run mode").
3. Go live: set `LIVE = "true"` in `wrangler.toml` and run `wrangler deploy` again. From the next slot the Worker
   dispatches real runs, and each one still asks for your approval in Telegram.

## Token rotation (every 90 days)

GitHub emails you before a token expires. An expired token makes every dispatch fail with 401; the GitHub crons then
still arrive late and post nothing, and the next run reports the missed slots to you. Rotate before expiry:

1. Create a new fine-grained token exactly as in setup step 3 (new name, e.g. `autopost-scheduler-2027-03`).
2. `wrangler secret put GH_DISPATCH_TOKEN` and paste the new token. The next invocation uses it.
3. Check: the next slot's dispatch succeeds (Cloudflare log `status=204`, a new Autopost run in GitHub). To check
   without waiting, dispatch a dry run by hand in GitHub (*Run workflow*, dry run ticked); that checks the workflow,
   not the token, so the Cloudflare log of the next slot is the real check.
4. Revoke the old token in GitHub (Fine-grained tokens → the old one → Delete).

If a token may have leaked: revoke it in GitHub first (dispatches stop at once and nothing can be dispatched with
it), then do steps 1 to 3. The token can only start this repository's workflows; every run still needs your approval
in Telegram to publish anything.

## Monitoring

- Cloudflare dashboard → the Worker → Cron events: a failed invocation means a dispatch failed after its retries.
- GitHub Actions: one `workflow_dispatch` run per slot (two when the retry is sent; the second ends with
  "already …, Nothing to do").
- Telegram: missed slots still arrive as the silent "Missed, nothing was posted" note, and failed runs as failure
  alerts.
- `python main.py --ledger-report` shows how late each run started; runs from the Worker show `by external`.

## Rollback

1. Stop the Worker first: Cloudflare → the Worker → Settings → Triggers → delete the Cron Trigger (or
   `wrangler delete`). Or revoke the token. Dispatches stop at once.
2. Only then revert the workflow input or Option A, if wanted. (If the input is removed while the Worker still runs,
   every dispatch is refused with HTTP 422; nothing is posted either way.)

The GitHub crons were never changed, so after a rollback they keep running as before (late).

## Known limitations

- **Shared queue (mostly solved by the gate job).** The posting job runs one at a time, and a queued run is replaced
  by a newer queued one. The workflow's first job (`gate`, `autopost/eventgate.py`) ends a late GitHub cron run in
  seconds, before it joins that queue, so late runs no longer replace or delay the Worker's runs. A late run still
  joins the queue when a slot was genuinely missed (it must record it and tell you), which only happens when the
  Worker's runs did not happen. And two of the Worker's own runs can still meet in the queue: the retry waits while
  the first run waits for approval, which is harmless (the retry then finds the slot handled).
- **A dead Worker is quiet.** An expired token or a Cloudflare outage means every slot is missed; you hear about it
  through the silent "Missed" notes, the Cloudflare dashboard and GitHub's expiry e-mail.
- **`scheduled_slot` is visible** in *Run workflow*. Picking a slot there makes the run behave like the scheduler's
  (posting hours, no "already handled" note, silent when too early or late). Leave it at `none`.

## Files

- `worker.js`: the Worker's entry point (ES module). It exports only the Cron Trigger handler.
- `lib.js`: the logic (slot times, the request, retries, logging), as plain functions the tests import.
- `wrangler.toml`: name, Cron Trigger and non-secret variables.
- `package.json`: marks the folder as ES modules for Node; no dependencies.
- `worker.test.js`: Node tests (`node --test` in this folder). The Python suite runs them too when Node is installed
  (`tests/test_scheduler.py`), except on CI, where they are opt-in (`SCHEDULER_NODE_TESTS=1`) so that a Node change
  on the runner can never block a post.
- Local Wrangler files (`.wrangler/`, `.dev.vars`, `node_modules/`) are git-ignored. Never put the token in
  `.dev.vars` in a folder that is synced or shared.
