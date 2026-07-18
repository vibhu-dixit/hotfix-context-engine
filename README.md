#  Telemetry-Driven Hot Fix Context Engine

> **Automatically bridges production crash telemetry to git history.**  
> When Sentry fires, this engine tells you *why* the bug appeared — not just *where*.

---

## Table of Contents

1. [What It Does](#what-it-does)
2. [Why Supermemory?](#why-supermemory)
3. [Architecture](#architecture)
4. [Project Structure](#project-structure)
5. [Prerequisites](#prerequisites)
6. [Quick Start](#quick-start)
7. [Configuration Reference](#configuration-reference)
8. [Running the Server](#running-the-server)
9. [Ingestion Pipeline](#ingestion-pipeline)
10. [GitHub Actions Setup](#github-actions-setup)
11. [Sentry Webhook Setup](#sentry-webhook-setup)
12. [Notification Channels](#notification-channels)
13. [How It Works — Deep Dive](#how-it-works--deep-dive)
14. [Troubleshooting](#troubleshooting)
15. [Free Tier Limits](#free-tier-limits)

---

## What It Does

Production monitoring tools tell you **what** crashed and **where**. They have no concept of *why* — no awareness of recent code changes or developer intent.

This engine closes that gap:

1. Every `git push` (or PR merge) automatically extracts commit diffs and stores them in a **Supermemory** semantic workspace.
2. When a production exception fires a **Sentry webhook**, the engine queries Supermemory for the git changes most likely related to the crash.
3. Those code fragments are passed to **Gemini 2.5 Flash** (free tier), which writes a concise root-cause hypothesis.
4. The complete brief lands in your **Slack or Discord** channel within seconds.

**Before this engine:**
```
TypeError: Cannot read property 'split' of undefined
  at parseUserInput (service.js:54)
  → Engineer manually checks git log, reviews 12 commits, reads 3 PRs…
  → MTTR: 45 minutes
```

**After this engine:**
```
 Root Cause: Commit a3f91b2e refactored parseUserInput() in service.js
(PR #142 — "Migrate user input validation to new schema") and changed the
expected type of the 'rawInput' parameter from String to Object. Any call
site still passing a plain string will hit this split() TypeError at line 54.
→ MTTR: 3 minutes
```

---

## Why Supermemory?

Supermemory is the **memory layer** that makes the AI analysis meaningful instead of generic.

### Without Supermemory

When a crash comes in, Gemini only sees:
```
ZeroDivisionError: division by zero @ sentry_test.py:11
```
It has no idea what changed in your codebase recently. Its response will be something useless like:
> "This error occurs when a number is divided by zero. Check line 11 in sentry_test.py."

That tells you nothing you didn't already know.

### With Supermemory

Every time a developer pushes code, the engine stores the git diff + commit message into Supermemory. So by the time a crash happens, Supermemory already knows things like:

> *"3 days ago, commit `a3f91b2e` in `service.js` — developer wrote: 'Refactored input validation, changed rawInput from String to Object'"*

When the crash comes in, the engine queries Supermemory:
> *"Who recently touched sentry_test.py or anything related to division/numeric operations?"*

Supermemory returns the most relevant commits. Gemini then says:
> "Commit `a3f91b2e` changed the type of `rawInput` from String to Object. Any call site still passing a plain string will hit this error at line 11."

**That's the entire value** — it connects the crash to the human decision that caused it.

### The Analogy

| Component | Role |
|---|---|
| Sentry | Tells you the building is on fire and which room |
| Supermemory | Remembers everyone who worked in that room recently and what they did |
| Gemini | Reads the work logs and says "Bob rewired the electrics yesterday, probably that" |

Without Supermemory, Gemini is just a smart person with amnesia — it can reason but has nothing to reason *about*.

### Why Not Just Feed Gemini the Git Log Directly?

You could, but:
- Git logs can be thousands of commits — too large for a single prompt
- Supermemory does **semantic search** — it finds commits most *relevant* to the specific crash, not just the most recent ones
- It's persistent across sessions and works even if your repo isn't locally accessible at crash time

---

## Architecture

```
╔══════════════════════════════════════════════════════════════════════════════╗
║                        INGESTION PIPELINE (Continuous)                      ║
║                                                                              ║
║  [ Developer Workspace ]                                                     ║
║         │                                                                    ║
║         │  git push  ──────────────────────────────────────────────────┐    ║
║         │  (post-push hook)                                             │    ║
║         │                              OR                               │    ║
║         │  Pull Request merged  ──── GitHub Actions workflow ──────────┤    ║
║         │                                                               │    ║
║         ▼                                                               ▼    ║
║  [ ingestion/handler.py ]  ←── reads git diff + commit message         │    ║
║         │                       (unified diff + author intent)         │    ║
║         │  POST /memories                                               │    ║
║         ▼                                                               │    ║
║  [ Supermemory Workspace ]  ←─────────────────────────────────────────-┘    ║
║    (semantic knowledge graph of all code mutations)                          ║
╚══════════════════════════════════════════════════════════════════════════════╝

╔══════════════════════════════════════════════════════════════════════════════╗
║                       RESOLUTION PIPELINE (On-Demand)                       ║
║                                                                              ║
║  [ Production App ]                                                          ║
║         │  unhandled exception                                               ║
║         ▼                                                                    ║
║  [ Sentry ]  ──── POST /webhook/sentry ────►  [ FastAPI server ]            ║
║                   (HMAC-SHA256 signed)              │                        ║
║                                                     │  1. Parse payload      ║
║                                                     │  2. Build NL query     ║
║                                                     │                        ║
║                                                     │  POST /memories/search ║
║                                                     ▼                        ║
║                                            [ Supermemory Workspace ]         ║
║                                                     │                        ║
║                                                     │  Top-K git fragments   ║
║                                                     ▼                        ║
║                                            [ Gemini 2.5 Flash ]              ║
║                                            (root-cause deduction)            ║
║                                                     │                        ║
║                                                     │  Enriched brief        ║
║                                                     ▼                        ║
║                                     ┌───────────────┴──────────────┐        ║
║                                     ▼                               ▼        ║
║                               [ Slack ]                       [ Discord ]    ║
║                          (Block Kit message)               (Embed message)   ║
╚══════════════════════════════════════════════════════════════════════════════╝
```

---

## Project Structure

```
hotfix-context-engine/
│
├── .env.example                    # Configuration template
├── .env                            # Your secrets (git-ignored)
├── requirements.txt                # Python dependencies
│
├── hooks/
│   └── post-push                   # Git hook — copy to .git/hooks/post-push
│
├── ingestion/
│   ├── __init__.py
│   ├── supermemory_client.py       # Async Supermemory API wrapper (store + search)
│   └── handler.py                  # Git diff extractor + Supermemory pusher (CLI)
│
├── server/
│   ├── __init__.py
│   ├── models.py                   # Pydantic models for Sentry webhook payloads
│   └── webhook.py                  # FastAPI app — main resolution pipeline
│
├── engine/
│   ├── __init__.py
│   └── correlator.py               # Gemini 2.5 Flash root-cause deduction module
│
├── notifier/
│   ├── __init__.py
│   └── dispatcher.py               # Slack Block Kit + Discord embed dispatcher
│
└── .github/
    └── workflows/
        └── ingest-commits.yml      # GitHub Actions — auto-ingest on push / PR merge
```

---

## Prerequisites

| Requirement | Details |
|---|---|
| Python | 3.11 or later |
| Git | Any recent version |
| Supermemory Local | Installed via `curl -fsSL https://supermemory.ai/install | bash` |
| Google AI Studio key | Free tier — [aistudio.google.com](https://aistudio.google.com/app/apikey) |
| Sentry project | Free tier — [sentry.io](https://sentry.io) |
| Slack or Discord | At least one workspace with webhook permissions |
| ngrok (optional) | Free tunnel for local dev — [ngrok.com](https://ngrok.com) |

---

## Quick Start

### 1. Clone and install

```bash
git clone https://github.com/your-org/hotfix-context-engine.git
cd hotfix-context-engine

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```
### 2. Install Supermemory Local

```bash
curl -fsSL https://supermemory.ai/install | bash
```

Start the local server:

```bash
supermemory-server
```

You should see something similar to:

```
url         http://localhost:6767
database    encrypted local storage (.supermemory)
embeddings  local · Xenova/bge-base-en-v1.5
workflow    direct
api key     sm_xxxxxxxxxxxxxxxxx...
```
### 3. Configure secrets

```bash
cp .env.example .env
# Open .env in your editor and fill in every API key
```

See the [Configuration Reference](#configuration-reference) section for details on each variable.

### 4. Seed Supermemory with recent history

Back-fill the last 20 commits from your application repo:

```bash
python -m ingestion.handler --repo /path/to/your/app --since HEAD~20..HEAD
```

### 5. Start the webhook server

```bash
uvicorn server.webhook:app --host 0.0.0.0 --port 8080 --reload
```

### 6. Expose locally with ngrok

```bash
ngrok http 8080
# Copy the HTTPS URL — e.g. https://abc123.ngrok-free.app
```

### 7. Configure Sentry

Paste `https://abc123.ngrok-free.app/webhook/sentry` as your Sentry webhook URL.  
See [Sentry Webhook Setup](#sentry-webhook-setup) for the full steps.

### 8. Install the git hook (optional, for local push ingestion)

```bash
cp hooks/post-push /path/to/your/app/.git/hooks/post-push
chmod +x /path/to/your/app/.git/hooks/post-push

# Tell the hook where the engine lives
export HOTFIX_ENGINE_DIR=/path/to/hotfix-context-engine
```

---

## Configuration Reference

All settings live in `.env`. Copy `.env.example` to get started.

| Variable | Required | Description |
|---|---|---|
| `SUPERMEMORY_API_KEY` | ✅ | API key displayed when the local Supermemory server starts |
| `SUPERMEMORY_BASE_URL` | — | Local Supermemory endpoint (default: `http://localhost:6767`) |
| `GEMINI_API_KEY` | ✅ | Key from [Google AI Studio](https://aistudio.google.com/app/apikey) |
| `GEMINI_MODEL` | — | Model name (default: `gemini-2.5-flash`) |
| `SENTRY_WEBHOOK_SECRET` | ✅ | Shared secret configured in Sentry webhook settings |
| `SLACK_WEBHOOK_URL` | one of these | Slack incoming webhook URL |
| `DISCORD_WEBHOOK_URL` | one of these | Discord channel webhook URL |
| `SERVER_HOST` | — | Bind address (default: `0.0.0.0`) |
| `SERVER_PORT` | — | Bind port (default: `8080`) |
| `REPO_PATH` | — | Absolute path to monitored git repo |
| `SUPERMEMORY_TOP_K` | — | Max results from Supermemory per query (default: `5`) |
| `GEMINI_MAX_TOKENS` | — | Max tokens in Gemini response (default: `512`) |

---

## Running the Server

**Development (with auto-reload):**
```bash
uvicorn server.webhook:app --host 0.0.0.0 --port 8080 --reload
```

**Production (with multiple workers):**
```bash
uvicorn server.webhook:app --host 0.0.0.0 --port 8080 --workers 2
```

**Health check:**
```bash
curl http://localhost:8080/health
# {"status": "ok", "timestamp": 1720000000.0}
```

---

## Ingestion Pipeline

### Manual / one-off ingestion

```bash
# Last 10 commits
python -m ingestion.handler --repo /path/to/app --since HEAD~10..HEAD

# Specific SHA range
python -m ingestion.handler --repo /path/to/app --since abc1234..def5678

```

### Automatic via git hook

After copying `hooks/post-push` into your repo's `.git/hooks/` directory, every `git push` automatically triggers ingestion. The hook never blocks the push — if ingestion fails, it logs a warning and exits 0.

---

## Sentry Webhook Setup

1. Open your Sentry project → **Settings → Integrations → Webhooks**.
2. Click **Add webhook** and paste your public URL:
   ```
   https://<your-ngrok-or-domain>/webhook/sentry
   ```
3. Under **Webhook Secret**, enter the same value you set for `SENTRY_WEBHOOK_SECRET` in `.env`.
4. Enable the **Error** and/or **Issue** alert trigger types.
5. Click **Save changes**.
6. Click **Send test payload** — you should see a Slack/Discord message within a few seconds.

> **Note:** Sentry requires a `2xx` HTTP response within 10 seconds or it marks the delivery as failed and retries. The engine always responds with `200` even if a downstream step (Gemini, Slack) errors, so retries won't cause duplicate processing.

---

## Notification Channels

### Slack

The engine sends a [Block Kit](https://api.slack.com/block-kit) message with:
- Header banner
- Crash summary in a code block
- AI root-cause deduction
- Environment and release metadata
- "View in Sentry →" deep-link button (when available)

Setup:
1. Go to [api.slack.com/apps](https://api.slack.com/apps) → **Create new app → From scratch**.
2. Under **Features**, enable **Incoming Webhooks**.
3. Click **Add New Webhook to Workspace** and pick a channel.
4. Copy the webhook URL → set `SLACK_WEBHOOK_URL` in `.env`.

### Discord

The engine sends a rich [Embed](https://discord.com/developers/docs/resources/channel#embed-object) with red accent colour.

Setup:
1. Open your Discord server → channel settings → **Integrations → Webhooks → New Webhook**.
2. Copy the webhook URL → set `DISCORD_WEBHOOK_URL` in `.env`.

---

## How It Works — Deep Dive

### Ingestion Pipeline

1. **Trigger:** `git push` fires the `post-push` hook (or GitHub Actions runs the workflow).
2. **Range resolution:** The handler determines which commits to process (previous remote tip → new local HEAD).
3. **Per-commit extraction:** For each commit SHA, the handler calls:
   - `git show -s --pretty=...` → metadata (SHA, author, timestamp, subject)
   - `git show -s --pretty=%b` → extended message body (developer intent)
   - `git show --unified=3 --no-color` → full unified diff
   - `git diff-tree --name-only` → list of modified files
4. **Markdown assembly:** The fields are combined into a rich Markdown document that Supermemory's parser can embed semantically.
5. **Storage:** `POST /memories` to Supermemory with a `containerTag` matching the project slug. Supermemory builds a semantic graph — future queries return the most relevant documents.

### Resolution Pipeline

1. **Trigger:** Sentry fires a webhook POST to `/webhook/sentry`.
2. **Validation:** The engine computes `HMAC-SHA256(body, SENTRY_WEBHOOK_SECRET)` and compares it against the `Sentry-Hook-Signature` header.
3. **Parsing:** The raw JSON body is parsed into typed Pydantic models. The innermost exception value is extracted along with in-app stack frames.
4. **Query construction:** The error type, message, and file/line references are combined into a natural-language search query.
5. **Supermemory search:** `POST /memories/search` with the query. Returns the top-K most semantically similar memory documents (git diffs + intent).
6. **Gemini deduction:** The crash summary and memory fragments are assembled into a structured prompt. Gemini returns a ≤5-sentence root-cause hypothesis with `temperature=0.2` for reproducibility.
7. **Dispatch:** The brief is formatted as a Slack Block Kit payload and/or a Discord embed, then POSTed to the configured webhook URLs.

---

## Troubleshooting

**Sentry webhook signature failures (401)**  
Double-check that `SENTRY_WEBHOOK_SECRET` in `.env` exactly matches the secret in Sentry's webhook settings. No trailing spaces.

**Gemini quota exceeded**  
Free tier limits vary by region. Switch to a different Google Cloud project or wait for the quota reset (daily). The engine falls back gracefully — it still sends a notification without the AI brief.

**ngrok URL changes on restart**  
Free ngrok generates a new URL each session. Update the Sentry webhook URL after each `ngrok http 8080`. Upgrade to ngrok's free static domain plan to get a persistent URL.

**GitHub Actions secret not found**  
Secrets are case-sensitive. Make sure `SUPERMEMORY_CONTAINER_TAG` in GitHub Secrets matches the variable name exactly (all caps, underscores).

**post-push hook not triggering**  
```bash
ls -la /path/to/repo/.git/hooks/post-push   # must be executable
chmod +x /path/to/repo/.git/hooks/post-push
```

---

## Free Tier Limits

| Service | Free Tier Limit | Notes |
|---|---|---|
| Gemini 2.5 Flash | 1,500 req/day, 1M tokens/min | Via [Google AI Studio](https://ai.google.dev/pricing) |
| Sentry | 5,000 errors/month | [sentry.io/pricing](https://sentry.io/pricing) |
| ngrok | 1 static domain, 40 req/min | [ngrok.com/pricing](https://ngrok.com/pricing) |
| GitHub Actions | 2,000 min/month (public repos: unlimited) | [GitHub pricing](https://github.com/pricing) |
| Slack / Discord | Free | Incoming webhooks are free on all plans |

This entire stack runs within free-tier limits for small-to-medium engineering teams.

