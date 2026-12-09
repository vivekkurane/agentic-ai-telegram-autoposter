# Telegram Channel Autoposter

Researches, drafts, validates and publishes two high-signal AI posts a day to
**Agentic AI & Gen AI | Tools & Workflows**. See the original spec in `REQUIREMENTS.md`.

Pipeline: IST time of day picks the slot, and the weekday picks that slot's content pillar → Tavily
research (URLs already posted are filtered out) → Claude drafts Telegram-HTML → validator checks
markup, links, length and structure (retries up to 3×) → **you approve in Telegram** → `sendMessage`
to the channel → `history.json` updated.

| Day | 10:00 AM IST | 7:00 PM IST |
|---|---|---|
| Mon | Trending open-source repos | Agentic workflows & prompts |
| Tue | Agentic workflows & prompts | Trending open-source repos |
| Wed | Deep-dive research / model breakdown | Agentic workflows & prompts |
| Thu | Trending open-source repos | Deep-dive research / model breakdown |
| Fri | Agentic workflows & prompts | Trending open-source repos |
| Sat | Weekly Top 5 roundup | Agentic workflows & prompts |
| Sun | Weekly Top 5 roundup | Weekly builder poll |

The Sunday 7:00 PM slot is a poll, not a post. Claude reads the week's published headlines and writes a
one-tap builder survey (4–5 options, plain text, never a repeat of an earlier question). It needs no web
research, goes through the same Approve / Regenerate / Skip preview as a post, and is sent as an
anonymous Telegram poll (channels require that). Run one any time with `--pillar poll`.

## Approval flow (default: on)

Each draft is sent to `ADMIN_CHAT_ID` exactly as it would appear in the channel, with buttons:
**✅ Approve & Publish**, **🔄 Regenerate** (up to 3 per post, picks a different topic), **❌ Skip**.

- The GitHub Actions job waits for your tap (default 60 min, `APPROVAL_TIMEOUT_MIN`).
  No tap in time → the post is **skipped** and nothing is published.
- A skipped draft is saved to `history.json` (`"status": "skipped"`) so it is not proposed again.
- Only taps from `ADMIN_CHAT_ID` count, and only on the current preview.
- After the review period, set the repository variable `REQUIRE_APPROVAL` to `false` to publish
  automatically. `ADMIN_CHAT_ID` is then no longer needed.

Runner minutes: a quick tap costs a few minutes per post. If you never tap, each post holds a runner
for the full timeout, which could exceed the free minutes of a *private* repo (public repos are free).
Lower `APPROVAL_TIMEOUT_MIN` if that matters.

## Setup

1. Create a bot with `@BotFather`, add it to your channel as an **admin with permission to post**.
2. Open the bot in Telegram and press **Start** (a bot can't message you until you do), then get your
   numeric user id (e.g. from `@userinfobot`).
3. The bot must not have a webhook set (webhooks and `getUpdates` are mutually exclusive).
4. In the GitHub repo, add these **Actions secrets**: `ANTHROPIC_API_KEY`, `TAVILY_API_KEY`,
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` (e.g. `@AgenticAIGenAI`), `ADMIN_CHAT_ID`.
   Optional **variables**: `REQUIRE_APPROVAL`, `APPROVAL_TIMEOUT_MIN`.
5. Push the repo. The workflow runs daily at 10:00 AM and 7:00 PM IST (04:30 and 13:30 UTC) and
   commits `history.json`.
6. Trigger it manually first: **Actions → Autopost → Run workflow** (defaults to a dry run).

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # then fill in keys
python main.py --dry-run
python main.py --dry-run --slot pm
python main.py --dry-run --pillar roundup
python -m unittest discover -v
```

`--dry-run` needs only the Anthropic and Tavily keys; it prints the post and changes nothing.

To test the approval flow end to end without touching the public channel, run without `--dry-run`
and set `TELEGRAM_CHANNEL_ID` to your own numeric user id: "publish" then lands in your own chat.

## Notes

- Model defaults to `claude-sonnet-4-6`; override with `ANTHROPIC_MODEL`.
- The footer is appended by code, so it is always exact. The footer handle comes from
  `TELEGRAM_CHANNEL_ID` (or `CHANNEL_HANDLE` if the id is numeric).
- Links in a post must come from the research material or be mentioned in it; anything else is
  rejected so the model can't invent URLs. Hard failures (bad HTML, duplicate or unknown link)
  never reach you or the channel; the run exits non-zero. Style misses (word count, bullet count) are
  retried, and shown to you as-is if still off after 3 attempts.
- **Backup Tavily key:** set the optional `TAVILY_API_KEY_2` (secret and/or `.env`). If the first key is
  invalid, out of credits or rate-limited, the run switches to the second for its remaining searches.
  Only key-related errors trigger the switch; timeouts and bad requests do not.
- **Failure alerts:** if a slot fails (no research results, a draft that can't pass validation, an API
  error), the bot sends "⚠️ ... post failed" with the reason to `ADMIN_CHAT_ID` and the run exits
  non-zero. An unanswered approval is a skip, not a failure.
- **Sources:** the prompt asks Claude to link the primary source (repo, paper, official announcement)
  and lists links found inside each research page so it can find them. Headlines are capped near 10 words.
- **Token limit:** models such as Sonnet 5.5 think before answering, and that thinking counts against
  `max_tokens`. The bot sends 16,000 and `effort: medium`, and treats a reply that hit the limit as
  unusable (a cut-off post is never published).
- Tavily's `days` filter only applies to news searches, so general searches use a `week` window.
  If fewer than 3 unseen results are found, the window widens (3 → 7 → 14 days).
- History keeps the last 50 entries (about 25 days at two posts a day).
- Auto-generated visuals (Phase 2) are not implemented.
