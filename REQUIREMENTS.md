# Project Requirements: Telegram Channel Automation Bot
**Channel Name:** Agentic AI & Gen AI | Tools & Workflows  
**Goal:** Fully automate deep research, content drafting, deduplication, and publishing of high-utility AI posts to rapidly grow organic Telegram subscribers.

---

## 1. Core Objectives & Growth Strategy
* **Target Audience:** AI engineers, developers, founders, and technical learners looking for practical, actionable resources rather than surface-level news hype.
* **Primary Growth Metric:** Organic subscriber growth via **message forwarding** (users sharing posts to developer groups) and **Telegram Search SEO**.
* **Posting Cadence:** 1 to 2 high-signal posts per day on an automated schedule (e.g., 10:00 AM IST via GitHub Actions cron).

---

## 2. Rotating 4-Pillar Content Engine
The system must dynamically select the research query and post angle based on the day of the week:
1. **Monday & Thursday — Trending Open-Source AI Repos:**
   * Focus: Trending GitHub repositories, MCP servers, agent frameworks, or local LLM tools.
   * Include: What problem it solves, key technical features, install/usage command if relevant, and direct GitHub link.
2. **Tuesday & Friday — Agentic Workflows & System Prompts:**
   * Focus: Multi-agent architectures (LangGraph, CrewAI, AutoGen, Claude tool-use) or copy-pasteable system prompts and RAG/evaluation tips.
3. **Wednesday — Deep-Dive Research & Model Breakdown:**
   * Focus: New Generative AI model releases, benchmarks, or notable ArXiv papers summarized into 3 practical takeaways for builders.
4. **Saturday & Sunday — Weekly "Top 5 AI Breakthroughs" Roundup:**
   * Focus: A scannable weekend digest of the top 5 Agentic/Gen AI drops of the week (designed specifically to maximize weekend forwards).

---

## 3. Technical Architecture & Tech Stack
* **Language:** Python 3.12 (the only supported version; see `.python-version`)
* **Search / Research API:** Tavily Search API (`search_depth="advanced"`, filtering recent 2–3 days).
* **LLM Synthesis Engine:** Anthropic Claude API (`claude-3-7-sonnet-latest` or `claude-sonnet-4-6`).
* **Publishing API:** Telegram Bot API (`sendMessage` endpoint).
* **State / Deduplication Memory:** Lightweight JSON file (`history.json`) storing the last 50 published headlines/URLs so Claude never repeats a topic.
* **Hosting & Scheduler:** GitHub Actions (`.github/workflows/autopost.yml`) running on a daily cron schedule and committing updated `history.json` back to the repository.

---

## 4. Environment Variables / Secrets Required
* `ANTHROPIC_API_KEY` — Anthropic Console API key.
* `TAVILY_API_KEY` — Tavily free-tier Researcher API key (`tvly-...`).
* `TELEGRAM_BOT_TOKEN` — Telegram Bot API token from `@BotFather`.
* `TELEGRAM_CHANNEL_ID` — Public channel `@username` (e.g., `@AgenticAIGenAI`).
* `ADMIN_CHAT_ID` *(Optional for Phase 2)* — Personal Telegram user ID for 1-tap approval previews.

---

## 5. Strict Formatting & Output Rules for Claude
Every generated post must adhere to these constraints:
1. **Zero Conversational Filler:** Output ONLY the ready-to-publish Telegram post text. Never include intros ("Here is your post") or outros.
2. **Telegram HTML Only:** Use strictly valid Telegram HTML tags (`<b>`, `<i>`, `<code>`, `<pre>`, `<a href="URL">`). **Never** use Markdown syntax (`**`, `##`, or `[text](url)`), which breaks Telegram's HTML parser.
3. **Length & Scannability:** Keep posts concise (**180 to 240 words**) so they fit cleanly on a mobile screen without triggering "Read More" truncation.
4. **Standard Post Structure:**
   * Hook Emoji + `<b>BOLD, SPECIFIC HEADLINE</b>`
   * 2-line clear summary of what the tool/paper does
   * 3 bullet points (`•`) with concrete technical details
   * Direct link: `🔗 <a href="OFFICIAL_URL">Check it out here</a>`
   * Growth footer: `📲 Forward to an AI builder | Join @AgenticAIGenAI`

---

## 6. Roadmap & Future Enhancements (Phase 2)
* **Human-in-the-Loop Approval:** Send the drafted post to `ADMIN_CHAT_ID` with inline keyboard buttons (`✅ Approve & Publish` / `🔄 Regenerate` / `❌ Skip`) before posting to the public channel.
* **Auto-Generated Visuals:** Generate clean architecture diagrams or header cards for weekend roundups.
