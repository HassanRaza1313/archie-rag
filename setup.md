# Setup

> Companion to [plan.md](plan.md) and [architecture.md](architecture.md). Every command below exists in
> `scripts/rag.sh` (macOS, Linux, Git Bash) and `scripts/rag.ps1` (Windows). PowerShell spells flags as
> `-WithOllama`, `-Gpu`, `-Release`, `-Build`, `-Volumes`, `-Yes`.

## 1. Choose how to run it

| Mode | Command | Good for | Needs |
|---|---|---|---|
| **Docker, split services** ★ | `rag up` | Using it on any machine | Docker with Compose v2 |
| Docker + bundled Ollama | `rag up --with-ollama` (`--gpu` for NVIDIA) | Machines without Ollama | Docker (+ NVIDIA toolkit) |
| Prebuilt images | `rag up --release` | Servers, pinned versions | Docker; pin a version with `RAG_VERSION` in `.env` |
| **All-in-one container** | see §4 | Quickest try-out | Docker |
| **Local development** | `rag dev` | Changing the code (hot reload) | Python 3.11+ (or uv), Node 22.12+ |
| Local, no Docker | `rag run` | Machines where Docker is not allowed | Python 3.11+, Node 22.12+ |

Model servers are never inside the app image. Use Ollama on the host (best on macOS, where Docker has no GPU),
the optional Ollama container, or any OpenAI-compatible server (LM Studio, vLLM, llama.cpp, OpenAI). Every
component is addressed by URL in `.env`, so mixing works: for example `rag dev` with Qdrant in Docker and Ollama on
a GPU box.

## 2. Quick start

```bash
git clone https://github.com/HassanRaza1313/archie-rag.git && cd archie-rag
./scripts/rag.sh setup          # Windows: .\scripts\rag.ps1 setup   (or double-click scripts\start-windows.bat)
./scripts/rag.sh up             # or: ./scripts/rag.sh dev  for local development
```

Open http://localhost:8080 (Docker) or http://localhost:5173 (dev), then:
**Create your first chatbot** → name it → keep the sample folder and *Balanced* → **Create and build** → **Ask your first question**.

`setup` is idempotent. It creates `.env` from `.env.example`, installs the backend (with `uv sync --frozen` when uv
is available, otherwise a virtualenv and pip), installs the frontend when Node is present, and offers to pull the
default models into Ollama (`--yes` accepts).

Default models: chat `qwen3.5:9b`, embeddings `nomic-embed-text` (both via Ollama). The reranker
(`ms-marco-MiniLM-L-6-v2`, ~90 MB) downloads automatically on first use into `.ragkit/models` (Docker: the
`model_cache` volume).

## 3. Commands

| Command | What it does |
|---|---|
| `setup [--yes]` | Dependencies, `.env`, optional model pull |
| `doctor` | Checks Python, data roots, Qdrant, Ollama and the default models, reranker, Node, Docker, free port |
| `dev` | API with auto-reload (+ in-process worker) and the Vite dev server; one terminal, Ctrl-C stops both |
| `run` | Builds the UI once, then serves UI + API + worker from one local process |
| `up [--with-ollama] [--gpu] [--release] [--build]` | Starts the Docker stack and waits for health checks |
| `down [--volumes]` | Stops it (`--volumes` deletes all data, after confirmation) |
| `build [--tag X] [--push]` | Builds the `api`, `ui` and `aio` images (`--push`: multi-arch with buildx) |
| `logs [service]`, `status` | Container logs and state |
| `models pull` | Pulls `RAG_PULL_MODELS` with host Ollama, or with the Ollama container if Ollama isn't installed |
| `kb list`, `kb build NAME --config kb.yaml [--preset P]`, `kb export NAME` | Headless chatbot management (CI, servers) |
| `eval NAME golden.jsonl [--version V]` | Retrieval evaluation from the terminal |
| `backup [FILE]` | Saves chatbots, settings history, people, the change history, passage edits and uploads to one file (default `backups/`), while Archie runs |
| `restore FILE` | Replaces all of that with a backup (after confirmation; the Docker stack is stopped and restarted). Indexes the vector store no longer has are rebuilt |
| `reset` | Deletes local state in `.ragkit` (after confirmation) |

Headless example (`kb.yaml` is merged over the preset):

```yaml
source: { path: data/sources/sample }
chunking: { chunk_size: 400 }
rerank: { top_n: 4 }
```

## 4. Containers

One Dockerfile (`deploy/docker/Dockerfile`), three targets:

| Target / service | Contents | Port |
|---|---|---|
| `api` | FastAPI app; the same image runs the `worker` service (`ragkit worker`) | 8000 |
| `ui` | Built SPA on unprivileged nginx; proxies `/api` to `RAG_API_UPSTREAM` with buffering off for streams | 8080 |
| `aio` | API + worker + UI + embedded Qdrant in one container | 8000 |
| `qdrant/qdrant:v1.20.0` | Vector database | internal |
| `ollama/ollama:0.40.11` (profile `ollama`) | Model server, plus a one-shot `ollama-init` that pulls models | internal |

All-in-one, no clone needed:

```bash
docker run -d -p 127.0.0.1:8000:8000 \
  -v "$PWD/my-docs:/data/sources:ro" -v ragkit_state:/data/state -v ragkit_models:/data/models \
  -e RAG_OLLAMA_URL=http://host.docker.internal:11434 --add-host host.docker.internal:host-gateway \
  ghcr.io/hassanraza1313/ragkit-aio:latest
```

Volumes (split setup):

| Volume | Mounted at | Holds |
|---|---|---|
| `${RAG_SOURCES_HOST_DIR:-./data/sources}` (read-only bind) | `/data/sources` | Your documents |
| `ragkit_state` | `/data/state` | SQLite (chatbots, versions, jobs, traces, cache), uploads |
| `qdrant_data` | `/qdrant/storage` | Vectors |
| `model_cache` | `/data/models` | Reranker model files |
| `ollama_models` | `/root/.ollama` | Ollama models (profile `ollama`) |

**Your documents in Docker:** containers only see mounted folders. Put files under `data/sources/`, set
`RAG_SOURCES_HOST_DIR=/path/to/docs` in `.env`, or use the **Uploads** source type in the UI. In the chatbot's
Source stage use the container path, for example `/data/sources/my-folder`.

**Host Ollama from containers:** the default `RAG_OLLAMA_URL=http://host.docker.internal:11434` works on Docker
Desktop; on Linux the compose file maps `host-gateway`, and Ollama must listen beyond localhost
(`OLLAMA_HOST=0.0.0.0`).

Image practices: multi-stage builds, locked dependencies (`uv.lock`, `package-lock.json`), pinned base images,
non-root user, health checks, `depends_on: service_healthy`, ONNX reranker (no PyTorch), OCR optional
(`RAG_INSTALL_OCR=true` at build time), layout reader optional (`RAG_INSTALL_LAYOUT=true`: CPU-only PyTorch, about
1.5 GB more).

### Kubernetes

```bash
helm install archie oci://ghcr.io/hassanraza1313/charts/archie \
  --set secrets.RAG_API_KEY=... --set env.RAG_OLLAMA_URL=http://ollama:11434
```

(From 0.2.0 on; from a checkout, use `deploy/helm/archie` in place of the address.) It runs the API, the build worker, the
web server and Qdrant, with resource limits, readiness probes and a network policy that keeps others away from Qdrant.
[values.yaml](deploy/helm/archie/values.yaml) lists every option.

- Set `secrets.RAG_API_KEY`: without it, anyone who can reach the service owns it until people have accounts. The chart
  refuses an ingress without a key.
- The API and worker share one database file, so they run on the same node; `api.replicas` adds copies there. Upgrades
  stop the old version first, which means a short pause.
- `helm uninstall` keeps the state volume. Delete the `...-state` claim yourself to erase the chatbots.

### Serving a chatbot to other people
1. Point a domain at the server and open ports 80 and 443.
2. In `.env`, set `RAG_DOMAIN=chat.example.com` and a long random `RAG_API_KEY` (this is the admin key; keep it to
   yourself).
3. `docker compose -f deploy/compose.yaml --env-file .env --profile https up -d`. Caddy gets and renews the
   certificate; Archie is at `https://chat.example.com`.
4. In Ask, press **Share** and switch on **Anyone with the link can ask**. Send the link, or paste the embed snippet
   into your website: a chat button appears in the corner and opens the chatbot in a panel.

People with the link can only ask that one chatbot questions (`/api/share/<token>/…`); settings, documents, other
chatbots and the activity log still need the admin key. Each visitor may ask `RAG_SHARE_RATE_PER_MINUTE` questions
a minute (default 20), and one shared chatbot answers at most `RAG_SHARE_QUESTIONS_PER_DAY` questions a day across
all visitors (default 1000), a ceiling on the model bill. **Reset Link** in the Share sheet stops the old link and every embed at once. Shared pages may
be framed by any site; every other page refuses framing.

### Models
Open **Preferences** and, under **Models**, press **Add Provider…**: Claude, OpenAI, Gemini, Ollama on another
computer, or any server that speaks the OpenAI API (vLLM, LM Studio, llama.cpp, OpenRouter). Paste the key or the
address; Archie lists the models it finds before saving, so a wrong key never gets saved. Each chatbot then picks
its models in **Manage > Settings**, and the setup assistant offers them for new chatbots. Mix freely: Claude for
answers, a local model for enrichment, Archie's built-in model for search. Claude has no search (embedding) models.

Only owners add or remove providers. Keys are encrypted on the server (`RAG_SECRET_KEY`, or a key generated into
the state folder) and never shown again. Backups leave that secret out, so after restoring onto another machine,
add the keys again. A provider in use by a chatbot can't be removed until the chatbot uses another.

### Groups and a front door
Keep different kinds of documents in their own chatbots (HR policies, engineering notes, meeting recordings), each
read and split its own way. Then, in another chatbot's **Manage > Settings > Retrieval**, turn on the ones it should
**Also search**. For each question, a fast local router picks the likely chatbots from the words they use (or the
one the question names) and searches only those; when unsure it searches several and merges the results. A chatbot
can also have no files of its own: create it with **Uploads**, upload nothing, pick its groups and build. That gives
everyone one front door. Sources in answers show which chatbot each passage came from, and **How Archie found
this** shows why the router chose it. Anyone who can ask the front door, including through a share link, can read
the groups' documents through it.

### More chats at once
Set `RAG_API_REPLICAS` (say 3) and make `RAG_API_PORT` a range (`8000-8002`), then `rag up`. Each API process
serves chats on its own CPU core; conversation memory and rate limits live in the database, so the processes agree,
and the `ui` proxy spreads requests over them (restart `ui` after changing the count). With the `observability`
profile, Prometheus scrapes each one. This scales one machine.

### How many people it can serve
Measured on GitHub's standard runner (4 processor cores, 16 GB, no graphics card) with 1,000 documents, default
settings, and a stand-in model that starts after 0.3 s and writes 50 words a second. Everyone asks again the moment they
have their answer, which real people don't:

| People asking non-stop | Answers per minute | First word, typical | First word, slowest 5% | Failed |
|---|---|---|---|---|
| 1 | 39 | 1.1 s | 1.7 s | 0 |
| 8 | 67 | 5.6 s | 7.4 s | 0 |
| 32 | 69 | 18.4 s | 26.4 s | 0 |

So such a machine gives about 65 answers a minute, enough for some 60 people who each ask once a minute. Past that
people wait longer; nothing fails. Nearly all the work is ranking passages, so to serve more:

- add processor cores, or more API processes or machines (above and below);
- lower **Settings › Retrieval › Candidates**: half the candidates is about half the ranking work;
- keep the answer cache on. It was off for this test.

Your model server adds its own limit, usually the lower one. Measure both together on your own machine:

```
cd backend
uv run python ../bench/live.py load --model qwen3.5:9b --users 1,4,16
```

`live.py ask` checks the answers instead: a small real model (Qwen 3.5 2B on Ollama, no graphics card) gets 10 of 10
right on the sample documents, two of them questions it must decline. Both run every week on GitHub (`measured`).

### Several machines (PostgreSQL)
Archie keeps its state in one SQLite file, which only one machine can use safely. To run it on several, give them:

1. **A PostgreSQL database** (14 or newer): `RAG_DATABASE_URL=postgresql://user:password@host:5432/archie`. Archie
   creates its tables on first start.
2. **One shared folder** as the state folder (`RAG_STATE_DIR`), for uploaded files, spreadsheet tables and the key that
   encrypts provider keys. It must support file locking (NFS 4, Azure Files, EFS, CephFS).
3. **One Qdrant server** (`RAG_QDRANT_MODE=server`).

On Kubernetes, set `secrets.RAG_DATABASE_URL` and `persistence.accessMode: ReadWriteMany`, then raise `api.replicas` and
`worker.replicas`. The chart refuses several nodes without PostgreSQL.

To move an existing install, run `rag backup FILE`, set `RAG_DATABASE_URL`, then `rag restore FILE`. The same steps move
it back: a backup made on either database restores onto either. PostgreSQL is not copied aside before an upgrade, so take
a backup first.

### Backups
`rag backup` writes one `.tar.gz` while Archie keeps running; schedule it with cron or Task Scheduler and copy the
files off the machine. The file holds people, questions and documents: store it like the data itself. Vectors are
left out, since they are rebuilt from the documents (passage enrichment is in the backup, so a rebuild repeats no
model calls for it). Source folders are yours to back up; uploaded files are included.

### Upgrading

Take a backup, then start the new version. Before it changes the database, Archie also copies the old one to
`before-upgrade/` in the state folder and keeps the latest three. To go back: stop Archie, copy that file over
`ragkit.db` (and delete `ragkit.db-wal` and `ragkit.db-shm` if they are there), and start the old version. Uploads and
search indexes are not touched by an upgrade.

### Traces in your own tools

Set `OTEL_EXPORTER_OTLP_ENDPOINT` in `.env` to an OpenTelemetry receiver that takes HTTP, and
`OTEL_EXPORTER_OTLP_HEADERS` to its key if it needs one (`Authorization=Basic%20...`). Langfuse, Phoenix, Grafana and
Datadog's agent all offer one; their docs give the address. Docker images include what this needs; a local install
needs `uv sync --extra otel`.

### People and sign-in
A fresh install is open to whoever can reach it (it listens on 127.0.0.1 only). To require sign-in, open **People**
and create the owner account; from then on everyone signs in. Add people with **Add Person**: Archie makes an
invitation link (one use, valid a week) to send them. Access levels:

| Access | Can |
|---|---|
| Can ask | Ask chatbots questions |
| Can edit | Also create, configure, build and share chatbots, and read activity and status |
| Owner | Also manage people, read the change history and delete chatbots |

Passwords are hashed with scrypt; sessions are HttpOnly, SameSite=Strict cookies stored server-side (only their
hash), lasting 14 days. Sign-in is limited to 10 attempts a minute per address, and failed attempts appear in the
change history. A forgotten password: an owner makes a **New Password Link**. `RAG_API_KEY` keeps working as an
owner-level key for scripts and monitoring, and must be supplied to create the first owner when it is set.

#### Who sees which documents
Under **Documents › Limited folders**, an owner limits a folder to chosen people. For everyone else it doesn't exist: its
documents aren't searched, used in totals, cited, suggested as questions or opened as pages.

- Editors and owners see every document, because they manage them. Give **Can ask** to people who shouldn't.
- Shared links and "ask" keys belong to nobody in particular, so they never see a limited folder.
- When limited folders overlap, a person needs to be on every list.
- A chatbot that searches another one follows the other one's limits too.
- The limit follows the folder's name. After renaming a folder, check the list: a rule that matches nothing says so.
- What someone was told before stays in their open conversation.

Archie's limits are its own: permissions in SharePoint, Drive or Confluence are not read. Give a connected account access
only to what every asker may see, or limit its folders here.

#### What is kept of people's questions
Per chatbot, under **Settings › Telemetry › Keep questions**:

| Choice | Activity | Reused answers | Follow-ups |
|---|---|---|---|
| Off | Outcome, time and cost only | None | Not understood |
| Redacted (default) | The question with emails, phone numbers, card numbers and the like hidden | Only questions without personal data | Remembered for 12 hours as typed |
| Full | The question as typed | All | Remembered for 12 hours |

Kept questions and reused answers are deleted after **Retention** (14 days). At the foot of **Activity**, editors can
export them, and owners can delete everything at once, for example to answer an erasure request. Names of people are not
detected: choose Off if a question must never be written down. Backups made earlier still hold what they held. Changing
the choice affects new questions; delete the old ones yourself.

#### Sign in with Google, Microsoft or Okta
Under **People › Sign-in services**, choose **Add Service…**. Open Archie at the address people will use first: the
dialog shows the redirect address to give the service, and it must match.

| Service | Create | Archie needs |
|---|---|---|
| Google | Google Cloud › Google Auth Platform › Clients › Web application | Client ID and secret |
| Microsoft | Entra admin center › App registrations, with a **Web** redirect address, then a client secret | Directory (tenant) ID, client ID and secret |
| Okta | Applications › Create App Integration › OIDC › Web Application | Okta address, client ID and secret |
| Other | Any OpenID Connect service with the authorization code flow | Its issuer address, client ID and secret |

- Only people you added get in, matched by work email the first time and by the service's permanent ID from then on.
  To let everyone at a company join as **Can ask**, list its email domain.
- An email counts only when the service vouches for it: a confirmed address, a Google Workspace or Gmail address, or a
  Microsoft sign-in name of your own directory (guests are refused).
- Services need HTTPS for the redirect address, except on `localhost`.
- Passwords keep working, so an owner can always get in. Archie doesn't hear when someone leaves the company: turn off
  or remove them under People too.
- After restoring a backup without its `secret.key`, remove the service and add it again.

For anything else, owners make **API keys** in Preferences › API keys: each is limited to one chatbot or all of
them, and to asking (like someone who can ask) or managing (like an editor; never people, keys or deleting). A key
limited to one chatbot reaches only that chatbot's routes plus `/api/schema`, `/api/presets` and the system health
checks. Send it as `Authorization: Bearer rk_…`. Archie stores only a hash and shows the key once; revoking it
stops it at once, and what a key changes appears in the change history under its name. A key that is wrong or
revoked is refused even on a fresh install that has no accounts yet.

### Chat apps and AI agents

Any chatbot can be used from other software with an API key (above). Use Archie's own address, for example
`http://localhost:8080` in Docker or `http://localhost:8000` locally:

| For | Address | Notes |
|---|---|---|
| Open WebUI, Slack bots, OpenAI clients | `<archie>/v1` | Chatbots appear as models. The conversation comes from the client; system messages and sampling settings are ignored, because the chatbot's own settings decide how it answers. Sources are listed at the end of each answer |
| Claude and other MCP clients | `<archie>/mcp` | Streamable HTTP. Tools: `list_chatbots`, `ask` (a checked answer with sources) and `search` (the passages only, no chat model) |

```bash
curl http://localhost:8080/v1/chat/completions -H "Authorization: Bearer rk_…" -H "Content-Type: application/json" \
  -d '{"model": "My chatbot", "messages": [{"role": "user", "content": "How do I start?"}]}'

claude mcp add --transport http archie http://localhost:8080/mcp --header "Authorization: Bearer rk_…"
```

A key limited to one chatbot sees only that one. In Open WebUI, choose another model for titles and tags (Admin
Settings › Interface), or those requests are answered from your documents too.

### Documents in other languages
Questions and documents can be in any language your models know; there is nothing to switch on.

- **Search model:** the default `nomic-embed-text` mainly knows English. For other languages choose a multilingual one,
  for example `bge-m3` in Ollama (`ollama pull bge-m3`), under **Settings › Embedding**. Archie says so there when most
  documents aren't in English.
- **Ranking and the answer check** switch to multilingual models by themselves for Arabic, Chinese, Cyrillic, Hindi,
  Japanese and other non-Latin scripts. They download once when first needed (119 MB and 428 MB) and rank about 1.5 times
  slower. German, French and Spanish work well with the standard ones. `python bench/languages.py` shows the scores.
- Chatbots made before this version keep their instructions. Add "Answer in the language of the question." under
  **Settings › Generation › System prompt** if theirs answer in the wrong one.
- The reply when nothing is found is one fixed text: translate it under **Settings › Agent › Abstain message**.

### Asking about part of the documents
Under the question box, **Look in** limits a question to one folder. Turn on **Settings › Enrichment › Describe each
document** and rebuild to pick a kind of document too (policy, manual, contract…). This takes one model call per
document, again only when a document changes.

- Archie also writes a short summary with the document's headings. It is searched like a passage and cited as "Summary
  written by Archie", so "what is the staff handbook about?" has an answer. See or check it under Documents.
- A summary is never written from passages left out of search, and is set aside when a passage is changed afterwards.
- Naming a document works without any setting: "what does the travel policy say about trains?" or "…in rules.pdf?"
  looks there first, and everywhere else when that finds nothing good. The phrasing is English; file names with their
  ending work in any language.
- Through the API, send `"filters": {"folder": "hr"}` or `{"kind": "Policy"}` with a chat.
- Totals from spreadsheets are not calculated while a limit is on.

### Figures from spreadsheets

Every sheet of an .xlsx, .csv or .tsv file is also kept as a table (in `tables/` under the state folder, rebuilt with the
index), and so are the fields that connectors bring. What helps: one table per sheet, headings in one row, one unit per
column. Left out: hidden sheets, a sheet's own total rows, sheets over 200,000 rows, and sheets with corrected or
excluded passages. A column counts as numbers only if every filled cell is one. Questions with filters use search only.

### Source dates

A source's date is, in order: what its service says (Confluence, Jira, SharePoint, Drive), the date inside the file
(PDF, Office, OpenDocument), then the file's own date for folders. Uploads and web pages without one show no date.
**Old after (months)** in Settings › Context decides when a source is marked as old (24 by default).

### Optional readers
| Extra | Adds | Install locally |
|---|---|---|
| `ocr` | RapidOCR for scanned PDF pages and for images (PNG, JPEG, TIFF, WebP, BMP) | `pip install -e 'backend[ocr]'` |
| `layout` | Docling layout reader: text columns, borderless tables, scans, Word, PowerPoint, Excel | `pip install -e 'backend[layout]'` |
| `audio` | faster-whisper: MP3, WAV, M4A, OGG, FLAC and the sound of MP4, MOV, WebM, MKV, transcribed on this machine | `pip install -e 'backend[audio]'` |

CSV and TSV, JSON, email (`.eml`), EPUB and OpenDocument (`.odt`, `.ods`, `.odp`) need nothing extra. Docker
images include every reader by default (`RAG_INSTALL_OCR`, `RAG_INSTALL_LAYOUT`, `RAG_INSTALL_AUDIO`).
Transcripts get a timestamp heading every two minutes, so a cited passage says where to listen; the speech model
(Parsing → Speech model, default `small`) downloads on first use, and each recording may take up to
`RAG_TRANSCRIBE_TIMEOUT_S` (4 hours). Email attachments are listed, not read; `.msg` (Outlook) and RTF are not
supported yet.

Without `layout`, Office files are skipped (validation says so) and complex PDFs use the fast reader with a
warning. With it, `reader: auto` sends only the files that need it to Docling, so simple PDFs stay fast.

### Measuring ingestion
`bench/` holds a synthetic, license-clean corpus generator and a golden question set that stress parsing (two text
columns, a borderless table, a scan, numbered clauses, a paper with references, Word, PowerPoint, Excel, HTML).
`bench/run.py` builds it under several configs with local FastEmbed models and prints passage-level hit rates:

```bash
pip install -e 'backend[rerank,ocr,layout,bench]'
python bench/make_corpus.py
python bench/run.py
```

Results on the development laptop:

| Config | Passage found first | Passage in top 5 | File found first | Files failed | Passages | Build |
|---|---|---|---|---|---|---|
| Original pipeline (fast reader, structure chunking) | 63 % | 63 % | 70 % | 3 of 9 | 8 | 13 s |
| Layout reader for everything | 96 % | 100 % | 100 % | 0 | 15 | 63 s |
| `reader: auto` | 96 % | 100 % | 100 % | 0 | 15 | 56 s |
| `reader: auto` + `strategy: auto` (new defaults) | 96 % | 100 % | 100 % | 0 | 51 | 59 s |

27 answerable questions and 3 unanswerable ones (all correctly declined in every config); FastEmbed
`bge-small-en-v1.5` embeddings and the MiniLM reranker, CPU only, first build including model loading. A passage
counts as found when one retrieved chunk contains every expected phrase. The original pipeline misses the Office
files outright and misreads the two-column page. Templates do not change hit rates on documents this short, but cut
each document into passages of its own shape (median 56 tokens instead of whole documents), so the answering model
gets less unrelated text. Enrichment is not in this table: it needs a chat model at build time.

## 5. Configuration files

| File | Holds | Committed |
|---|---|---|
| `.env` | Infrastructure: URLs, ports, Qdrant mode, data roots, API key, logging | No (`.env.example` is) |
| Chatbot configs | Created in the UI or with `rag kb build`, versioned in SQLite, exported with `rag kb export` | Optional |
| `data/eval/*.jsonl` | Golden sets: `{"question": …, "expected_sources": ["file.md"]}` (empty list = should abstain) | Yes |

## 6. Security defaults

- Services bind to 127.0.0.1 and Docker publishes on 127.0.0.1. To expose them, set `RAG_PUBLISH_HOST`
  **and** `RAG_API_KEY`. A local non-loopback bind without a key is refused.
- Source folders must be inside `RAG_DATA_ROOTS`; the setup assistant's folder picker only lists those.
- Website sources can't reach this machine or private networks. To index an intranet site, set
  `RAG_WEB_ALLOW_PRIVATE=true` (only if everyone who can edit chatbots may also reach those addresses).
- `source.sync_hours` re-reads a source on a schedule (new chatbots from a website or service check daily); only
  new and changed documents are read again. The worker checks once a minute.
- Connected services (Confluence, Jira, SharePoint/OneDrive, Google Drive, Notion, S3, databases) need the
  `connectors` extra (`rag setup` and the images include it). Owners add accounts in Preferences › Sources: each is
  checked live, its secret encrypted with the same key as model keys, and never returned. Give each account read
  access only: an IAM key that can only read the bucket, a database user that can only `SELECT`, an app
  registration with `Sites.Read.All`/`Files.Read.All`, a Drive service account shared as Viewer. Account addresses
  are chosen by owners, so `RAG_WEB_ALLOW_PRIVATE` doesn't apply to them; it covers website sources only.
- Share links are random 24-character tokens that allow questions to one chatbot only, rate-limited per visitor.
  Behind the HTTPS profile, the visitor's address comes from the proxy chain (nginx believes `X-Forwarded-For` only
  from private networks). Deleting a chatbot deletes its uploads and cached answers.
- Model provider keys added in the app are encrypted at rest and only owners can add or remove them.
- Never commit `.env` or documents other than the sample corpus (`data/sources/*` is git-ignored).

## 7. Verification status

| Path | Status |
|---|---|
| Backend: lint, format, strict-ish mypy, tests incl. embedded Qdrant, agent scenarios, API, CLI | CI on Linux, Windows and macOS, Python 3.11 and 3.12 |
| Frontend: Biome, strict TypeScript, tests, production build | CI (Node 22) |
| Full UI flow in a browser (create → build → ask → trace → setup → activity → health → evaluate; desktop + phone, light + dark) | Verified against the real API with deterministic fake models |
| Connected services other than databases | Tested against stand-ins, not real accounts |
| Real FastEmbed rerankers (MiniLM, bge) | Verified, benchmarked |
| Real Ollama models end to end | Not run here (no Ollama on the build machine); covered by provider contract tests |
| Docker images and compose stack | Not run here (no Docker on the build machine); CI builds every target and smoke-tests the all-in-one image |
| `rag.sh` / `rag.ps1` | Syntax-checked; `help` and `doctor` run; `up`/`dev`/`run` not exercised here |

## 8. Troubleshooting

| Symptom | Fix |
|---|---|
| `doctor`: Ollama unreachable from containers | See "Host Ollama" above, or `rag up --with-ollama` |
| Validate: model not available | `rag models pull`, or choose an installed model (the field suggests them) |
| Slow answers on CPU | Preset *Low latency*, fewer candidates, or a GPU model server |
| Build warns "pages without a text layer were skipped" | Scanned PDF: rebuild the image with `RAG_INSTALL_OCR=true` or `pip install 'ragkit[ocr]'` |
| Validation says Word, PowerPoint or Excel files will be skipped | Install the layout reader: `RAG_INSTALL_LAYOUT=true` (Docker) or `pip install 'ragkit[layout]'`, and keep the reader on `auto` |
| A file failed with "parsing took longer than …" | Raise `RAG_PARSE_TIMEOUT_S`; very long scanned PDFs on CPU can take minutes with the layout reader |
| Port already in use | Change `RAG_UI_PORT` / `RAG_API_PORT` / `RAG_PORT` in `.env` |
| Validate warns "embedded Qdrant searches by brute force" | Expected in embedded mode; use `rag up` (server mode) for large corpora |
