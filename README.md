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
| Tue | Agentic workflows & prompts | Deep-dive research | **Interview prep** |
| Wed | Deep-dive research | Trending open-source repos | **Study notes** |
| Thu | Trending open-source repos | Agentic workflows & prompts | **Interview prep** |
| Fri | Agentic workflows & prompts | Deep-dive research | **Study notes** |
| Sat | Weekly Top 5 roundup | Trending open-source repos | **Interview prep** |
| Sun | **Weekly cheat sheet** | Deep-dive research | **Weekly poll** (survey / quiz) |

## What a post looks like

Every regular post is a photo: a branded **info card** (1080×1350) plus a short caption.

- **Caption** (about 90–130 words, under Telegram's 1024-character photo limit): hook emoji and bold
  headline, a category label (🧰 Open-source tool, ⚙️ Agent workflow, 🔬 Research & models), a two-line
  summary, three one-line takeaways, a **💡 Try it** line (a command that appears in the source, a prompt,
  or one concrete step), the source link, 2–3 hashtags and the footer.
- **Info card**: category tag, title, 3–4 points that explain how it works or the steps to use it, an optional
  command block and a "Try it" bar. People can save or forward it on its own. Claude designs the card as an SVG
  (see "SVG cards" below); if that fails any check, code draws the standard card with Pillow (fonts in
  `assets/fonts/`, both OFL). Either way the words are exactly what Claude wrote for the post.
- **Research posts** also get a long-form **notes page** (a free Telegraph article, about 300 words)
  linked as "📖 Read the full notes".
- If the card cannot be drawn, the post goes out as text only; a slot is never lost.

**Sunday 10:00 AM: weekly cheat sheet.** A swipeable album of 4–6 cards that recaps the week, written only
from the lessons saved in `history.json` (no web research, so it cannot add facts the channel never
published). With fewer than four lessons that week, the slot posts the roundup instead.

**Interview prep and study notes (evening slots).** Swipeable albums of 3-5 cards, written only from the
lessons the channel already published in the last 14 days (no web research, so no new claims).

- **Interview prep:** each card is one interview question with a model answer outline (direct answer, how it
  works, trade-off) and a likely follow-up question.
- **Study notes:** goes deep on one theme (for example RAG evaluation): what it is, how it works, a worked
  example, common mistakes, what to try today.
- They look back at their own earlier sets, so a question or theme is not repeated.
- With fewer than 3 lessons lately, the slot posts a normal researched post instead (workflows for interview
  prep, research for study notes), so a slot is never lost. Run one any time with `--pillar interview` or
  `--pillar studynotes`.
- Both go through the same Approve / Regenerate / Skip preview, and the Instagram kit sends the cards as a carousel.
- **PDF:** the cheat sheet, interview prep and study notes are followed by a downloadable A4 PDF of the same cards
  (cover, one section per card, closing page with the channel link). It is built from the cards, so it adds no new
  words, uses the bundled fonts (static copies in `assets/fonts/`) and needs the `reportlab` package. If it cannot
  be built or sent, the album still goes out.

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
- Approval is always required. The repository variable `REQUIRE_APPROVAL` is ignored: setting it to
  `false` only adds a warning to the log and to the preview. `ADMIN_CHAT_ID` is needed for every real run.

Runner minutes: a quick tap costs a few minutes per post. If you never tap, each post holds a runner
for the full timeout, which could exceed the free minutes of a *private* repo (public repos are free).
Lower `APPROVAL_TIMEOUT_MIN` if that matters.

## Reliability: slot IDs and the ledger

GitHub often starts a scheduled run late, sometimes hours late, and sometimes not at all. So every slot has an
ID such as `2026-12-10-1000-IST`, and every real run writes one record for its slot to `ledger.json`
(committed with `history.json`): `started` → `awaiting_approval` → `publishing` → `published`, or `skipped`,
`expired`, `failed`, `missed`. Dry runs never touch it.

- **No double posts.** Before any work a run looks its slot up. A slot that is published, skipped or expired
  is not posted again. For a deliberate second post tick **extra_post** in *Run workflow* (or `--force`).
- **Approval timeout stays a skip.** An expired slot is never offered again by a scheduled run; only a run you
  start by hand offers it again.
- **Posting hours.** A *scheduled* run posts only between 09:30 and 23:30 IST. A cron that GitHub starts in the
  night posts nothing. Runs you start by hand are not limited.
- **Backup runs.** A second cron 40 minutes after each slot. If the slot is done it stops at once; if the first
  run failed before anything was sent, it tries once more.
- **Missed slots.** When a slot's window closes with no run, it is recorded as `missed` and you get one silent
  note in the admin chat. To post it anyway the same day: *Run workflow* with that slot picked.
- **Unclear sends.** If Telegram gave no answer while the post was being sent, the slot stays `publishing`, is
  not posted again, and you are asked to check the channel.
- **Saving.** `history.json`, `ledger.json` and `subscribers.csv` are saved even when a run fails, and merged
  entry by entry with the newest copy on GitHub before the push, so two writers never lose each other's lines.
- **Alerts.** Every failed or cancelled run sends one Telegram message to the admin: the failed step, the
  useful error lines (failing test names, the pip error), whether anything was published, and the run link.
  The last workflow step sends it (`autopost/runalert.py`, standard library only, so it works when installing
  the dependencies failed). A posting-step failure that `main.py` already reported is not sent twice (marker
  file). Credentials are blanked out of every alert, `main.py`'s own included (`autopost/redact.py`).
  The **Autopost watchdog** workflow sends the alert instead when the run could not: the checkout failed (the
  alert step needs the code), the runner was lost, the job timed out, the alert could not be sent, or the run
  failed before any step started. It works only from the default branch. Nothing is retried or re-posted by an
  alert.
- **Cancelling a run** stops `main.py` at once (it is started with `exec`, so GitHub's stop signal reaches it). A
  slot not yet publishing is recorded as `failed` ("Run cancelled"); a slot already `publishing` or `published`
  keeps that status, and nothing more is sent to the channel.
- Each published post's `message_id` is saved in `history.json` (its link is `t.me/<channel>/<message_id>`).

```powershell
python main.py --ledger-report
```

prints the slots of the last 7 days with their status and how late each run started. `LEDGER_PATH` overrides
the file location.

### Late GitHub crons and the external scheduler (P1.2c)

In December 2026 GitHub delivered every scheduled event 15 to 17 hours after its cron time
(`preview/cron-delay-root-cause.md`). Two parts fix that:

- **Late events post nothing (Option A, `autopost/eventslot.py`).** A cron run reads its cron from the event
  payload and works out which slot and which day it was meant for (`30 4` and `10 5` = 10:00, `30 8` and `10 9`
  = 14:00, `30 13` and `10 14` = 19:00 IST). It goes ahead only if it arrived at most 90 minutes late (and at
  most 10 minutes early) and before the slot's window closed, measured when `main.py` starts (so checkout,
  install and tests count). Otherwise it logs "… arrived … late (limit 90 min); ignored. Nothing to do.",
  records slots whose window closed with no run as `missed` (one silent note), and ends successfully. A late
  event never takes a later day's slot (one almost exactly a day late looks like the next day's on-time event
  and counts as that one; the ledger still allows one post per slot). A cron run whose payload cannot be read,
  or whose cron is not one of the six, fails, so you get the failure alert.
- **On-time runs (Option B, `scheduler/`).** A free Cloudflare Worker calls *Run workflow* through the GitHub
  API at 10:00, 14:00 and 19:00 IST, and again 15 minutes later, with the input `scheduled_slot`. Such a run is
  checked the same way and is treated like a scheduled run (posting hours, no second offer of an expired slot,
  the retry limit, no "already handled" note). The ledger turns the second trigger into a no-op. It starts as a
  dry run until `LIVE` is switched on. Setup, token rotation and rollback: [scheduler/README.md](scheduler/README.md).

- **The gate job.** The workflow's first job (`gate`, standard library only, no secrets) runs the same check
  before the posting job joins its one-at-a-time queue. A late run that has nothing to record ends there in
  seconds, so it can never replace or delay an on-time run waiting in the queue. If the gate fails for any
  reason, the posting job runs and decides by itself, as before.

The GitHub crons stay as they are, as backup monitors: their late runs post nothing but still report missed
slots. A run you start by hand without `scheduled_slot` works exactly as before. `scheduled_slot` is for the
Worker; leave it at `none`.

## Curriculum and lesson posts (P1.1, P1.2a)

`curriculum.json` is the channel's learning plan:
- three levels (Beginner, Intermediate, Advanced) and topic categories with subtopics;
- three learning paths, and numbered series on two tracks: LEARN (tutorials) and BUILD (code and project steps);
- for each lesson: a title, level, the reader's problem, an objective, an outcome, the concepts to cover, one to
  three mistakes to warn about, prerequisites and official source domains.

The number of lessons is never written down; it is counted from the series. Within a series, part N needs part
N-1. A lesson can also need lessons from other series and other paths. A lesson never needs a harder level, and
prerequisites can never form a cycle. `autopost/curriculum.py` checks all of this, and the test step runs that
check on every run, so a broken edit stops the run before anything is drafted.

**The weekly plan is not in effect yet.** Each run picks its post type with `autopost/schedule.py` (P1.2c-1):
- while `weekly_plan.status` is `proposed` (today), or when the curriculum cannot be read, it uses the legacy
  `SLOT_SCHEDULE` in `autopost/pillars.py`, exactly as before, so no scheduled slot is a lesson;
- once the status is `live`, it uses the plan's format for that weekday and slot (`tutorial` → `lesson`, `build` →
  `build`, the other formats name their pillar). How a bad entry falls back depends on where it is caught:
  - an entry the curriculum check rejects (an unknown format, pillar or track, a missing day, a day with the wrong
    number of entries) makes the whole curriculum unreadable, so every slot uses the legacy table, with a warning;
    the test step also fails on it, so a real run stops before posting;
  - an entry the check accepts but the engine cannot use (for example a `slots` list that is not 10:00, 14:00,
    19:00, or a track that no single post type runs) uses the legacy table for that slot only, with a warning;
- a pillar chosen by hand (`--pillar`, the workflow's `pillar` input) always wins, as before. Missed slots in the
  ledger are labelled with the same choice.

Switching the status to `live` is a separate, approved activation step (P1.2c-2). Undoing it is a revert of that
one-line commit; the next run then uses `SLOT_SCHEDULE` again.

Two read-only tools help review it before then:

```powershell
python main.py --week-preview
```

prints the next 7 days' 21 slots (or from `--week-start YYYY-MM-DD`): the CURRENT post type (what runs really use)
next to the HYPOTHETICAL LIVE one (what the plan would schedule if live), any missing or invalid plan entry and its
legacy fallback, the run-time fallback rule of each slot, the posts per pillar in both, and which lesson each track
would pick now. The HYPOTHETICAL LIVE column is always shown; `--assume-live` only adds a banner saying it reads the
plan as live in memory only, and CURRENT still follows the real status. `curriculum.json` is never changed. It reads
`curriculum.json`, `history.json` and `ledger.json`, writes nothing, sends nothing, calls no model and searches
nothing. Exit code 1 means the plan has a missing or invalid entry.

```powershell
python main.py --domain-preflight
```

is the official-domain pre-flight check for activation: one Tavily search per lesson (the same search a lesson run
makes, limited to the lesson's official domains), and a pass when at least one result is on those domains.
`--preflight-limit N` checks only the first N lessons. It needs only `TAVILY_API_KEY` and spends one search per
lesson; it reads no page, writes nothing and sends nothing. Exit code 1 means a lesson failed.

### Lesson posts (P1.2a: built, not yet switched on)

Two post types teach the curriculum: `lesson` (📘 LEARN, a tutorial) and `build` (🛠️ BUILD, one project step). They
run only when chosen (`--pillar lesson|build`, or the workflow's `pillar` input), and:
- **while `weekly_plan.status` is `proposed`, only dry runs work.** A real run stops with "lesson posts start when
  the weekly plan is live" and exit code 2, before the ledger is touched;
- **a real lesson run publishes only from GitHub Actions** (`GITHUB_ACTIONS=true` with an event name). Anywhere
  else it stops with "lesson posts publish only from GitHub Actions";
- there is no input that names a lesson: `autopost/lessons.py` picks the track's next lesson (the active series
  first, then file order; every prerequisite published; a lesson that may already be in the channel is never
  offered). A lesson skipped or left to expire twice in 14 days is parked for 7 days. When nothing is eligible,
  or no official source is found, the slot runs the fallback pillar (LEARN → workflows, BUILD → repos) and the
  preview says why;
- sources come only from the lesson's official domains. A docs URL may be cited again only within its own series,
  at most 3 times, when fewer than 2 unseen official pages were found;
- the caption has a title, series, part and level set by code, and a "📖 Read the full lesson" line. The full lesson
  (400 to 700 words) is sent to the admin as `lesson-page.html` with the preview. **The Telegraph page is created
  only after Approve**; if the post is then not sent, the page is edited to "This lesson was not published.";
- model-written code is never run. Code appears only on the page, labelled "Illustrative: not run", and BUILD
  captions say so;
- Approve / Regenerate / Skip and "timeout = skip" are unchanged. Before the send the lesson is claimed on GitHub
  (one claim per lesson) and the state is checkpointed; if either cannot be confirmed, nothing is sent.

### Resolving a lesson by hand (laptop only)

If a lesson send was uncertain or its claim was left open, that lesson and everything after it wait. When a run
finds an open conflict in a lesson's claim record, it tells the admin once (one message per lesson, listing the keys
exactly as `--acknowledge-conflict` takes them). Check the channel, then record what you found:

```powershell
python main.py --resolve-lesson zero-03 --owner <token> --published 123
```

```powershell
python main.py --resolve-lesson zero-03 --owner <token> --not-published
```

Without `--yes` it only prints a preview. With `--yes` it makes one commit with your own git identity on top of
the fetched `main` and pushes it without force; if GitHub moved on, nothing is written and you run it again. Other
forms: `--confirm-not-published`, `--acknowledge-conflict KEY [--primary M]`, `--recover KEY`, and `--quarantine`
for the quarantine record. It sends nothing to Telegram, needs no bot credential and is never run by a workflow.

```powershell
python main.py --curriculum-report
```

prints:
- each series as active, queued, blocked (with the missing lesson) or completed, for both tracks;
- each path's progress. Lessons count as done once posts record a `lesson_id`;
- the subtopics of the posts of the last 7 and 30 days, with repeated topics. They are matched by keywords, so
  they are approximate, and marked PRELIMINARY while the history is shorter than the window;
- the weekly plan (its status, whether it is in effect) and its content mix.

It needs no credentials, makes no network call and writes no file. `CURRICULUM_PATH` and `HISTORY_PATH` override
the file locations. To add a series, add it to `series` and to one path in `paths`, then run the tests.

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

## SVG cards

For regular posts (repos, workflows, research, roundup) Claude designs the info card as an SVG: glow background,
highlighted title words, icon circles, coloured step panels, a flow strip, a code panel and a "Try it" bar. The
`resvg-py` package turns it into the 1080×1350 PNG (it needs no system libraries). It is one extra Claude call
per post, a few cents.

Claude writes the layout, but code checks every SVG before it is used, with one retry that lists the problems:

- it is plain SVG at 1080×1350 (no scripts, images, links or transforms);
- every piece of card text is in it and no other words are, so nothing is invented;
- every line of text fits inside the card and inside its panel, measured with the real fonts.

If it still fails, or anything goes wrong (including the renderer), the standard Pillow card is used and the
approval preview says why. The cheat sheet, interview prep and study-notes albums, and the wide LinkedIn/X card,
keep the standard cards. Set `SVG_CARDS=false` to turn SVG cards off.

## Brand configuration (`brand.json`)

`brand.json` at the repository root holds the channel's visual identity: handles and the channel link, font files
and families, the logo path, footer texts, and the colours of the Telegram cards (pillar accents, background, text,
step colours), the album PDF and the reels. `autopost/brand.py` loads and checks it; the card, SVG-card prompt,
image prompt, PDF and reel code read their values from there instead of keeping their own copies. The Telegram
cards and the reels are separate profiles because they are different designs. A missing or broken `brand.json`
stops the run with a clear error (the test step fails before any post), rather than drawing cards with made-up
colours.

Each new `history.json` entry also records `image_source`: `svg` (Claude-designed card), `card` (standard card),
`album` (album cards), or `text` (no picture). Polls have none, and older entries simply lack the field.

## Design engine preview (P1.3-1a, offline)

`autopost/design/` is a code-built design system for post cards. A **DesignSpec** (JSON, checked against a
schema) picks an archetype (steps, workflow, code spotlight, comparison, typographic), a variant, one of eight
palettes from `brand.json` (`design.palettes`, five dark and three light) and a few style options. It never holds the post's
words: every block refers to approved card text, so nothing can be invented. The engine measures the text with the
same font files resvg draws with, lays the card out, and runs Visual QA (overflow, overlap, safe margins,
container fit, contrast, minimum font size, glyph coverage, every text present exactly once, brand handle and
footer, SVG safety, and a post-render check that ink only lands where text was laid out). A layout that fails QA
is never used: smaller type, a variant without the optional extras, another variant or another archetype is tried.

The pipeline does **not** use it yet: posts are made exactly as before. To look at it:

```bash
python -m autopost.design --preview          # dark palettes; add --light for all eight
```

This writes `preview/p13-1a/` (ignored by git): every stored card designed in order by the rule-based picker
(`feed.png`), one contact sheet per palette with every layout (`matrix_<palette>.png`) and `summary.json`.

### Creative Director (P1.3-1b-1 offline; P1.3-1b-2a client behind a flag)

`autopost/design/director.py` turns one injected "Director" reply into a checked DesignSpec: the reply is a small JSON
`DirectorChoice` (layout, palette, mood, type scale, emphasis) from fixed lists (`mood` records the intended direction and limits the
background; it does not change the drawing yet), Python validates it, applies the variety
rules (no repeated archetype or palette, no archetype three times in six, no rejected design repeated) and expands it; the
engine still draws and QA-checks it. Any problem, including an oversized reply or input, falls back to the rule-based design.
P1.3-1b-2a adds the Anthropic-backed client (`anthropic_client.py`: structured output, no retries, typed errors), a conservative budget
(`budget.py`: a verified price allowlist; hard ceilings of 1 call per draft, 4 per run, 2,000 output tokens, $0.15 per run and a 30 s overall deadline) and a pipeline step
(`design_step.py`). It is **off by default** and has two switches: `DESIGN_ENGINE` (`1`, `true`, `yes` or `on`) is needed for any
run and enables it in a dry run; a live run also needs `DESIGN_ENGINE_LIVE` set the same way (on its own it does nothing). Every
post still waits for the admin's approval, and any Director failure falls back to the rule-based or standard card. The workflow
passes neither variable yet, so production is unchanged. Live evaluation calls were made only by the separate evaluation runner,
under its own key and budget; the pipeline has made none. Turning it on anywhere needs separate approval. Details:
[docs/design-director.md](docs/design-director.md).

## Stronger sources

Search results only give a short snippet each, so before drafting a regular post (not the roundup) the bot:

1. asks Claude to rank the candidates for usefulness to builders (primary sources, something new, a clear technical
   detail; hype, listicles and press releases rank last);
2. reads the top four in full: a GitHub repo's README directly, any other page through Tavily's `extract`;
3. puts those first in the research material marked `FULL TEXT`, and tells the drafter to prefer them and use
   their real details (how it works, steps, commands, numbers).

It is one short extra Claude call and a few page reads. Any failure leaves the search results as they were, so a
post is never lost. Set `DEEP_SOURCES=false` to turn it off.

## Reels (Instagram)

```powershell
python main.py --reel              # 3 posts; add --reel-count 2..5, or --no-send to only save the file
```

Builds a short vertical video (1080x1920, about 25 to 35 seconds for three posts) from the newest published posts
that have a link and lessons, in the style of explainer reels: a spoken voiceover with word-by-word captions, a
1/3, 2/3, 3/3 progress tracker, a repo card, a counting star number (or the takeaway in big text), then point rows
and a typed terminal command, and a "send this / follow" ending.

- Tool posts come first and at most one article is added, because repo cards with stars and a command look best.
- Made for how reels are watched: the title is readable on the first frame and the first item starts within about
  3 seconds; each item has two beats so something changes every few seconds; and everything stays inside
  Instagram's safe area (clear of the top 270 px, the bottom 460 px and the side edges, where the app draws its
  own buttons and caption).

- Claude writes the script from the posts' saved facts. Code checks it (lengths, no number that is not in the
  facts) and supplies the exact bits itself: repository names, star counts, language, license (from the GitHub API)
  and the command shown on screen, so the video cannot invent a statistic. One retry lists any problems.
- The voice is a free Microsoft neural voice (edge-tts), `en-US-AvaMultilingualNeural` at natural speed. Set
  `REEL_VOICE` to use another, e.g. `en-US-BrianMultilingualNeural` or `en-IN-NeerjaExpressiveNeural`.
- A cover image is saved next to the video (`...-reel-cover.png`): the title, the items and the handle, kept in the
  middle so the profile grid's crop does not cut them. Pick it as the cover when you post.
- The MP4 is saved in `reels/` (git-ignored), sent to the admin chat with the cover, and the Instagram caption follows as a
  tap-to-copy message. You post it on Instagram by hand and add trending audio there if you like.
- Needs Python 3.12 and `ffmpeg` on the PATH (and `edge-tts`, `resvg-py`, from `requirements.txt`). Rendering takes a few minutes
  because every frame is drawn, so it runs on request from your PC, not in the scheduled runs.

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

## Posts made by hand (Telegram studio skill)

For one-off packages (a carousel, notes PDF, HTML explainer, quiz) Claude can build them on request with the
`agenticai-telegram` skill into `telegram/` (git-ignored) and post them only after you approve that package.
Afterwards record the post, so the bot does not repeat the topic or link:

```powershell
python main.py --record-manual --headline "RAG in 5 cards" --url https://example.com/source
```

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

## Setup

1. Create a bot with `@BotFather`, add it to your channel as an **admin with permission to post**.
2. Open the bot in Telegram and press **Start** (a bot can't message you until you do), then get your
   numeric user id (e.g. from `@userinfobot`).
3. The bot must not have a webhook set (webhooks and `getUpdates` are mutually exclusive).
4. In the GitHub repo, add these **Actions secrets**: `ANTHROPIC_API_KEY`, `TAVILY_API_KEY`,
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` (e.g. `@AgenticAIGenAI`), `ADMIN_CHAT_ID`.
   Optional **variable**: `APPROVAL_TIMEOUT_MIN`. (`REQUIRE_APPROVAL` is ignored: approval is always on.)
5. Push the repo. The workflow runs daily at 10:00 AM, 2:00 PM and 7:00 PM IST (04:30, 08:30 and
   13:30 UTC), with a backup run 40 minutes after each, and commits `history.json`, `ledger.json` and
   `subscribers.csv`.
6. Trigger it manually first: **Actions → Autopost → Run workflow** (defaults to a dry run).

## Run locally

The project supports **Python 3.12 only** (see `.python-version`; the Autopost and Tests workflows both use 3.12).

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
- The cards never garble text: the standard card is drawn by code and the SVG card is checked against the post's text. Each has a highlighted title, coloured step
  panels with icons, an optional flow diagram for pipelines, a code panel and a yellow "Try it" bar. Icons come
  from the bundled Material Icons font (Apache 2.0, licence in `assets/fonts/`). The model picks icon names from
  a fixed list in `autopost/icons.py`; an unknown icon, flow or highlight is dropped and the card still draws.
  If the richer layout cannot fit long content at a readable size, the simpler layout is used.
