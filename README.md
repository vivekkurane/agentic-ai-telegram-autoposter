# Telegram Channel Autoposter

Researches, drafts, validates and publishes three high-signal AI posts a day to
**Agentic AI & Gen AI | Tools & Workflows**, each built to teach something. See the original spec in
`REQUIREMENTS.md`.

Pipeline: IST time of day picks the slot, and the weekday picks that slot's content pillar → Tavily
research (URLs already posted are filtered out) → Claude returns the post as plain JSON fields → code
escapes and assembles the Telegram-HTML caption and draws an **info card** → validator checks links,
length and structure (retries up to 3×) → **you approve in Telegram** → the photo post goes to the
channel → `history.json` updated (including what the post taught).

| Day | 10:00 AM IST | 2:00 PM IST | 7:00 PM IST |
|---|---|---|---|
| Mon | Trending open-source repos | Deep-dive research | Agentic workflows & prompts |
| Tue | Agentic workflows & prompts | Deep-dive research | Trending open-source repos |
| Wed | Deep-dive research | Trending open-source repos | Agentic workflows & prompts |
| Thu | Trending open-source repos | Agentic workflows & prompts | Deep-dive research |
| Fri | Agentic workflows & prompts | Deep-dive research | Trending open-source repos |
| Sat | Weekly Top 5 roundup | Trending open-source repos | Agentic workflows & prompts |
| Sun | **Weekly cheat sheet** | Deep-dive research | **Weekly poll** (survey / quiz) |

## What a post looks like

Every regular post is a photo: a branded **info card** (1080×1350) plus a short caption.

- **Caption** (about 90–130 words, under Telegram's 1024-character photo limit): hook emoji and bold
  headline, a category label (🧰 Open-source tool, ⚙️ Agent workflow, 🔬 Research & models), a two-line
  summary, three one-line takeaways, a **💡 Try it** line (a command that appears in the source, a prompt,
  or one concrete step), the source link, 2–3 hashtags and the footer.
- **Info card**: category tag, title, 3–4 numbered points that explain how it works or the steps to use
  it, and an optional command block. People can save or forward it on its own. Code draws it with Pillow
  (fonts in `assets/fonts/`, both OFL), so the text is always exactly what Claude wrote.
- **Research posts** also get a long-form **notes page** (a free Telegraph article, about 300 words)
  linked as "📖 Read the full notes".
- If the card cannot be drawn, the post goes out as text only; a slot is never lost.

**Sunday 10:00 AM: weekly cheat sheet.** A swipeable album of 4–6 cards that recaps the week, written only
from the lessons saved in `history.json` (no web research, so it cannot add facts the channel never
published). With fewer than four lessons that week, the slot posts the roundup instead.

**Sunday 7:00 PM: weekly poll.** Alternates week by week: a one-tap builder **survey**, then a **quiz** with
one right answer (shuffled) and a short explanation shown after voting. Quizzes are built from the week's
lessons. Both are anonymous (channels require that), need no research, and go through the same Approve /
Regenerate / Skip preview. Run one any time with `--pillar poll`.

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

## Earning: affiliate links

`affiliates.json` (empty by default) lists the programs you have joined. Add real links only from programs
you have been accepted into:

```json
[
  {"name": "Railway", "url": "https://railway.com/?referralCode=YOU", "blurb": "Deploy your agent in minutes",
   "keywords": ["deploy", "hosting"], "pillars": ["repos", "workflows"]}
]
```

- A link is added to a post only when a `keywords` entry appears in it as a whole word (`pillars` is optional).
- At most one affiliate line a day, the same one not again within 3 days; never on the weekly roundup.
- It is always labelled `(affiliate link)` and appears in the approval preview, so you can drop it.
- Only `https://` links are accepted; a bad entry is skipped, never fatal. Point `AFFILIATES_PATH` at another file if needed.

## Sharing kit (LinkedIn, X, Reddit)

Every Sunday after the 10:00 AM post, and on demand, the bot picks the week's most practical topic post and
sends the admin chat ready-to-paste posts about it, one tap-to-copy block per platform:

```powershell
python main.py --sharing-kit
```

- It is written only from lessons the channel already published, so it adds no new claims.
- Each post teaches the lesson on its own and mentions the channel once, at the end. The links are added
  by code (the X post leaves room for the 23 characters X counts for a link).
- Reddit: the message names suggested subreddits for the topic and a final self-promotion line. Read the
  subreddit's rules first and delete that line where it is not allowed.
- It also sends a wide 1200×627 image (title, subtitle and the first three points, with the channel link)
  to attach to the LinkedIn and X posts. It is drawn from the card saved in `history.json`, so posts made
  before this feature have none; the kit then says to use the Instagram card instead.
- It needs at least two topic posts (tool, workflow or research) in the last 7 days. `SHARING_KIT=false`
  turns the Sunday automatic kit off.

## Pinned "Start here" post

A fixed welcome post (what the channel gives, the schedule, how to get the most from it, the Instagram link).
It is sent by hand, not on the schedule:

```powershell
python main.py --start-here             # preview it in the admin chat
python main.py --start-here --publish   # post it to the channel and pin it
```

Pinning needs the bot's **Pin messages** admin right; without it the post is still sent and you pin it by
hand. Edit the wording in `autopost/starthere.py`. Run `--publish` once, not on every change.

## Instagram kit

After each post is published, the bot sends the admin chat (never the channel) the info card(s) as
full-quality files plus a ready-to-paste Instagram caption in a tap-to-copy block. You save the card and
post it on Instagram yourself (`@agenticai.genai`). The cheat sheet arrives as several cards: post them as
one carousel. Polls and text-only posts send nothing.

- The caption is built from the post that went out, so it adds no new claims. It has no links (Instagram
  does not make them clickable) and ends with "link in bio", so keep the Telegram link in the bio.
- It holds the post's hashtags plus a focused set (up to 15).
- `python main.py --dry-run` also prints the Instagram caption.
- `INSTAGRAM_HANDLE` changes the account name in the caption; `INSTAGRAM_KIT=false` turns the kit off.

## Growth log

At the start of every real run the channel's subscriber count is saved to `subscribers.csv` (committed with
`history.json`). The approval preview label shows it, e.g. `12 subscribers (+3 in 24 h)`.

```powershell
python main.py --growth-report
```

prints the last 7 days and the average change after each content type, so you can see what to post more of.
It needs a few weeks of data. `SUBSCRIBERS_PATH` overrides the file location. Logging never blocks a post.

## AI images (optional, Google Gemini)

Off by default. When on, every post's image is drawn by Gemini as a full infographic (icons, flow diagram,
coloured steps) instead of the code-drawn card. Because AI images can garble words, each one is **read back
by Claude** against the exact text it should contain; up to 3 tries, and if none passes, or the service
fails, or the monthly cap is reached, the post uses the code-drawn card. A post is never lost, and the
approval preview says when the code card was used and why.

Setup (keys never go in chat or in the repo):

1. In [Google AI Studio](https://aistudio.google.com) create an API key and link a billing account (a small
   prepaid balance, about $5, is needed even with Google AI Pro). Claim the monthly Gemini API credit that
   comes with Google AI Pro (about $10) from the AI Studio plan-credits page.
2. Add the key as the GitHub **secret** `GEMINI_API_KEY`. For local tests put it in `.env`.
3. Check it works: `python main.py --test-ai-image` makes one image, reads it back and sends it to the admin chat.
4. Set the repository **variable** `AI_IMAGES` to `true`. Remove it (or set `false`) to go back to code cards.

Settings (repository variables or `.env`): `GEMINI_IMAGE_MODEL` (model names change; default
`gemini-3.1-flash-image`), `GEMINI_IMAGE_ASPECT` (default `3:4`, cropped to the 4:5 card),
`IMAGE_MONTHLY_CAP_USD` (default 10) and `GEMINI_IMAGE_COST_USD` (your estimate per image, default 0.07).
Every image the service returns is logged in `image_spend.csv` (committed with `history.json`), failed text
checks included, and the cap is checked against that log before each image. The cost is an estimate, so check
real usage in AI Studio. A dry run never makes AI images unless you add `--ai-image`.

## Setup

1. Create a bot with `@BotFather`, add it to your channel as an **admin with permission to post**.
2. Open the bot in Telegram and press **Start** (a bot can't message you until you do), then get your
   numeric user id (e.g. from `@userinfobot`).
3. The bot must not have a webhook set (webhooks and `getUpdates` are mutually exclusive).
4. In the GitHub repo, add these **Actions secrets**: `ANTHROPIC_API_KEY`, `TAVILY_API_KEY`,
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` (e.g. `@AgenticAIGenAI`), `ADMIN_CHAT_ID`.
   Optional **variables**: `REQUIRE_APPROVAL`, `APPROVAL_TIMEOUT_MIN`.
5. Push the repo. The workflow runs daily at 10:00 AM, 2:00 PM and 7:00 PM IST (04:30, 08:30 and
   13:30 UTC) and commits `history.json`.
6. Trigger it manually first: **Actions → Autopost → Run workflow** (defaults to a dry run).

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # then fill in keys
python main.py --dry-run
python main.py --dry-run --slot mid
python main.py --dry-run --pillar roundup
python main.py --dry-run --pillar cheatsheet
python -m unittest discover -v
```

`--dry-run` needs only the Anthropic and Tavily keys; it prints the post, saves the info card(s) to
`preview/` (git-ignored) and changes nothing. It does not create the Telegraph notes page.

To test the approval flow end to end without touching the public channel, run without `--dry-run`
and set `TELEGRAM_CHANNEL_ID` to your own numeric user id: "publish" then lands in your own chat.

## Notes

- Model defaults to `claude-sonnet-4-6`; override with `ANTHROPIC_MODEL`.
- The footer is appended by code, so it is always exact. The footer handle comes from
  `TELEGRAM_CHANNEL_ID` (or `CHANNEL_HANDLE` if the id is numeric).
- Links in a post must come from the research material or be mentioned in it; anything else is
  rejected so the model can't invent URLs. Hard failures (duplicate or unknown link, a caption over
  1024 characters, a cut-off reply) never reach you or the channel; the run exits non-zero. Style misses
  (word count, bullet count, a `Try it` command that is not in the sources) are retried, and shown to
  you as-is if still off after 3 attempts.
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
- History keeps the last 120 entries (about 40 days at three posts a day). Each entry also records the
  lesson (`notes`, `try_it`) that the cheat sheet and quiz are built from.
- Social-feed sites (Instagram, Facebook, TikTok, Pinterest) are excluded from general searches.
- The caption is short on purpose (the card carries the detail), so the 180–240 word target in
  `REQUIREMENTS.md` no longer applies: captions are checked for 60–170 words and 1024 characters.
- The cards are drawn by code, so the text is never garbled. Each has a highlighted title, coloured step
  panels with icons, an optional flow diagram for pipelines, a code panel and a yellow "Try it" bar. Icons come
  from the bundled Material Icons font (Apache 2.0, licence in `assets/fonts/`). The model picks icon names from
  a fixed list in `autopost/icons.py`; an unknown icon, flow or highlight is dropped and the card still draws.
  If the richer layout cannot fit long content at a readable size, the simpler layout is used.
