# Archie

[![CI](https://github.com/HassanRaza1313/archie-rag/actions/workflows/ci.yml/badge.svg)](https://github.com/HassanRaza1313/archie-rag/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/HassanRaza1313/archie-rag)](https://github.com/HassanRaza1313/archie-rag/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Turn a folder of documents into a chatbot that shows its sources. Archie is an agentic RAG framework: point it at a
folder, tune each pipeline stage in a UI, build, ask questions with cited answers, and see exactly what every request
retrieved and decided. (The Python package and CLI are called `ragkit`.)

- **Configurable pipeline, explained.** Source → parsing → chunking → embedding → index → hybrid retrieval → fusion
  (RRF/DBSF) → reranking → context → agent → generation → cache & memory → privacy → telemetry. Each stage shows
  its essential settings with one-line help; changing one shows what you gain, what it costs and when it applies;
  advanced settings are one click away; three presets cover most needs.
- **Bounded agent.** Condenses follow-ups, retries weak retrievals with a rewritten or broader search, abstains with
  the closest passages instead of guessing, and checks each sentence of an answer against the passage it cites
  with a small local model, marking any the sources don't back.
- **Exact figures.** Totals, counts and rankings are calculated from spreadsheets and record fields with a read-only
  query, not read off the text. The answer cites the result and shows the query.
- **Known costs.** With paid models, every answer shows what it cost, and Status adds it up per chatbot.
- **Evidence you can see.** A source opens on its original page with the passage highlighted (PDFs and images), and
  shows when the document was last changed. Old sources are marked; where sources disagree, the newer one wins.
- **Your documents where they already live.** A folder, uploads, a website, or a connected service: Confluence,
  Jira, SharePoint and OneDrive, Google Drive, Notion, Amazon S3 (or MinIO, R2) and databases, read-only. Owners
  add each account once, checked live and encrypted; any source checks for changes on a schedule and reads only
  what changed. Database rows and Jira issues keep their fields as structured data. Wording aimed at an AI (prompt
  injection) is flagged, and removed from web pages and services.
- **Reads what you actually have.** PDF, Word, PowerPoint, Excel, CSV, JSON, email, EPUB, OpenDocument, HTML,
  Markdown and text; images through OCR; audio and video transcribed on your own machine, cited by timestamp.
  A fast text reader
  handles simple files; complex ones (text columns, borderless tables, scans, Office files) go to an optional
  layout reader (Docling's layout and table-structure models). Each document is split by its shape: by headings,
  per section for FAQs and clauses, per slide, by table rows, or without the references list for papers.
- **Search that finds the right passage.** Optional build-time enrichment writes context, likely questions and
  keywords for each passage (contextual retrieval); answers get the text around each hit (small-to-big). A passage that
  names another document brings that one along, and people can limit a question to a folder or a kind of document.
- **Many languages.** Ranking and the answer check are measured in nine, from German to Arabic, Hindi and Chinese;
  multilingual models step in by themselves.
- **Inspect and fix ingestion.** A Documents page shows how every file was read and split, flags the ones likely
  misread, and lets you edit or exclude passages; edits are searchable at once and survive rebuilds.
- **Share it.** One switch gives a chatbot a link anyone can ask, and a one-line snippet puts it on any
  website as a chat button. Visitors can only ask questions, rate-limited; HTTPS comes with one profile. For other
  apps and scripts, owners make API keys limited to one chatbot and to asking or managing, revocable at once.
- **Sign in with work accounts.** Google, Microsoft, Okta or any OpenID Connect service, next to passwords, with three
  access levels and a history of every change.
- **Right answers for the right people.** Limit a folder to chosen people; nobody else's answers, totals or sources ever
  draw on it.
- **Works with other tools.** Every chatbot is also a model on an OpenAI-compatible endpoint (Open WebUI, Slack bots,
  any OpenAI client) and a tool on an MCP server (Claude and other AI agents), with the same checked, cited answers.
- **Builds as jobs.** Incremental, resumable, cancellable, with a live stage timeline and zero-downtime index swaps.
- **Telemetry that explains.** Per request: candidate funnel, agent decisions, latency waterfall, top chunks with
  dense and keyword ranks. Per build: stage counts, failures and a corpus profile. Correlated logs, Prometheus
  metrics, SLOs with burn-rate alerts, and a Health page that says it in plain words. People rate answers with a
  thumbs up or down, and Health lists the questions most often left unanswered: what your documents lack.
- **Measured, not guessed.** Golden-set evaluation (hit@k, MRR, passage-level hits, abstain rates) per config
  version, compared side by side, plus an ingestion benchmark (`bench/`) on deliberately hard documents. Archie
  drafts the test questions from your documents; you keep or edit them, and they re-run after every rebuild or
  settings change, marking each question that got better or worse.
- **Runs on your choice of models.** Claude, OpenAI, Gemini, Ollama or any OpenAI-compatible server, added in
  Preferences with a live check; each chatbot picks its own, and switching is one click.
- **One front door over many collections.** A chatbot can also search other chatbots; a local router sends each
  question to the likely ones, searches several when unsure, and shows its reasoning in the trace.
- **Runs anywhere.** Plain local code, split Docker services, or one all-in-one container. Embedded or server
  Qdrant. Several API processes on one machine, or several machines with PostgreSQL and a Helm chart, and `rag backup` / `rag restore` for one-file backups.

## Quick start

```bash
git clone https://github.com/HassanRaza1313/archie-rag.git && cd archie-rag
./scripts/rag.sh setup     # Windows: .\scripts\rag.ps1 setup
./scripts/rag.sh up        # Docker → http://localhost:8080   (or: rag dev → http://localhost:5173)
```

Then **Continue** → name your chatbot → choose its documents (the sample folder is filled in) → pick an answer
style → **Create**. Archie builds it and opens Ask. To skip building the images, use the published ones:
`./scripts/rag.sh up --release`, or the all-in-one container in [setup.md](setup.md). Requirements, every command, containers and troubleshooting:
[setup.md](setup.md).

## Security

Report vulnerabilities privately: see [SECURITY.md](SECURITY.md).

## Documentation

| Document | Contents |
|---|---|
| [setup.md](setup.md) | Running locally or in Docker, the `rag` commands, configuration, security defaults |
| [architecture.md](architecture.md) | How it works, the agent, telemetry, API, measured performance, design deviations |
| [plan.md](plan.md) | Goals, decisions, milestones and status |
| [docs/extending.md](docs/extending.md) | Adding a data source, file format, model provider or PII detector |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Picking up the code: where to start, checks, releasing |
| [CHANGELOG.md](CHANGELOG.md) | What each release contains, and known limits |
| [PRODUCT.md](PRODUCT.md), [DESIGN.md](DESIGN.md) | Who it is for, product principles, the interface system |

## Development

```bash
cd backend && .venv/bin/python -m pytest          # ruff + mypy configured in pyproject.toml
cd frontend && npm test && npm run lint && npm run typecheck
```

CI runs both on Linux, Windows and macOS, builds every image and smoke-tests the all-in-one container.

## License

MIT, see [LICENSE](LICENSE). The sample corpus in `data/sources/sample` is original and free to use.
