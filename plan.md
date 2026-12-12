# Plan — Configurable Agentic RAG Framework

> Status: **M0–M8 built; M9 partly done** (see §9). Companion docs: [architecture.md](architecture.md)
> (as built, including every deviation from this plan) and [setup.md](setup.md) (how to run it).
> Working name for the package is `ragkit`; rename freely.

## 1. Goal

An open-source, clone-and-run framework for building **agentic RAG chatbots over your own documents**.
A person setting up a chatbot:

1. points it at a data source (a local folder today; other sources later),
2. walks through one settings page per pipeline stage — only the settings that matter, each explained in one line,
3. clicks **Build**, which runs a background job that provisions the vector index and ingests the corpus,
4. chats with the result, and can see a trace of exactly what every request retrieved, filtered, and decided.

It must run equally well as plain local code (hot reload, debugger) or as Docker containers (one command,
any machine), and every infrastructure piece (UI, API, worker, vector DB, model inference) can run separately.

## 2. Locked decisions

| Area | Decision | Why |
|---|---|---|
| Agent | **Bounded agent**: explicit state machine, capped iterations | Predictable latency on local models; every decision is traceable |
| Vector DB | **Qdrant server (Docker) by default**, embedded mode as no-Docker fallback | Server gives real HNSW, payload indexes, native BM25 sparse vectors, server-side RRF/DBSF |
| Frontend | **React + TypeScript + Vite SPA**, Tailwind, shadcn/ui, TanStack Query, SSE | Industry-standard, minimal, fast; streams chat and job progress |
| Backend | FastAPI (API) + separate **worker** process (jobs) | Long jobs never block or time out the API |
| App state | SQLite (configs, jobs, traces, cache) behind a repository layer | Zero extra services; swappable for Postgres |
| Models | Pluggable providers: **Ollama** (default) and **any OpenAI-compatible endpoint** (LM Studio, vLLM, llama.cpp, OpenAI) | People cloning the repo have different hardware |
| Audience | Local single user by default; optional API key; public GitHub repo | Clone-and-run for anyone |
| Multi-chatbot | Several **knowledge bases** per install, each with **versioned configs** | Compare configs; rebuild without downtime |
| Parsing | **pdfium** text + pdfplumber tables + optional OCR (revised from Docling during build) | Measured 7× faster than pdfminer, permissive licence, no PyTorch; PyMuPDF is AGPL |
| Reranking | **FastEmbed ONNX** cross-encoder; MiniLM-L-6 default, bge-reranker-base in High accuracy | No PyTorch in images; MiniLM measured 7× faster than bge on CPU with near-identical discrimination |
| Telemetry | OpenTelemetry-shaped spans → local SQLite store (UI); OTLP exporter still open | No extra dependency until OTLP is needed |
| Quality loop | **Evaluation is first-class** (golden set, hit@k, MRR, abstain rate per config version) | Tuning knobs without measurement is guessing |
| Deployment | Same code locally or in containers; `rag` CLI (bash + PowerShell twins over one Python CLI); split images, all-in-one image, GHCR releases | One command / double-click for everyone |
| License | MIT (switch to Apache-2.0 if a patent grant is wanted) | Permissive, common for frameworks |

Where these choices deviate from the original spec, architecture.md §13 lists each one with its reason.

## 3. Configuration philosophy

Every value lives in **one typed config schema** (satisfies "nothing hardcoded"), but it is surfaced in tiers:

- **Essentials** — shown on each stage page (2–4 fields). What most people change.
- **Advanced** — collapsed on the same page. Rarely needed, still explained.
- **Expert** — YAML only (import/export), not in the UI.
- **Presets** — `Balanced` (default), `High accuracy`, `Low latency`, plus hardware presets `Laptop CPU` / `GPU workstation`.

Settings are split by lifecycle:

- **Index-time** (source, parsing, chunking, embedding, index) — baked into vectors; changing them marks the
  chatbot **stale** and requires a rebuild. Badged "requires rebuild" in the UI.
- **Query-time** (retrieval, fusion, reranking, context, agent, generation, cache, memory, privacy-at-query) —
  take effect immediately as a new config version, no rebuild.

The schema carries UI metadata (label, help, tier, stage, requires-rebuild, min/max), and the frontend renders
stage pages **from the schema**, so config, UI and docs cannot drift. Full field list: architecture.md §4.

Infrastructure settings (service URLs, ports, API key, Qdrant mode, data roots) are **environment variables**
(`.env`), not chatbot config — the same image runs anywhere.

## 4. Pipeline stages (what's configurable, at a glance)

| Stage | Essentials | Advanced |
|---|---|---|
| Source | type (local folder / uploads), path, file types | include/exclude globs, recursive |
| Parsing | OCR (off / auto / force), tables (markdown / off) | strip headers & footers |
| Chunking | strategy (structure-aware ★ / fixed), size (tokens), overlap % | section-path headers on chunks |
| Embedding | provider + model (dims auto-detected) | batch size |
| Index | — (defaults) | HNSW m / ef_construct, int8 quantization |
| Retrieval | mode (hybrid ★ / dense / keyword), candidates per retriever | search ef, filterable metadata fields |
| Fusion | RRF ★ / DBSF | RRF k |
| Reranking | on/off, model, final chunk count | min relevance score |
| Context | token budget, dedup on/off | near-duplicate threshold, compression (off / extractive) |
| Agent | max retries, confidence threshold, answer verification on/off | allowed strategies (rewrite / decompose / broaden), on-fail (flag / abstain) |
| Generation | model, temperature, system prompt | prompt template, max tokens, context window, thinking on/off |
| Cache & memory | cache on/off, similarity threshold, memory on/off | cache / history capacity, turns kept |
| Privacy | entity types to redact | apply at ingest / prompt / logs |
| Telemetry | level (minimal / standard ★ / verbose) | retention |

## 5. What changes vs. the current codebase

The current Codex code is replaced, not patched. Kept as ideas: the service split, Ollama + Qdrant + BGE choice.
Fixed by design (from the review):

- Ingestion never running (queued flag), invalid Qdrant point IDs, removed `client.search` API → new job model,
  deterministic UUIDv5 point IDs, Qdrant Query API.
- Reranker fallback that always abstains, mixed-scale confidence → calibrated confidence (architecture.md §6.4).
- Fake retries (same embedding + noise string) → real reformulation with a new embedding.
- Blocking CPU work on the event loop → worker process + threadpool; batched, pooled model calls.
- In-memory BM25 + brute-force "HNSW" → Qdrant native sparse vectors + server-side fusion.
- Page-bound chunking, duplicated tables, weak titles → structure-aware markdown chunking across pages.
- Global cache leaking across users, stale after re-ingest → cache scoped per chatbot + index version.
- Regex-only PII with false positives → validated detectors (Luhn, IBAN checksum, phone parsing), optional NER.
- Invisible log fields, no request summary → one-line request logs + a queryable trace store.
- Streamlit → React SPA. Missing docs → plan/architecture/setup/extending.

Repo hygiene: **`dataset/` (copyrighted books) is git-ignored and never pushed**; a small public-domain sample
corpus ships in `data/sources/sample/` so the first run works out of the box.

## 6. Milestones (build order)

Each milestone ends green: lint, types, tests, and a runnable demo of what it adds.

| # | Milestone | Delivers | Done when |
|---|---|---|---|
| M0 | Repo foundation | New layout, `uv` + lockfile, ruff/mypy/pytest, Vite scaffold, CI, `.env.example`, licence, sample corpus, old code removed | `rag doctor` and CI pass on an empty app |
| M1 | Core | Config schema + presets + registry, providers (Ollama, OpenAI-compatible) with batched embeddings, SQLite storage, JSON-schema endpoint | Schema renders to JSON Schema; provider contract tests pass |
| M2 | Ingestion | Sources (local folder, uploads), parsers (PDF + OCR, MD/TXT), chunkers, ingest-time privacy, `VectorStore` (server + embedded), incremental sync | Sample corpus indexes in both Qdrant modes; re-run skips unchanged files |
| M3 | Jobs | Worker, job/stage/item tables, cancel/resume, build pipeline with stage telemetry, smoke test, active-collection swap | Build runs from CLI; progress visible via API; kill-and-resume works |
| M4 | Query pipeline + eval | Hybrid retrieval, fusion, reranker, dedup, extractive compression, token budget; golden-set eval harness (CLI) | Hybrid + rerank beats dense-only on hit@5 / MRR for the sample set; latency budgets measured |
| M5 | Agent | State machine, follow-up condensing, cache, memory, verification, streaming, abstention | Scenario tests: follow-up, zero results, low confidence, cache hit, verify-fail |
| M6 | API | REST + SSE routes, optional API key, limits, CORS, OpenAPI → generated TS client | Contract tests; client regenerates cleanly |
| M7 | Frontend | Design system + shell, Chatbots home, Setup (schema-driven), Build monitor, Chat + trace drawer, Telemetry, Evaluate | End-to-end: create → build → chat → inspect trace → compare two versions, in the browser |
| M8 | Containers & scripts | Dockerfiles (api, ui, aio), compose (profiles + GPU override + release), `rag` CLI, double-click launchers, GHCR multi-arch release workflow | Fresh machine: clone → `rag up` → working app; same for `rag dev` and `rag run` |
| M9 | Docs & hardening | README quickstart, extending guide, security pass, load test of the query path | A newcomer follows README alone; p95 budgets met on the reference machine |

Stretch (after M9): DOCX/HTML parsers, more data sources (S3, Confluence, SharePoint), Postgres backend.

## 7. Testing strategy

- **Unit**: chunkers, fusion, confidence, privacy detectors, cache promotion, agent transitions (pure functions, no I/O).
- **Contract**: providers and vector stores against fakes and against real Qdrant embedded mode in CI.
- **Scenario**: agent end-to-end with a fake LLM — follow-up, zero results, low confidence → retry → abstain, verify-fail.
- **API**: FastAPI TestClient incl. SSE.
- **Frontend**: Vitest for logic and components; the full browser flow was verified manually (a Playwright
  suite is still open, §9).
- **Eval**: labelled Q/A set over the sample corpus (`data/eval/sample-golden.jsonl`); reported per config version.

## 8. Open items

- Package / product name (placeholder `ragkit`).
- Licence: shipped as MIT; switch to Apache-2.0 if a patent grant is wanted.
- Reference machine for latency budgets (your CPU/GPU, RAM).

## 9. Status

| Milestone | Status | Notes |
|---|---|---|
| M0 Repo foundation | Done | Legacy code removed; uv lockfile; ruff, mypy, Biome; CI workflow; MIT licence; sample corpus |
| M1 Core | Done | Config schema + presets, providers (Ollama, OpenAI-compatible), SQLite storage |
| M2 Ingestion | Done | pdfium parser (measured 7× faster than pdfminer), structure-aware chunking, incremental sync |
| M3 Jobs | Done | Worker, honest statuses, cancel/resume, process pool with in-process fallback |
| M4 Query + eval | Done | Hybrid retrieval, fusion, reranker (default chosen from a benchmark), eval harness |
| M5 Agent | Done | Condense, route, cache, decompose, retry, verify, abstain, streaming |
| M6 API | Done | REST + SSE, API key, limits, filter allowlist, upload checks |
| M7 Frontend | Done | Five screens, responsive, light/dark; verified in a browser end to end |
| M8 Containers & scripts | Built, not run here | No Docker on the build machine; CI builds and smoke-tests the images |
| M9 Docs & hardening | Partly | Docs done; still open: Playwright e2e, a load test, a real-Ollama end-to-end run, OTLP exporter |

Backend: 156 tests, 95 % line coverage. Frontend: 17 tests. Lint, format and type checks are clean on both.

## 10. Next: a production-ready service (audit of November 2026)

Goal: a company finds Archie on GitHub, runs a few commands, and serves a chatbot over its own documents to its own
users, safely, at reasonable load (tens of concurrent chats per node, hundreds of chatbots, 100k+ passages).

**Fixed in the audit:** cached answers ignored search filters (a filtered question could get an unfiltered answer);
conversation memory was shared between chatbots that saw the same session id; deleting a chatbot left its uploaded
files and cached answers behind; nginx dropped its security headers (CSP, frame denial) on the pages themselves;
every request scanned all chatbots to find one.

**Next cycle (agreed November 2026):** F1 Models pane (done: Claude through the official SDK, OpenAI, Gemini,
Ollama and OpenAI-compatible connections added in the app with a live check and encrypted keys, a model per chatbot
stage); F2 a short note on every setting choice (done: gain, cost and when it applies, shown as you edit); F3 groups of sources
per assistant with a question router (done: a chatbot also searches other chatbots, each with its own reader and
index; a local naive Bayes router picks the likely ones, searches several when unsure, and a front door needs no
files of its own); G1 claim check (done: a local entailment model checks each answer sentence against the
passage it cites, by default; unbacked sentences are marked, and abstain mode replaces mostly unbacked answers); G2 feedback and gaps (done: thumbs up or down on every
answer, shared pages too; Status lists the most asked unanswered or unhelpful questions); G3 golden sets drafted for you (done: drafted
from the documents, kept per chatbot, re-run after every rebuild or settings save, each question marked better or
worse); F4 connectors with incremental sync (Jira, Confluence, SharePoint/OneDrive, S3, Google
Drive, read-only databases, websites) that keep their fields as structured data (done: scheduled sync for every
source, websites, S3, read-only databases, Confluence, Jira, SharePoint/OneDrive, Google Drive and Notion, with
accounts owners add once and C4 screening; H2 scoped keys done); F5 structured answers (filters and
counts from fields) and an entity layer; F6 optional graph expansion. Postgres, the load test and single sign-on
follow F4. The order was refined by the ideas review in §11.

**Done in the scale cycle:** B1 for one machine (conversation memory and rate limits in the database, so several
API processes serve together: `RAG_API_REPLICAS`; database work, cache lookups and password checks off the event
loop), B2 (shared per-visitor limits plus a daily ceiling per shared chatbot), B4 (`rag backup` and `rag restore`;
missing indexes rebuild). Next for B1: Postgres for several machines; B3 load test.

**Done in the security cycle:** D1, D2, D3 (images, audio and video, CSV, JSON, email, EPUB, OpenDocument),
D4 (every reader in published images), C2 (deleting a chatbot erases its enrichment results; the change history
keeps a year), C5 (dependency scans in CI), plus the fixes listed in the November security audit below.

**Done in phase A:** A1 (share link and website widget, chat-only and rate-limited per visitor), A3 (live model
check in the setup assistant, with Archie's built-in search model when the usual one is missing), A4 (folder picker),
A5 (HTTPS profile with automatic certificates), A2 (accounts: owners, editors and viewers, invitation links,
server-side sessions, an audit log). Next for A2: single sign-on (OpenID Connect) for Google, Microsoft and Okta.

| Phase | Item | Why |
|---|---|---|
| A Ship to customers | A1 Share a chatbot: public chat page and embeddable widget, chat-only keys scoped to one chatbot, allowed origins | Today the only key is the admin key, so nobody else can be given the chatbot |
| | A2 Accounts and roles (owner, editor, viewer), password or SSO sign-in, audit log | One shared key cannot be revoked per person |
| | A3 Model step in the setup assistant: detect Ollama and models, or a cloud provider key, checked live; local embeddings by default | A missing model is found only when the first build fails |
| | A4 Folder picker over the allowed data folders, with file counts | Typing a server path is not a Mac journey |
| | A5 HTTPS by default (Caddy profile, automatic certificates), `rag deploy --domain` | Plain HTTP today |
| B Holds under load | B1 Optional Postgres state store, memory in the database, database calls off the event loop | SQLite and in-process memory limit Archie to one API process |
| | B2 Rate limits and quotas per key and per chatbot | None today |
| | B3 Published load test (sizing guide per model server) | Scale claims need numbers |
| | B4 Backup and restore (`rag backup`) | No recovery path today |
| C Security and privacy | C1 Hashed, rotatable keys stored in the database | Keys live in environment variables |
| | C2 Retention and erasure: question storage off, redacted or full per chatbot; export; delete purges everything | GDPR erasure and minimisation |
| | C3 Access filters that can never be dropped (per-document permissions) | Needed before connectors bring permissions; the broaden retry drops user filters by design |
| | C4 (done) Prompt-injection defences for untrusted sources: hidden text stripped, instruction-like passages flagged | Connectors and web pages are untrusted |
| | C5 Dependency and image scanning in CI (pip-audit, npm audit, Trivy), SBOM | Supply chain |
| D Reads everything | D1 Images (PNG, JPEG, TIFF, WebP) through OCR | Scans and screenshots are common |
| | D2 Audio and video through local transcription (faster-whisper), timestamps cited like pages | Meetings, calls, lectures |
| | D3 CSV, JSON, email (.eml, .msg), EPUB, RTF, OpenDocument | Everyday formats |
| | D4 Release image ships the layout reader, so Office files are never skipped | The welcome screen promises them |
| E Parity with RAGFlow | E1 MCP server; E2 connectors with incremental sync (S3, Drive, SharePoint, sitemap, Confluence, Notion); E3 auto metadata and filters; E4 document summaries and page index; E5 graph and tree (deferred); E6 multilingual | See the RAGFlow comparison |

Order: A1, A3, A4 with C1 and C2 first (they make Archie something a client can run and hand out), then D1 and D2,
then B1 and B2, then E.

### Security and robustness audit (November 2026)

| # | Finding | Fix |
|---|---|---|
| 1 | With the HTTPS profile and no admin key, an install without accounts was open to the internet as owner | Without accounts or a key, only this machine and private networks get in; others see how to set up the owner |
| 2 | Behind the HTTPS proxy the sign-in cookie was not marked Secure (nginx passed on `http`) | nginx forwards the proxy's scheme; Caddy adds HSTS |
| 3 | The all-in-one image served pages without CSP or frame protection | The API sets the same headers nginx does |
| 4 | Model-server errors (with internal addresses) reached anyone asking, including share-link visitors | A plain message; details stay in the trace |
| 5 | Viewers could read a chatbot's share token and publish it | Only editors see share tokens |
| 6 | Share and invitation tokens were written to the nginx access log | A redacting log format |
| 7 | The change history grew forever | Kept for a year |
| 8 | Enrichment results outlived a deleted chatbot | Stored per chatbot and erased with it |
| 9 | One hostile or huge file could exhaust the host's memory | The worker container has a memory ceiling (`RAG_WORKER_MEMORY`) |
| 10 | Uploading a file with an existing name silently replaced it | Kept as "name 2.pdf", as the Finder does |
| 11 | Python 3.10 reached end of life, and the patched filelock and Pillow no longer support it | Python 3.11+; filelock 4.2.9, Pillow 13 |
| 12 | No dependency scanning | pip-audit and npm audit in CI, plus header and log-redaction smoke tests of the images |

Still open: Postgres for several machines (B1) and single sign-on. Prompt-injection screening for untrusted
sources (C4) is done: hidden page text is never read, and wording aimed at an AI is flagged, and removed from
websites.

## 11. Ideas review: what a better RAGFlow needs (November 2026)

Ideas gathered from reported RAGFlow problems, checked against Archie. Most of the core is already here: one
container and one command, embedded stores, hybrid search with rank fusion and a reranker, citations checked,
abstaining with the closest passages, per-file time and memory limits with plain failure reasons, page-level OCR,
header-repeating table chunks, small-to-big context, a chunk inspector with edits, a per-request trace, golden-set
evaluation per config version, backups, and keys and settings exported as YAML.

**Adopted** (G = trust layer, H = reach and operations):

| Item | What | Why it fits |
|---|---|---|
| G1 Claim check (done) | Split each answer into cited sentences; a small local entailment (NLI) model checks each against its passage; unsupported sentences are flagged or removed; a support score per answer | The strongest anti-hallucination step, local and cheap; today's check is whole-answer (citations exist, or one LLM call) |
| G2 Feedback and gaps (done) | Thumbs up/down on answers (shared pages too); Health lists the most asked unanswered questions, which show what the documents lack | Cheap, and tells owners what to add |
| G3 Golden set drafted for you (done) | Draft questions from the documents (enrichment already writes them), people keep or edit them; the set re-runs when settings are saved and shows what got better or worse | Turns F2's notes into measured results; removes the hardest step of evaluation |
| G4 Show in document | A citation opens the original page with the passage highlighted (positions from the PDF text layer or the layout reader) | The most trusted way to show evidence |
| G5 Source dates | Citations show each document's date; old ones are marked; a newer conflicting source is preferred and noted | Stale policies are a common wrong answer |
| G6 Replay | Re-ask a past question on another settings version or model and compare side by side | Pairs with changing components on the go |
| H1 OpenAI-compatible endpoint | `/v1/chat/completions` per chatbot with a scoped key, so Open WebUI, Slack bots and other tools can use a chatbot | Big reach for little code; alongside the MCP server (E1) |
| H2 Scoped keys (done) | Keys limited to one chatbot and to asking or managing (C1 made concrete) | Needed by H1 and E1 |
| H3 Cost per answer | Price per model for paid providers; cost shown in the trace and per chatbot on Health | Paid models are now one click away |
| H4 OpenTelemetry export | Optional OTLP export of request traces to Langfuse, Phoenix, Grafana or Datadog | Fits existing observability stacks |
| H5 Safe upgrades | `rag up` takes a backup before a new version migrates the database; an API stability note | RAGFlow 1.0 upgrades were irreversible |
| H6 Kubernetes | Helm chart with resource requests and limits, readiness probes, separate API and worker | Companies that deploy for customers expect it |
| H7 Security policy and fuzzing | SECURITY.md (how to report), SBOM in releases, malformed-file tests on every reader | RAGFlow's CVE record is the top enterprise worry |
| H8 Retry failed files | One click on Builds re-runs only the files that failed | Small, removes a common frustration |
| D5 Test OCRia-nano-1 | Run LlamaIndex's OCRia-nano-1 (8.1M parameters, CPU, ONNX models run through LiteParse) side by side with today's readers (pdfium text with RapidOCR, and the Docling layout reader) on the ingestion benchmark (`bench/`) plus a set of real scans. Compare passages found first, text accuracy where the true text is known (character error rate), tables, reading order, seconds per page and memory on CPU, and install size. Adopt it only as an optional reader, and only if it wins clearly on Archie's own documents | Its model card claims better scores than Marker and Tesseract at a fraction of Docling's cost, but those scores are its own. Its licence allows free commercial use only below $2M revenue and $2M funding, and never in a product that competes with LlamaParse, so it can't be Archie's default or ship in the MIT image: at most an opt-in reader the owner installs and accepts |
| F5 (extended) | Spreadsheets and CSVs also stored as real tables; numeric questions answered by a read-only, validated SQL query | Embedding rows of numbers is where table answers go wrong |

**Left out, and why:**

- Rewriting in Go or Rust, or one binary: no user gain; one container and `pip install` already start in minutes.
- Swapping Qdrant for pgvector or sqlite-vec: churn without a gain; Postgres (B1) stores state, Qdrant keeps vectors.
- Cloud parsing (LlamaParse, Unstructured) by default: it sends company documents to a third party; local readers
  already cover scans and layouts. Possible later as an opt-in connection.
- A policy engine (OpenFGA, Cedar) and multi-tenant isolation: one install serves one company; the single role
  rule plus per-document access (C3) and SSO cover it. SCIM after SSO, if customers ask.
- Automatic hardware tuning: the readers already run with limits; a GPU check can pick the speech model later.
- Contradiction detection across sources: unreliable without an extra model call per answer; G5 handles the
  common case, stale versus current documents.
- A visual agent canvas and a code sandbox: they caused most of RAGFlow's CVEs; agents connect through MCP and H1.
- Sampling live traffic with an LLM judge: costly; G1 scores every answer locally instead.
- Answer-style templates (comparison, table extractor): the presets and chunking templates cover them.

**Order:** F3 groups and router (done); G1, G2 and G3 (done; they measure quality before connectors bring volume); F4 connectors
with C4 and H2 (done); H1 and E1; D5 the OCRia-nano-1 test (independent of the rest, so it can run any time); G4, G5; F5 with spreadsheet tables; H3 to H8 as they fit; then G6, B1 Postgres, SSO, F6.
