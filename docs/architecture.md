# Architecture

How one scheduled run turns into a published Telegram post. Mermaid renders on GitHub.

## Run flow

```mermaid
flowchart TD
    subgraph TRIG["Triggers (GitHub Actions)"]
        C1["Cron 10:00 IST"] --> W
        C2["Cron 14:00 IST"] --> W
        C3["Cron 19:00 IST"] --> W
        M["Manual: Run workflow"] --> W
        W["autopost.yml<br/>concurrency: autopost, 90 min"]
    end

    W --> MAIN["main.py<br/>slot + weekday -> content pillar"]
    MAIN --> GROW["Growth log<br/>subscribers.csv"]
    MAIN --> KIND{"Pillar type"}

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
    APPROVE{"Approval on?"}
    APPROVE -->|"yes"| REVIEW["Preview to admin chat<br/>Approve / Regenerate / Skip"]
    APPROVE -->|"no, after 30 Dec"| PUB
    REVIEW -->|"Approve"| PUB["Publish to channel<br/>@AgenticAIGenAI"]
    REVIEW -->|"Regenerate"| DRAFT
    REVIEW -->|"Skip or timeout"| HIST

    PUB --> HIST["history.json<br/>(headline, URLs, lesson, card)"]
    PUB --> IG["Instagram kit to admin chat<br/>card file + caption"]
    PUB -->|"Sunday am"| SHARE["Sharing kit to admin chat<br/>LinkedIn / X / Reddit + wide card"]

    HIST --> COMMIT["Commit history.json, subscribers.csv<br/>(rebase + retry push)"]
    GROW --> COMMIT
```

## External services

```mermaid
flowchart LR
    BOT["Autopost bot<br/>GitHub Actions runner"]
    BOT <-->|"drafting, vision check"| ANTH["Anthropic API<br/>claude-sonnet-5-5"]
    BOT -->|"search"| TAV["Tavily"]
    BOT -->|"notes pages"| TPH["Telegraph API"]
    BOT <-->|"send, buttons, poll, pin"| TG["Telegram Bot API"]
    TG --> CH["Channel subscribers"]
    TG --> ADM["Admin chat<br/>previews, kits, alerts"]
    ADM -.->|"manual posting"| SOC["Instagram, LinkedIn, X, Reddit"]
    BOT -->|"commit logs"| REPO["GitHub repo<br/>history.json, CSV logs"]
```

## Modules

| Area | Files |
|---|---|
| Entry and config | `main.py`, `autopost/config.py`, `autopost/pillars.py` |
| Research | `autopost/research.py` |
| Source ranking and full reads | `autopost/selection.py` |
| Drafting | `autopost/drafter.py`, `caption.py`, `cheatsheet.py`, `poll.py`, `validate.py` |
| Images | `svgcard.py`, `card.py`, `icons.py`, `imageprompt.py` |
| Delivery | `publisher.py`, `approval.py`, `notes_page.py`, `notespdf.py` |
| Growth and earning | `growth.py`, `affiliates.py`, `instagram.py`, `sharing.py`, `starthere.py` |
| State | `history.json`, `subscribers.csv`, `affiliates.json` |
