# Changelog

Versions follow [Semantic Versioning](https://semver.org). Before 1.0, a minor version may change settings or the API.

## 0.2.0 (2026-12-25)

- Fixed: correct answers that began "According to the …" could be marked as unverified.
- Published load figures and a script to measure your own server (`bench/live.py`).
- An OpenAI-compatible endpoint (`/v1`): every chatbot is a model that chat apps and OpenAI clients can use.
- Counts, totals and rankings are calculated from spreadsheets (.xlsx, .csv, .tsv) and record fields (Jira, Notion,
  databases and other connectors) by a read-only query, cited and shown with the answer. Turn it off under Settings ›
  Agent. Documents indexed before this version need to be read again first.
- Sources open on their original page with the passage highlighted (PDFs and images).
- Sources show when they were last changed; old ones are marked, and the newer of two that disagree is preferred.
  Documents indexed before this version get dates once they are read again.
- What answers cost: set a paid model's price under Preferences › Prices; each answer shows its cost in Activity and
  Status adds them up per chatbot.
- Request traces can go to Langfuse, Phoenix, Grafana, Datadog and other OpenTelemetry tools.
- A new version copies the database aside before changing it (`before-upgrade/` in the state folder).
- Compare Answers: from Activity, ask a past question again on two settings versions or models and read the answers side
  by side, with their time and cost.
- Single sign-on with Google, Microsoft, Okta or any OpenID Connect service, set up by an owner under People. People
  you added get in with their work account; you can also let a whole email domain join.
- **Follow references** (Settings › Context, on by default): when a found passage names another document ("follow the
  incident procedure"), the best passage of that document is read too. In our test of ten questions that need two
  documents, six now get both instead of one.
- **Other languages.** In Arabic, Chinese, Hindi, Japanese, Russian and other non-Latin scripts the ranking model called
  every passage a match, so Archie never declined, and true Arabic and Hindi answers were marked unverified. Such texts
  now get multilingual models by themselves. Chinese, Japanese and Thai are searchable by keyword and cut to the right
  size, sentences end where each language ends them, and follow-up questions work in every language. Read documents in
  these languages again to benefit.
- If the ranking model can't be downloaded, answers use the search scores instead of failing.
- **Look in** (Ask): limit a question to one folder or one kind of document. A retry no longer drops a limit someone
  chose, in the API's `filters` too: Archie says it found nothing instead of answering from elsewhere.
- **Describe each document** (Settings › Enrichment, off by default): a summary and a kind (policy, contract, report…)
  for every document, one model call each. The summary answers "what is this about?" and is marked as Archie's words.
- A question that names a document ("what does the travel policy say about…") is answered from that document first.
- **Limited folders** (Documents): an owner chooses which people get answers from a folder. For everyone else, shared
  links and "ask" keys, it is never searched, calculated from, cited or suggested.
- **Keep questions** (Settings › Telemetry): never, without personal data (the default) or word for word. Activity can
  export the kept questions as a spreadsheet, and an owner can delete everything asked.
- Fixed: the answer cache kept questions word for word, for ever, and even with the minimal record level. It now follows
  the same choice and retention, and a question holding personal data is not cached.
- Fixed: a query written for a total could carry personal data from the question into Activity and tracing tools.
- Fixed: chatbot names can use letters of any language.
- PostgreSQL for the app's state (`RAG_DATABASE_URL`), so Archie can run on several machines. A backup restores onto
  either database, which is also how to move between them.
- A Helm chart for Kubernetes, tested on a real cluster on every change (setup.md §4).
- Builds: **Try Again** next to the documents that couldn't be read. It reads only those again.
- Uploaded files can be removed, and a file with the same name can replace the old one instead of being kept beside it.
  Settings now accepts every file type the chatbot reads, not only PDF, Markdown and text.
- `/api/system/ready` answers 503 while search is unavailable and needs no sign-in, for load balancers.
- [SECURITY.md](SECURITY.md); images carry an SBOM and build provenance; CI scans the API image and feeds damaged files
  to every built-in reader.
- An MCP server (`/mcp`): AI agents can list chatbots, ask them and search their documents.
- Fixed: after saving a different search model, questions failed until the rebuild finished. The chatbot now keeps
  answering from the index it has.

Known limits:

- Sign-in with Google, Microsoft and Okta, and the connectors other than databases, are tested against stand-ins, not
  the real services.
- Several machines (PostgreSQL) still share one documents folder, and one of them writes at a time.
- Totals from spreadsheets aren't calculated while a question is limited with **Look in**.
- Limited folders are Archie's own rules; they don't copy permissions from SharePoint, Google Drive or Confluence.
- The personal data filter doesn't recognise people's names.
- Costs leave out some build and helper calls, and Compare Answers isn't in Status totals.
- API keys have no expiry date or rate limit of their own; revoke one to stop it.
- Website sources don't defend against DNS rebinding: a hostile site could point Archie at an internal address.
- Prompt-injection screening matches known English wording only.
- Two dependency advisories are open: Pillow (GHSA-rr9w-vmjp-9cg9, no fix yet) and transformers
  (GHSA-p9cj-vqc4-6qf6, fixed in a newer version). Both are in features Archie doesn't use.

## 0.1.0 (2026-12-25)

First release: a chatbot over your own documents that shows its sources.

**Answers you can check**
- A bounded agent: hybrid search, reranking, retries for weak results, and declining to answer instead of guessing.
- Every answer sentence checked against the passage it cites by a small local model; unsupported ones are marked.
- A trace for every request: what was searched, kept and decided, and where the time went.

**Documents**
- PDF, Office, OpenDocument, HTML, Markdown, CSV, JSON, email, EPUB, images (OCR), audio and video.
- Sources: folders, uploads, websites, Confluence, Jira, SharePoint and OneDrive, Google Drive, Notion, S3 and
  databases, with scheduled sync and prompt-injection screening.
- A Documents page to inspect, edit or exclude passages.

**Improving a chatbot**
- Thumbs up or down on answers, and a list of questions the documents couldn't answer.
- Test questions drafted from the documents and re-run after rebuilds and settings changes.
- A note on each setting change: what it gains, what it costs and when it applies.

**Running and sharing**
- Claude, OpenAI, Gemini, Ollama or any OpenAI-compatible server, chosen per chatbot.
- Chatbots that search other chatbots, with a local router.
- Share links, a website widget, accounts with roles, an audit log and scoped API keys.
- Local, split Docker services or one all-in-one container; HTTPS profile, backups, metrics and alerts.

**Known limits**
- Connected services other than databases are tested against stand-ins, not real accounts.
- No published load test, and no full run against real Ollama models yet.
- State is stored in SQLite, so Archie runs on one machine. Single sign-on is not available.
- API keys have no expiry date or rate limit of their own. A key limited to one chatbot can't follow build progress.
- Website sources don't defend against DNS rebinding. Prompt-injection screening matches known patterns only.
- Two dependency advisories are open: Pillow (GHSA-rr9w-vmjp-9cg9, no fix yet) and transformers
  (GHSA-p9cj-vqc4-6qf6). Both are in features Archie doesn't use.
