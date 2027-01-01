# START HERE

## Windows light mode

Start here for a guided decision in Spanish. The shortcut runs a local server and opens the browser. You can save a draft before entering an API key. Analysis requires a network connection and a billable Anthropic API key.

### First launch

1. Keep the complete checkout in a writable folder. Double-click **Instalar V4.wsf**. Setup prepares 64-bit Python 3.12, a private environment, the locked packages and the **V4** desktop shortcut. It may prompt you to install Python. Keep that folder in place.
2. Open **V4** from the desktop. The launcher listens only on `127.0.0.1` and selects another port if needed. Let it open its own page. The guided view needs no Docker, PostgreSQL, Redis or terminal.
3. When ready, use **Clave de Claude** in V4. Windows Credential Manager holds the API key. Keep it out of project text, attachments, screenshots and chat.

### A first decision

| Step | Action |
|---|---|
| **Pregunta** | Write the decision. For example, “¿Qué imprenta puede entregar a tiempo y con el menor costo?” Use **Guardar borrador** to stop here. |
| **Documentos** | Drag, paste or select documents, or use **Buscar por nombre** within a folder you choose. Check extraction warnings and answer any relevant follow-up question. |
| **Análisis** | Use **Revisar envío**. Check the question, text, risk, estimate and total cap (initially USD 2). Only **Confirmar y analizar** starts the provider workflow. |
| **Resultado** | Read the recommendation, reasons, review condition, risks and next step. Check sources before downloading PDF or Word. You decide whether to act. |

**Comparing offers.** In **Pregunta**, open **Comparar opciones y requisitos**. Mark each mandatory condition as satisfied, failed or unknown and enter the supporting record. A failed option is excluded. A missing confirmation on a remaining candidate defers the choice. Use the cost checkbox only if your objective is the lowest net cost by a deadline. Enter comparable totals in one currency and one time unit.

For example, one fictional printer charges MXN 106 for 12 days and the other MXN 100 for 14. Both meet a 14-day deadline. If both saved days can be used, the break-even rate is MXN 3 per day. At that rate the offers tie. If neither day is useful, enter zero. Leave an unknown value blank. If the quotes already account for time, mark it as included. A conflicting proposal requires review.

### What leaves this computer

- The usual analysis sends the reviewed decision, supporting text, applicable instructions and earlier outputs to Anthropic. The **Proyecto confidencial** setting blocks web search. It still allows the confirmed API analysis.
- Web search starts **off**. For a public question only, clear **Proyecto confidencial** under **Privacidad, nombre y detalles opcionales** and opt in separately at review. Claude formulates queries from that question. Search providers may receive those terms. Inspect the additional instructions and question before confirming. Attachments and other project fields are excluded from the search request.
- The additional request can perform up to ten searches. The available budget and token allowance may allow fewer or none. The displayed reserve includes tool fees and token headroom within the total cap. A change to the offer requires review again. See [search behavior](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool) and [API pricing](https://platform.claude.com/docs/en/about-claude/pricing).
- Public citations show links and UTC access dates separately from uploaded documents. Check the originals. A missing citation, interrupted response or exhausted limit can leave the analysis without public evidence. A recorded attempt is never silently replayed on resume.

### Resume and storage

Use **Mis decisiones** to reopen work. If a request fails, resolve the displayed problem and review the remaining work before resuming. Completed steps are kept. A request interrupted before its bill was confirmed can retain a budget reserve. Editing inputs may invalidate earlier work. Use **Cerrar V4** when finished.

The local SQLite database is `%LOCALAPPDATA%\V4\Light\v4.sqlite3`. Its sibling `backups` folder retains up to seven daily snapshots. Protect these files and downloaded reports as you would the original documents. Do not publish them with source code.

For an unreadable scan, create a searchable copy locally and check it before attaching it. The accepted file types are PDF, DOCX, TXT, MD, CSV and XLSX, up to 5 MB each. If the combined text exceeds 160,000 characters or 160 text blocks, remove duplicates or narrow the scope and review the selection again.

---

## Advanced service and reference guides

The following instructions are for a separate operator deployment. Windows users can open **Vista avanzada** from the running light interface for local controls. A managed service has its own persistence and configuration.

The advanced console at `dashboards/index.html` connects to a running API. Follow the deployment instructions below only when managing that service.

For a v5 runtime foundation demo workflow, see [`docs/v5-DEMO-WORKFLOW.md`](docs/v5-DEMO-WORKFLOW.md).

To compare packaged offers and pick the right intake, example brief, and demo script, see [`docs/v5-PACKAGED-OFFERS.md`](docs/v5-PACKAGED-OFFERS.md).

For the first packaged offer, see [`docs/v5-STRATEGIC-DECISION-AUDIT.md`](docs/v5-STRATEGIC-DECISION-AUDIT.md).

For the Automation ROI Audit packaged offer, see [`docs/v5-AUTOMATION-ROI-AUDIT.md`](docs/v5-AUTOMATION-ROI-AUDIT.md).

For the AI Readiness Audit packaged offer, see [`docs/v5-AI-READINESS-AUDIT.md`](docs/v5-AI-READINESS-AUDIT.md).

For the Real Estate Decision Audit packaged offer, see [`docs/v5-REAL-ESTATE-DECISION-AUDIT.md`](docs/v5-REAL-ESTATE-DECISION-AUDIT.md).

For local launch checks, Docker Desktop / WSL recovery, and smoke export scanning, see [`docs/local-runtime-smoke.md`](docs/local-runtime-smoke.md).

For the project creation API payload contract and request correlation notes, see [`v5 ingestion contract`](docs/v5-INGESTION-CONTRACT.md).

For using deterministic follow-up questions operationally, see [`docs/v5-ICE-OPERATOR-GUIDE.md`](docs/v5-ICE-OPERATOR-GUIDE.md).

Before sharing any export outside the operator team, review [`docs/v5-OUTPUT-BOUNDARIES.md`](docs/v5-OUTPUT-BOUNDARIES.md) for client-safe profiles, operator-only profiles, and machine archive boundaries.

---

## Advanced service tour

```
1. cd mas && docker-compose up           ← starts the engine
2. open dashboards/index.html             ← opens the console
3. fill in the "New project" form         ← describes your decision
4. click the project row, click "Run"     ← runs the workflow
5. read the report when it finishes       ← review before delivering
```

That's it. The rest of this document explains what to do if any step is unclear.

---

## What the Decision Engine is (one paragraph)

You give it a brief — a paragraph or two describing a hard decision. It walks through 8 phases (classify the problem, generate hypotheses, stress-test them, audit the analysis, build a strategy, score it for quality, build monitoring, and write the report) and produces a structured report. It is a thinking tool, not a decision-maker. Humans review every report before anything happens with it.

---

## First setup for the advanced service

### Prerequisites

- Docker and Docker Compose installed
- API keys for at least one of: Anthropic (for Claude), OpenAI (for GPT)
- A text editor

### One-time setup

```bash
cd mas
cp .env.example .env
# Edit .env, add your ANTHROPIC_API_KEY or OPENAI_API_KEY
docker-compose up
```

The first start takes a minute (downloading images, creating the database). Subsequent starts are fast.

You'll see logs from three services: `postgres`, `mas-api`, and `langfuse` (if enabled). When you see `Uvicorn running on http://0.0.0.0:8000`, the API is ready.

**Leave that terminal alone.** It's the engine. Open a new terminal or just go to your browser.

### Open the console

Open `dashboards/index.html` in any browser. The default API URL is `http://localhost:8000`, which is what `docker-compose up` exposes. If your engine is running somewhere else, change the URL field at the top right of the console.

You should see compact status pills at the top for API, persistence, tracing, preflight, and release readiness. If preflight or release readiness has blockers or warnings, the dashboard shows concise operator-facing details.

If any pill is red, the engine isn't reachable. Check the terminal where Docker is running.

---

## Daily use of the advanced console

### Creating a project

1. Open the console (`dashboards/index.html`).
2. Click **New**.
3. Fill in the **New project** form:
   - **Project name** — short, descriptive. "Knoxville expansion" not "Project 14".
   - **Brief** — a paragraph or two describing the decision. Be specific. Include numbers if you have them. The engine reads this directly.
   - **Risk classification** — almost always `minimal_risk` for internal analysis. Read the warnings on the form for the other options. If you're not sure, read [`compliance/eu-ai-act-classification.md`](compliance/eu-ai-act-classification.md).
   - **Rationale** — one line explaining the classification choice.
4. Click **Create project**.

The new project appears in the left project list and opens in the main workstation.

### Running a project

Open the project and click **Run**. Confirm the dialog. The engine queues the workflow and starts executing.

Watch the **phase strip** for progress. The 8 phases turn green as they complete:
- `classify` → understand the problem
- `hypotheses` → generate possibilities
- `gauntlet` → stress-test them
- `audit` → check for risks
- `strategy` → build the recommendation
- `sqi` → score the strategy quality
- `monitor` → set up observation plan
- `report` → write the final document

Total runtime is usually 2–8 minutes depending on complexity and model choice. The console auto-refreshes every 15 seconds.

### Reading the report

When `report` turns green, click the **Report** sub-tab in the drill-in panel. The report renders in formatted markdown.

**Read it carefully before sending it anywhere.** The engine can be confidently wrong. The report is a draft for your review, not a deliverable to forward without thought.

### Dossier vs Workspace

The drill-in now has four distinct surfaces:

- **Overview** — the summary-first read surface. Start here. It is designed to answer, in order: the current recommendation, why the system reached it, what to do next, what sources are in play, and only then the control/system detail.
- **Dossier** — the edit surface. Use it to update the brief, supporting data, and structured phase outputs.
- **Workspace** — the operational command center. Use it to understand what is blocked, stale, review-required, or complete, and to inspect risks, evidence, approvals, and re-entry history.
- **Decision trace** — the explainability surface. Use it to inspect per-phase purpose, inputs, frameworks, gate results, uncertainty, and strategy evidence chains without exposing raw chain-of-thought.

If you need to change project content, use **Dossier**. If you need to understand project state, use **Workspace**.
If you need to understand how the current result was reached, use **Decision trace**.
If you need the fastest high-level read, start in **Overview**.

You can now upload `PDF`, `DOCX`, `TXT`, `MD`, `CSV`, and `XLSX` files from **Overview** or the **Dossier** input section. Uploads are additive:

- documents become bounded knowledge/context items
- tables become bounded table knowledge items by default
- `CSV` and `XLSX` can optionally use structured evidence/signal import

Uploads do **not** auto-rerun the workflow. They update files, knowledge visibility, and import status immediately, but a manual rerun is still required before new uploaded information affects downstream analysis or recommendations.

Imported CSV evidence/signals appear in **Workspace** immediately, but they do **not** automatically rewrite prior analysis. If Workspace shows a notice that imported evidence is pending analysis, rerun the relevant analysis/report path before treating recommendations as updated.

Workspace and Queue show **knowledge freshness**. Only **Audit**, **Strategy**, and **Report** can use approved knowledge in their prompts. Workspace and **Decision trace** show current eligibility, blocked reasons and recorded usage for those phases.

If an earlier extraction or missing fragments block a review, [disable the old source and upload the original document again](docs/v4.4-FILE-UPLOADS-OVERVIEW.md#replacing-an-incomplete-document). Uploading the same filename creates a separate source.

Three status axes stay separate on purpose:

- **Decision object health** means whether the derived `decision_objects` layer is synchronized with the current stored project state.
- **Imported evidence pending analysis** means imported evidence/signals exist, but a successful rerun has not yet incorporated them into downstream analysis outputs.
- **Knowledge freshness** means whether synced external knowledge is current, stale, expired, or sync-failed. It is independent of decision-object freshness.

If they disagree, treat them literally:

- objects `fresh` + imports pending = Workspace evidence is current in state, but recommendations have not been updated yet; rerun the relevant analysis path
- objects `fresh` + knowledge `stale` = current-awareness inputs need refresh, even if the current derived objects are synchronized
- knowledge `current` + imports not pending = the external knowledge layer is operationally current, but it still does not feed prompts automatically in this version

### Watching the budget

The drill-in panel shows four budget meters: tokens, cost (USD), LLM calls, consecutive failures. Each has a bar that turns yellow at 50% and red at 80% of the cap. Default caps are 2M tokens / $25 / 100 calls / 3 failures per project.

If a project hits a cap, the engine halts the next phase and logs a `policy_gate_blocked` event. You can adjust caps via the API (`POST /projects/{id}/budget`) — see `mas/api.py`.

### Firing the kill switch

If anything looks wrong — output suspicious, costs climbing, taking too long, sanitization warnings you don't trust — click **■ Kill switch** in the drill-in panel. A modal asks for a reason (required). Enter it, click **Fire kill switch**, done.

The halt is immediate, persisted to the database, and survives orchestrator restarts. The engine cannot bypass it.

### The Control log

The **Control log** sub-tab shows every policy event for the project: classification changes, kill switch triggers, budget breaches, sanitization findings, approval grants. If anyone asks "what happened on this project and when," this is the source of truth.

### Sanitization warnings

If a brief contains content that looks like a prompt injection attempt — instructions trying to override the engine's behavior — the intake sanitizer flags it. A warning banner appears in the drill-in panel before the phase strip.

Most warnings on briefs you wrote are false positives (the sanitizer is permissive on purpose). Briefs from external sources deserve more scrutiny. Read [`docs/security/prompt-injection-defenses.md`](docs/security/prompt-injection-defenses.md) for details.

---

## The system tab

Click the **System** tab at the top to switch from the operator console to the engineering view. This shows:

- **Phase priors** — the rolling Brier and ECE per phase. Empty cards mean fewer than 5 resolved outcomes; the meta-learner is waiting for data.
- **Calibration deltas** — per-project Brier scores and over/under-confidence gaps.
- **Framework usage** — which of the 30 analytical frameworks were used in the last 90 days.

This is the v4.2 dashboard content, kept because it's useful, but no longer the default landing.

---

## Where to look when you have a question

Most operators never need anything below this line. But when you do, here's the map:

| You want to… | Read |
|---|---|
| Classify a project under EU AI Act | [`compliance/eu-ai-act-classification.md`](compliance/eu-ai-act-classification.md) |
| Review your security and compliance posture | [`compliance/governance-checklist.md`](compliance/governance-checklist.md) |
| Understand the threat model | [`docs/security/threat-model.md`](docs/security/threat-model.md) |
| Know how the prompt-injection sanitizer works | [`docs/security/prompt-injection-defenses.md`](docs/security/prompt-injection-defenses.md) |
| See where v4.4 sits on the maturity scale | [`docs/v4.3-MATURITY-SELF-ASSESSMENT.md`](docs/v4.3-MATURITY-SELF-ASSESSMENT.md) |
| Plan v5 work | [`docs/v5-ROADMAP.md`](docs/v5-ROADMAP.md) |
| Understand the framework library | [`mas/shared_knowledge/v4-framework-encyclopedia.md`](mas/shared_knowledge/v4-framework-encyclopedia.md) |
| Read the API contract | [`mas/api.py`](mas/api.py) — endpoint docstrings are accurate |
| Read the policy enforcement code | [`mas/policy.py`](mas/policy.py) |
| Read the intake sanitizer code | [`mas/security/intake_sanitizer.py`](mas/security/intake_sanitizer.py) |
| See the full repository structure | [`README.md`](README.md) |
| See the change history | [`CHANGELOG.md`](CHANGELOG.md) |

---

## Advanced service troubleshooting

**The console says "API unreachable"**
The engine isn't running, or the URL in the console is wrong. Check the terminal where you ran `docker-compose up`. Confirm port 8000 isn't blocked.

**Status pill says "store: in_memory"**
Postgres isn't reachable. The engine falls back to in-memory state, which means projects vanish when you restart it. Check that the postgres container started and that `DATABASE_URL` is set in `mas/.env`.

**A project is stuck on a phase**
1. Check the budget meters — did it hit a cap?
2. Check the audit log sub-tab — was there a `policy_gate_blocked` event?
3. Fire the kill switch and start a fresh project with a clearer brief.

**Sanitization warning on a brief I wrote**
Read the matched text. If it's a false positive (the brief uses instruction-like language for legitimate reasons), proceed with the project. If it's a real warning, fix the brief and create a new project.

**The report looks wrong**
That's your job to catch. Read it. Fix it. Don't send bad analysis to a client. The Decision Engine is a thinking tool, not an oracle.

**I want to do something the console doesn't expose**
The full API is in `mas/api.py`. Every endpoint is documented in its docstring. The console only exposes the daily-use subset; the API has more (manual single-phase runs, calibration management, approvals, etc.).

---

## What v4.4 added (and what it didn't)

### Added in v4.4

- This `START_HERE.md` document
- The canonical v5 operator dashboard (`dashboards/index.html`) with portfolio summary, project workstation, runtime readiness details, and full project workflow
- `risk_classification` and `risk_rationale` accepted at project create time (no separate API call needed)

### Not added in v4.4

- A CLI tool — the console covers it
- Authentication on the API — still localhost-only single-operator
- Multi-tenancy — single-operator only
- New phases or new analytical frameworks — same engine as v4.3
- Anything that changes the v4.3 architecture — v4.4 is purely a UX release

If you ever need to expose the engine to anyone other than yourself (clients, contractors, anyone on a network), you need to add API authentication first. That's a v4.5 conversation.

---

## The one principle to remember

**The Decision Engine is a thinking tool. Humans decide.**

Every report needs human review before delivery. Every classification needs operator judgment. Every kill switch trigger needs your call. The architecture protects you against the engine doing something stupid; it does not absolve you of responsibility for the outputs.

That's the whole thing. Now go run a project.
