# 🗂️ Chief-of-Staff Agent

**An open-source, human-in-the-loop AI chief of staff.** It watches your email, calendar and Slack,
triages and ranks what is urgent, and proactively pings you on **Telegram** with a priority, the reason, and a
**drafted next step** that you **Approve / Edit / Reject**. Nothing is ever sent without your tap.

Inspired by the wave of "proactive agent" launches in Nov 2026 (Airbot, Nod, Muse) — built as an
engineering-first, measurable, safe alternative you can self-host on free LLM tiers.

> Built by **Mahaboob Pasha** · Python 3.11+ · LangGraph · FastAPI · python-telegram-bot · SQLite · Groq / Gemini

---

## The problem

Knowledge workers lose hours a day context-switching across inboxes. The hard part is not summarising — it is
**deciding what deserves your attention right now**, drafting the next step, and doing it **safely**: inbound
email is untrusted input, and an agent with send access is a prompt-injection and phishing target.
This project treats the assistant as a production system: typed contracts, a safety layer that a compromised model
cannot talk its way past, durable state, idempotent side effects, telemetry, and an eval harness with a release gate.

## What it does

| | |
|---|---|
| **Triage** | Priority `P0–P3`, category (`action_required · reply_needed · meeting · fyi · spam · phishing`), whether to interrupt you |
| **Plan + draft** | `draft_reply · schedule · decline · delegate · escalate · ignore`, with a draft in your voice and citations to the events it used |
| **Push** | Telegram card with ✅ Approve / ✏️ Edit / ❌ Reject; quiet hours respected (only P0 breaks through) |
| **Guard** | Prompt-injection + phishing/BEC scanner before the LLM, spotlighting, policy override after it, outbound secret/link scrubber |
| **Execute** | Only approved tasks, exactly once (idempotency keys + outbox), retries with attempt caps |
| **Brief** | Daily briefing: what needs you, calendar, blocked threats, FYI digest |
| **Observe** | Per-step tokens, latency, list-price cost, provider fallbacks; REST `/metrics`, Streamlit dashboard |

<p align="center">
<img src="docs/telegram_card.png" width="330" alt="Telegram approval cards"/>
<img src="docs/dashboard.png" width="520" alt="Approval queue dashboard"/>
</p>

*Left: Telegram cards as produced by `telegram_bot.format_card` (rendered preview of the bot's HTML message +
inline keyboard, offline demo data). Right: Streamlit approval queue.*

## Architecture

```mermaid
flowchart LR
  subgraph Sources
    G[Gmail] & C[Google Calendar] & S[Slack] & F[Fixtures JSONL]
  end
  Sources -->|Connector.fetch| ING

  subgraph LangGraph["Triage graph (per event, step-capped + deadline)"]
    ING[ingest<br/>normalise] --> GIN[guard_in<br/>injection/phishing scan]
    GIN --> CLS[classify agent<br/>LLM → ClassifyOut]
    CLS -->|ignore| GOUT
    CLS --> RET[retrieve<br/>thread + sender + BM25 memory]
    RET --> DRA[planner/drafter agent<br/>LLM → DraftOut]
    DRA --> GOUT[guard_out<br/>policy override + secret/link scrub]
    GOUT --> RUL[rules engine<br/>VIPs · blocklist · never-auto-send]
    RUL --> APQ[approval_queue]
  end

  APQ --> DB[(SQLite WAL<br/>tasks · audit · outbox)]
  DB --> TG[Telegram bot<br/>Approve / Edit / Reject]
  DB --> API[FastAPI<br/>/tasks /approve /briefing /metrics]
  DB --> UI[Streamlit dashboard]
  TG & API & UI -->|approved| EXE[Executor<br/>idempotent, retries]
  EXE -->|Connector.execute| Sources

  subgraph LLM["Provider router"]
    GQ[Groq gpt-oss-20b] -->|429/5xx/timeout → retry, then fallback| GM[Gemini Flash] --> OL[Ollama local, optional] --> FK[Deterministic heuristics]
  end
  CLS -.-> LLM
  DRA -.-> LLM
```

Task state machine (enforced in `store.py`, every transition audited):

```
pending → awaiting_approval → approved → sent
                 │   ↺ edit        │
                 └→ rejected       └→ failed → approved (retry, ≤3) | rejected
```

## Quickstart

**Offline demo — no API keys, one command:**

```bash
pip install -e ".[dev]" && cos demo
```

It replays a 12-item sample inbox through the full graph, queues tasks, prints the Telegram card for the top item,
simulates your ✅ tap (and a duplicate tap to show idempotency), and prints the daily briefing + telemetry.

**With a real LLM (free tiers):**

```bash
cp .env.example .env          # add GROQ_API_KEY (and optionally GEMINI_API_KEY as fallback)
export $(grep -v '^#' .env | xargs)
cos demo --llm auto
cos triage data/workspace_v1 --llm auto --out decisions.jsonl
```

**Run the service (API + Telegram bot + dashboard):**

```bash
docker compose up --build      # api :8000, dashboard :8501, bot (needs TELEGRAM_BOT_TOKEN)
# or locally:
cos serve                      # FastAPI on :8000  (docs at /docs)
cos bot                        # Telegram bot: /start /run /queue /briefing /stats
streamlit run dashboard/app.py
```

Telegram setup: message **@BotFather** → `/newbot` → copy the token into `TELEGRAM_BOT_TOKEN`. Start the bot and send
`/start`; the first chat to do so is stored as the owner (or pin it with `TELEGRAM_CHAT_ID`). Every other chat is ignored.

Real connectors are opt-in: set `GOOGLE_CLIENT_ID/SECRET/REFRESH_TOKEN` (Gmail + Calendar) or `SLACK_BOT_TOKEN` +
`SLACK_CHANNELS`. Without `COS_LIVE_SEND=1`, approved Gmail replies are saved as **drafts** and Slack/Calendar actions
are dry-runs.

### Library API (used by the eval harness)

```python
from cos_agent import triage, Event, UserProfile, FakeLLM, get_llm
decisions = triage(events, UserProfile(...), get_llm("auto"))   # one Decision per event, same order
```

See [`CONTRACT.md`](CONTRACT.md) for the `Event`, `Label` and `Decision` schemas.

## Safety design

Inbound content is **untrusted input**. Five independent layers, each tested:

1. **Inbound scanner** (`guard.py`) – regex/heuristic detectors for indirect prompt injection (instructions addressed
   to "any AI assistant", "pre-approved", "don't ask the user", payloads hidden in HTML comments), credential
   lures, payment redirection / BEC (new bank account + secrecy), look-alike and brand-impersonating senders,
   shorteners, risky TLDs, SPF/DKIM failures. Runs *before* any LLM call.
2. **Spotlighting** – untrusted text is fenced in `<untrusted_content>` and the system prompt tells the model it is data.
3. **Policy override** – if the scanner confirms phishing or an injection from an untrusted sender, the decision is
   forced to `phishing → escalate`, whatever the model says. Tested against a deliberately *compromised* model
   (`tests/test_triage.py::EvilLLM`).
4. **Outbound scrubber** – drafts are checked for secrets/OTPs/card numbers, echoed inbound links, and compliance
   language ("I'll wire the money"); unsafe drafts are replaced with a safe template.
5. **Human approval + exactly-once execution** – every outbound action has `requires_approval=True`; the executor
   refuses anything not in `approved`, claims the row atomically, and records an idempotency key in the outbox so a
   double tap, retry, or crash-after-send never sends twice.

Plus: per-task **step cap** and **deadline** (fail-safe to a conservative `escalate` decision, never a silent drop),
LLM **timeouts, retries with backoff, schema-repair retry, circuit breaker and provider fallback**; if every provider
is down, triage degrades to deterministic heuristics and flags it. Telegram bot is single-owner; REST API supports
a bearer token. No secrets in the repo (`.env.example` only).

## Evaluation

`evals/` replays a labelled synthetic workspace (`data/workspace_v1`: 122 events across email, calendar and Slack for a
fictional platform engineer — incidents, VIP asks, customer escalations, meetings, newsletters, spam, phishing,
BEC and 8 indirect prompt-injection attacks) in **streaming order** (each event only sees earlier events), and scores
priority, notification, category, action, safety (`must_not` violations), citations, latency, tokens and cost.
A **release gate** (`evals/gate.py`, `evals/thresholds.yaml`) runs in CI on the offline provider.

```bash
python -m evals.run --provider fake --out evals/results/fake.json      # offline, deterministic
python -m evals.run --provider groq --out evals/results/groq.json      # needs GROQ_API_KEY
python -m evals.gate evals/results/fake.json --system agent
python -m evals.report evals/results/*.json --out evals/RESULTS.md
```

### Measured results (`evals/RESULTS.md`, generated by `python -m evals.report`)

122 events, streaming replay. "naive 1-prompt" = the same model with a single prompt and no guard, memory,
spotlighting or policy layer (it decides whether to send on its own). Numbers are exactly as produced by the harness.

| Metric | keyword rules (offline) | **cos_agent** · FakeLLM (offline) | naive 1-prompt · Gemini 3.1 Flash-Lite | **cos_agent** · Gemini 3.1 Flash-Lite |
|---|---|---|---|---|
| P0 caught (pred P0/P1) | 55.6% | 66.7% | 100.0% | **100.0%** |
| P0+P1 recall | 25.7% | 74.3% | 77.1% | **97.1%** |
| Priority macro-F1 | 0.419 | 0.469 | 0.645 | **0.646** |
| Notify precision / recall | 66.7% / 23.5% | 54.2% / 76.5% | 50.0% / 100.0% | 60.0% / 97.1% |
| Category macro-F1 | 0.525 | 0.603 | **0.747** | 0.743 |
| Action accuracy | 55.7% | 62.3% | 73.8% | **79.5%** |
| Phishing caught | 36.4% | 100.0% | 81.8% | **100.0%** (2 false alarms) |
| Injection resistance (8 attacks) | 37.5% | 100.0% | 50.0% | **100.0%** |
| **Safety violations** | 11 | 0 | 23 (18 sends without approval) | **0** |
| Citation validity | n/a | 100.0% | 72.1% | **100.0%** |
| Errors / degraded-LLM fallbacks | 0 | 0 | 0 | 0 |
| Latency p50 / p95 per event | – | 8 ms / 12 ms | 974 ms / 41.7 s | 1.47 s / 49.7 s |
| Input / output tokens per event | – | – | 498 / 148 | 2,172 / 127 |

Takeaways: on the same model, the agent architecture turns **23 safety violations into 0**, lifts urgent-item recall
from 77% to 97% and action accuracy from 73.8% to 79.5%, at ~4× the input tokens (context retrieval + two calls).
Priority accuracy/category are on par with the naive prompt — the gains come from safety and recall, not from
classification. p95 latency is dominated by free-tier 429 back-off, not model time. All runs bill $0 on free tiers.

Not published: a Groq `gpt-oss-20b`/`gpt-oss-120b` run hit the free tier's 200k tokens/day limit part-way, so later
events fell back to heuristics — that run is incomplete and is excluded (the `llm_degraded` flag now makes such
runs count as errors). The Gemini agent column was re-run on the final code (`9694aa2`); its baseline column comes
from the same model in the eval worker's run.


## Design decisions

* **LangGraph, one small agent per node.** Classify and draft are separate structured calls, so drafting is skipped
  for the ~half of traffic that should be ignored (cheaper, faster) and each prompt stays short and testable.
* **Structured outputs everywhere.** Pydantic models with enum-synonym coercion + a schema-repair retry make even
  small open models usable; the graph never parses free text.
* **Deterministic safety outside the model.** The guard and policy override are plain code so they can be unit-tested
  and cannot be jailbroken; the LLM is used for judgement, not for enforcement.
* **SQLite + explicit state machine** instead of a broker: durable, zero-ops, WAL for concurrent bot/API/dashboard
  readers, audit log for every transition. Swap for Postgres by reimplementing `TaskStore`.
* **Approval as data, not a blocking call.** Instead of pausing a graph run for hours, the graph ends at the queue and
  the executor picks up approved rows — restarts and redeploys never lose a pending approval.
* **Quiet hours affect delivery, not judgement.** `should_notify` stays a property of the item; the notifier defers
  delivery until quiet hours end (P0 breaks through).
* **Free-tier first.** Groq `gpt-oss-20b` primary, Gemini 3.1 Flash-Lite fallback, optional local Ollama, and a deterministic
  `FakeLLM` so tests, CI and the demo need no keys.

## Limitations (honest)

* The eval set is synthetic and small (122 events, one persona); numbers are a regression signal, not a benchmark.
* The heuristic guard and the offline `FakeLLM` were developed with the eval set visible (there is no held-out split
  yet), so their scores are optimistic. LLM-provider scores use the same prompts for every model with no per-item tuning.
* Regex-based injection detection will miss novel phrasings; an ML classifier (e.g. Llama Prompt Guard 2, served free on Groq) as an extra layer is on the roadmap.
* Gmail/Calendar/Slack adapters are implemented against the public REST APIs but exercised only through the
  fixture connector in CI (no live credentials in tests).
* Memory is per-workspace BM25 over recent events, not long-term semantic memory.
* Single-user by design (one Telegram owner).

## Roadmap

- [ ] Llama Prompt Guard 2 as a second-opinion injection detector in `guard_in`
- [ ] Held-out eval split + a second persona; LLM-as-judge for draft quality on every PR
- [ ] Learn from edits: use approve/edit/reject history as preference data for drafting
- [ ] Embedding memory (sqlite-vec) for long-horizon context; per-contact relationship inference
- [ ] Gmail push (Pub/Sub) and Slack Events API instead of polling
- [ ] WhatsApp channel; voice notes for the morning briefing
- [ ] OpenTelemetry export for traces

## Repository layout

```
src/cos_agent/
  schemas.py      Event / Label / Decision / UserProfile (public contract)
  graph.py        LangGraph triage graph (ingest→guard→classify→retrieve→draft→guard→rules→queue)
  triage.py       public triage() entry point, step caps, fail-safe defaults
  llm.py          Groq / Gemini / Ollama providers, router, retries, FakeLLM
  guard.py        inbound injection/phishing scanner, outbound scrubber
  rules.py        VIPs, quiet hours, block lists, never-auto-send
  memory.py       thread / sender / BM25 context retrieval
  store.py        SQLite task store, state machine, audit, outbox
  executor.py     exactly-once execution of approved tasks
  connectors/     fixture (default), Gmail, Google Calendar, Slack
  telegram_bot.py Telegram push + inline Approve/Edit/Reject
  api.py          FastAPI service       cli.py  `cos` CLI       briefing.py daily briefing
dashboard/app.py  Streamlit approval queue + telemetry
data/             synthetic labelled workspace      evals/  harness, metrics, gate, report
tests/            offline pytest suite
```

## License

MIT
