# Architecture

How one scheduled run turns into a published Telegram post. Mermaid renders on GitHub.

## Run flow

```mermaid
flowchart TD
    subgraph TRIG["Triggers (GitHub Actions)"]
        C1["Cron 10:00 IST"] --> W
        C2["Cron 14:00 IST"] --> W
        C3["Cron 19:00 IST"] --> W
        BK["Backup crons<br/>40 min after each slot"] --> W
        M["Manual: Run workflow"] --> W
        W["autopost.yml<br/>concurrency: autopost, 90 min"]
    end

    W --> MAIN["main.py<br/>slot + weekday -> content pillar"]
    MAIN --> GATE{"Ledger (ledger.json):<br/>slot ID already handled,<br/>or a night-time cron?"}
    GATE -->|"yes"| STOP["Post nothing<br/>(missed slots noted to admin)"]
    GATE -->|"no"| GROW["Growth log<br/>subscribers.csv"]
    GATE -->|"no"| KIND{"Pillar type"}

    KIND -->|"repos / workflows / research / roundup"| RES["Tavily research<br/>unseen URLs only, backup key"]
    KIND -->|"Sunday am, evening slots"| CHEAT["Cheat sheet, interview prep,<br/>study notes + PDF from saved lessons"]
    KIND -->|"Sunday pm"| POLL["Poll: survey or quiz"]

    RES --> PICK["Rank candidates, read the best<br/>in full (selection.py)"]
    PICK --> DRAFT["Claude drafts JSON<br/>(drafter.py)"]
    DRAFT --> BUILD["Code builds Telegram HTML<br/>validate + retry up to 3x"]
    CHEAT --> BUILD
    BUILD --> EXTRAS["Extras, all best-effort"]

    subgraph EX["Extras"]
        N["Telegraph notes page<br/>(research posts)"]
        A["Affiliate link<br/>(affiliates.json)"]
        CARD["Info card: Claude-designed SVG,<br/>checked, else Pillow card"]
    end
    EXTRAS --- N
    EXTRAS --- A
    EXTRAS --- CARD

    EXTRAS --> APPROVE
    POLL --> APPROVE
    APPROVE["Approval (always required)"]
    APPROVE --> REVIEW["Preview to admin chat<br/>Approve / Regenerate / Skip"]
    REVIEW -->|"Approve"| PUB["Publish to channel<br/>@AgenticAIGenAI"]
    REVIEW -->|"Regenerate"| DRAFT
    REVIEW -->|"Skip or timeout"| HIST

    PUB --> HIST["history.json<br/>(headline, URLs, lesson, card)"]
    PUB --> IG["Instagram kit to admin chat<br/>card file + caption"]
    PUB -->|"Sunday am"| SHARE["Sharing kit to admin chat<br/>LinkedIn / X / Reddit + wide card"]

    HIST --> COMMIT["Save history.json, ledger.json, subscribers.csv<br/>(always runs; merged entry by entry, then pushed)"]
    STOP --> COMMIT
    GROW --> COMMIT
```

## External services

```mermaid
flowchart LR
    BOT["Autopost bot<br/>GitHub Actions runner"]
    BOT <-->|"drafting, SVG cards"| ANTH["Anthropic API<br/>claude-sonnet-5-5"]
    BOT -->|"search"| TAV["Tavily"]
    BOT -->|"notes pages"| TPH["Telegraph API"]
    BOT <-->|"send, buttons, poll, pin"| TG["Telegram Bot API"]
    TG --> CH["Channel subscribers"]
    TG --> ADM["Admin chat<br/>previews, kits, alerts"]
    ADM -.->|"manual posting"| SOC["Instagram, LinkedIn, X, Reddit"]
    BOT -->|"commit logs"| REPO["GitHub repo<br/>history.json, ledger.json, CSV logs"]
```

## Modules

| Area | Files |
|---|---|
| Entry and config | `main.py`, `autopost/config.py`, `autopost/pillars.py` |
| Research | `autopost/research.py` |
| Source ranking and full reads | `autopost/selection.py` |
| Drafting | `autopost/drafter.py`, `caption.py`, `cheatsheet.py`, `poll.py`, `validate.py` |
| Images | `svgcard.py`, `card.py`, `icons.py`, `imageprompt.py`; brand values from `brand.py` (reads `brand.json`) |
| Design engine (offline, P1.3-1a) | `autopost/design/`: DesignSpec schema (`spec.py`), measuring (`measure.py`), layout (`components.py`, `archetypes.py`, `engine.py`), Visual QA (`qa.py`), SVG/PNG (`svgout.py`, `raster.py`), rule-based picker (`fallback.py`), Telegram adapter (`telegram.py`); palettes in `brand.json` `design`. Not used by the pipeline yet; preview with `python -m autopost.design --preview` |
| Creative Director (P1.3-1b-1, offline) | `autopost/design/director.py`: typed `DirectorInput` / `DirectorChoice`, validation with explicit size limits, variety rules, expansion to a DesignSpec (`mood` is recorded and limits the background only; the engine does not draw differently by it yet), rule-based fallback, injectable `DirectorClient`. See `docs/design-director.md` |
| Director client, budget and flag (P1.3-1b-2a) | `anthropic_client.py` (`AnthropicDirectorClient`: structured output, `max_retries=0`, 30 s timeout, typed errors), `budget.py` (price allowlist, whole-request input bound, reserve-then-settle in `Decimal`, hard ceilings 1 call per draft / 4 per run / 2,000 output tokens / $0.15 / 30 s overall deadline), `design_step.py` (`DESIGN_ENGINE`, strictly OFF by default; in a live run it also needs `DESIGN_ENGINE_LIVE`, otherwise it is ignored; called from `main.py` before the SVG card; approval stays mandatory and every failure falls back). The workflow passes neither variable, so production is unchanged while the flags are off. See `docs/design-director.md` |
| Delivery | `publisher.py`, `approval.py`, `notes_page.py`, `notespdf.py` |
| Growth and earning | `growth.py`, `affiliates.py`, `instagram.py`, `sharing.py`, `starthere.py` |
| Reliability | `ledger.py` (slot IDs, execution ledger), `statefiles.py` (merge before push), `alerts.py`, `runalert.py` (run failure alert; `autopost-watchdog.yml` backs it up), `redact.py` (blanks credentials in alerts) |
| Curriculum and lessons | `curriculum.py` reads `curriculum.json` (levels, topics, paths, series, lessons, weekly plan, status `proposed`); `lessons.py` (next lesson, parking, `ensure_publishable`, official-source search, narrow URL reuse); `lessondraft.py` (LEARN/BUILD drafts and checks); `notes_page.py` (lesson page, created only after Approve, stubbed if not sent). Read only by `lesson`/`build` runs, which are dry-run only until the plan is live |
| Lesson claim and recovery | `claim.py` (lesson claim and pre-send checkpoint on GitHub), `gitops.py`, `ledgerdoc.py`, `ledgerio.py`, `lessonrec.py` (claim records), `evidence.py` (bounded scanner for malformed items), `resolve.py` (`--resolve-lesson`, laptop only) |
| State | `history.json`, `ledger.json`, `subscribers.csv`, `affiliates.json`; `curriculum.json` (hand-edited, never written by a run) |
