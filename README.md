# WeSeek

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>A lightweight, privacy-first, physically isolated WeChat AI companion &amp; group assistant powered by DeepSeek Flash + V4 Pro</strong>
</p>

WeSeek is a self-hosted multi-group and private-chat AI assistant engineered for **2 vCPU / 2 GB RAM** servers (or a local home machine). Designed to feel like a natural, sharp, unscripted friend rather than a rigid customer-service bot, WeSeek combines fast DeepSeek Flash routing and multimodal preprocessing with DeepSeek Pro deep web-backed reasoning—delivering **strict physical per-chat memory isolation, dual-mode WeChat plain-text formatting, open-access academic PDF fetching, automatic `.docx` briefing generation, context-aware follow-up replies without `@`, native quote replies, per-chat scheduled reminders, human-like outbound pacing, and a built-in zero-risk local web sandbox**.

---

## Key Features

- **Strict Physical Isolation (Zero Cross-Chat Leakage)**: Every chat session runs its own independent async `SessionWorker`, isolated `data/sessions/{session_id}/memory.db` (SQLite WAL + FTS5), and separate `stickers/`, `media/`, `library/`, and `reminders` tables. No cross-database reads ever occur.
- **Dual-Model Routing + Deep Web Grounding**:
  - Everyday banter routes to `deepseek-flash` for low-latency, low-cost short replies and stickers.
  - Complex Q&A, local restaurant discovery, product comparisons, academic/exam study, policy/medical lookups, and forwarded link verification automatically escalate to `mode="task" + need_pro + need_search` (Flash searches/reads URLs into grounded facts → Pro reasons deeply), with a natural lightweight acknowledgment sent beforehand.
- **De-Scripted Native Persona + Dual-Mode WeChat Formatting**:
  - Slim, lightweight prompts release DeepSeek's natural, sharp, dry-witted tone instead of stiff roleplay scripts or robotic customer-service closers.
  - Automatically separates casual chat (short relaxed lines) from serious tasks (clean paragraphs, `【Headings】`, `· ` bullets, stripping raw Markdown `**`/`###`/`[1][2]`).
- **Controlled File & Academic Tools (Zero Shell / Zero Arbitrary Path Access)**:
  - Queries open academic APIs (**OpenAlex**, **arXiv**, **Europe PMC**) and auto-downloads Open Access PDFs (`≤ 15 MB`, 20s timeout, temp-deleted right after send) when available.
  - Generates well-formatted `.docx` study guides, notes, or comparisons on demand (or automatically when structured task output exceeds 500 chars) via `python-docx`.
  - Per-session read-only `library/` folder with strict path-traversal protection.
- **Context-Aware Replies & Per-Chat Reminders**:
  - **Hot-conversation window** (120s for normal groups / 90s for family groups) lets members follow up naturally without repeating `@`, while staying quiet during member-to-member chatter.
  - **Smart native quotes**: automatically attaches WeChat native `quote` metadata when new messages arrive before the bot finishes replying.
  - **WeChat Channels honesty**: extracts card titles/authors from Channels cards without downloading video streams—never hallucinates video frames.
  - **Isolated scheduled reminders**: supports one-time, daily, and weekly recurring reminders via natural language, with native `@` pings that bypass quiet hours.
- **Three Pluggable WeChat Adapters (Official PC WeChat Recommended)**:
  - **`wxauto` (Recommended Low-Risk Mode)**: Drives the **official Tencent-signed Windows PC WeChat `4.1.8.x` client** via Windows UIAutomation (`wxauto4`)—**zero reverse-engineered protocol, zero DLL hooks**. Features automatic `v4_session_poll` multi-chat sidebar polling (bypassing the free-edition 1-chat subwindow limit without spawning extra Qt windows), automatic Windows `Narrator\NoRoam\RunningState=1` UIA unlock, and verified operation even on **2 vCPU / 2 GB RAM Windows Server** (with a 4 GB fixed PageFile). See [docs/windows_wxauto_setup.md](docs/windows_wxauto_setup.md).
  - **`mock_web`**: Built-in zero-risk local WeChat-style web sandbox for 2-minute local testing without any WeChat account.
  - **`agent_wechat` (Optional / Legacy Linux Mode)**: Supports `thisnick/agent-wechat` HTTP/SSE contract (`read + send + media` least privilege).
- **Autonomous Sticker Hunter & Collector**:
  - Passively collects incoming group stickers into each session's isolated `stickers/` store (SHA-256 deduplicated, zero extra LLM cost, disabled for family groups).
  - Hunts fresh memes on demand (`@bot find some cat stickers`) or daily at 15:20 UTC+8, filtered by SSRF/DNS checks, aspect/size rules, and DeepSeek Flash vision quality screening.
- **Human-Like Outbound Pacing & Production Safety Guardrails**:
  - **Randomized human typing cadence**: jittered typing delays, multi-chunk pauses (`2.0–6.5s` for task replies, `1.2–3.6s` for chat), randomized sticker/file delays, and a mandatory `1.2–2.2s` minimum anti-burst gap between outbound API calls.
  - **Official WeChat security-alert circuit breaker**: monitors official `weixin` / `微信团队` notices and immediately hard-locks outbound traffic + pushes an urgent alert if any security restriction notice arrives.
  - **Least privilege & resilience**: dual-level `OUTBOUND_MODE` (default `off`), one-click emergency mute, daily soft/hard budget circuit breakers, 6-category PII redaction, and loopback-only (`127.0.0.1`) admin binding.
- **Clean Open-Source Core + Private Override Layer**: Decouple your private personas and nicknames via `PROMPTS_OVERRIDE_DIR` (`prompts_custom/`, gitignored) and `profile_type` (`couple` / `family` / `friends` / `private`) so you can pull upstream updates without leaking personal config.

---

## Architecture

```mermaid
flowchart LR
    WX["WeChat / Local Sandbox\nOfficial PC WeChat (wxauto4 UIA)\nor agent-wechat / MockWebAdapter"] -->|"Events / Poll"| OR["BrainOrchestrator\nPhysical isolation by session_id"]
    OR --> W["SessionWorker\nDebounce / msg_id dedup / Version check"]
    W --> RT["MessageRouter\nFlash lightweight router + Hot window"]
    RT --> RP["ReplyResponder\nFlash search/URL + Pro reasoning\n+ Dual-mode WeChat sanitizer"]
    RP --> FT["ControlledFileTools & StickerHunter\nOA Paper PDF / Word(.docx) / Read-only library / Stickers"]
    W --> RM["ReminderController & 30s Scheduler\nPer-session DB reminders + Native @"]
    W --> GATE["Unified Outbound Gate\nOUTBOUND_MODE / Emergency mute / Budget / Rate limit / Human pacing"]
    GATE --> WX
    W <--> DB[("Isolated memory.db\nL1/L2/L3 + FTS5 + reminders")]
    GATE <--> GM[("global_meta.db\nUsage ledger / Alerts / Cursors")]
    WEB["Local Admin & Sandbox UI\n127.0.0.1:8080"] <--> OR
```

See [docs/architecture.md](docs/architecture.md) for full data-flow details.

---

## Measured Footprint (2 vCPU / 2 GB RAM)

Measured in Docker Compose (`agent-wechat-native v4.13.0` + `bot-brain`):

| Service | `mem_limit` | Steady-State RAM | Notes |
| :--- | :--- | :--- | :--- |
| `bot-brain` (Python 3.12 + FastAPI + SQLite) | `512m` | ~80–130 MiB | Zero heavy local ML deps; single-concurrency `ffmpeg` on demand |
| `agent-wechat-native` (Rust daemon) | `256m` | ~25–75 MiB | Bound strictly to `127.0.0.1:6174`; zero public ports |
| **Total** | **768m cap** | **~110–200 MiB** | Leaves ample headroom on 2 GB RAM; idle CPU < 5% |

---

## 2-Minute Zero-Risk Local Trial (`MockWebAdapter`)

No WeChat account or server required—launch the built-in WeChat-style web sandbox locally in 3 commands:

```bash
# 1. Create a virtual environment and install lightweight dependencies
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. Copy the example config (fill DEEPSEEK_API_KEY; set OUTBOUND_MODE=on and leave ADMIN_TOKEN empty for local trial)
cp .env.example .env

# 3. Start the local admin console & chat sandbox (bound to 127.0.0.1:8080)
python -m app.main
```

Open `http://127.0.0.1:8080` in your browser:
- Switch to the **Chat Sandbox** tab to test `couple` / `family` / `private` / `test` rooms, switch simulated speakers, test `@` mentions, hot-window follow-ups, recalls, memory queries/deletions, scheduled reminders, `.docx` generation, and inspect live router JSON traces.
- Switch to **Personas & Config** to hot-edit prompt templates and debounce/cooldown parameters with instant effect.

---

## Deploying with Private Prompt Overrides

Keep your custom relationships, nicknames, and regional preferences completely out of Git:
1. Copy any preset from `prompts/presets/` into a local `prompts_custom/` directory (gitignored).
2. Create a gitignored `docker-compose.override.yml` setting `PROMPTS_OVERRIDE_DIR=/app/prompts_custom` and mounting `./prompts_custom:/app/prompts_custom:ro`.
3. Configure `DEFAULT_CITY` / `HOME_REGION` and session bindings in `.env`.

> **Tip for Stability**: Upstream `agent-wechat` recommends running `agent-wechat-native` on a home/office machine or residential IP in the same city as your primary mobile device rather than a datacenter IP whenever possible.

Full Windows official WeChat deployment is documented in [docs/windows_wxauto_setup.md](docs/windows_wxauto_setup.md); Linux Docker deployment, SSH-tunneled admin access, and daily AES-256 encrypted backups are documented in [docs/deployment.md](docs/deployment.md).

---

## Project Structure

```text
weseek/
├── app/
│   ├── adapters/        # wxauto (official PC WeChat 4.x/3.9 UIA), agent_wechat & mock_web sandbox
│   ├── core/            # Router, responder, dual-mode sanitizer, file tools, sticker hunter, reminders, pacing & worker
│   ├── llm/             # DeepSeek (Flash/Pro/Web Search/ASR) & optional Embedding client
│   ├── memory/          # Isolated SQLite WAL stores, FTS5 hybrid retrieval, PII filter & async extractor
│   ├── ops/             # Watchdog disconnect guard, UTC+8 scheduler & alert notifiers
│   └── web/             # Loopback-only (127.0.0.1) Admin Console API & SPA
├── config/              # sessions.yaml (profile_type & pacing parameters, zero real IDs)
├── prompts/
│   ├── core/            # global_rules / router_judge / search_guidelines / memory_extract / weekly_review
│   └── presets/         # couple / family / friends / private ready-to-use templates
├── docs/                # architecture.md / windows_wxauto_setup.md / deployment.md / agent_wechat_contract.md
├── scripts/             # setup_windows_wxauto.ps1 / disconnect_rdp_keep_gui.bat / check_sanitized.py / backup_encrypted.sh
└── tests/               # 145+ pure-mock unit & regression tests
```

---

## Development & Security Gate

```bash
# Run the pre-release sanitization & secret-leak gate (supports local .sanitize_keywords.local)
python scripts/check_sanitized.py

# Run the full unit & regression test suite
pytest -q

# Validate Docker Compose rendering
docker compose --env-file .env.example config > /dev/null
```

---

## Credits & Disclaimer

- **Upstream Credit**: Thanks to [cluic/wxauto4](https://github.com/cluic/wxauto4) (Windows UIAutomation for official PC WeChat 4.x) and [thisnick/agent-wechat](https://github.com/thisnick/agent-wechat) (official HTTP / SSE contract).
- **Disclaimer**: WeSeek is provided under the MIT License for personal learning, research, and self-hosted experimentation only. Please comply with applicable laws and WeChat's Terms of Service. Do not use this project for spam, scraping, or privacy violations. Users assume full responsibility for any account risks or data usage.
