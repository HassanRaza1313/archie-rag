# Contributing

## Where to start

1. [README.md](README.md): what Archie does.
2. [setup.md](setup.md): run it. `rag setup`, then `rag dev` for hot reload.
3. [architecture.md](architecture.md): how the code is laid out and why.
4. [plan.md](plan.md): what is done and what comes next. §11 ends with the agreed order.
5. [docs/extending.md](docs/extending.md): add a source, file format, model provider or PII detector.

[PRODUCT.md](PRODUCT.md) and [DESIGN.md](DESIGN.md) hold the product and interface rules; [CLAUDE.md](CLAUDE.md) holds
the coding rules, for people and coding agents alike.

## Checks

CI runs these on every push, with the backend on Linux, Windows and macOS:

```bash
cd backend
uv sync --frozen --all-extras
uv run --frozen ruff check . && uv run --frozen ruff format --check .
uv run --frozen mypy src
uv run --frozen pytest
```

```bash
cd frontend
npm ci
npm run lint && npm run typecheck && npm test && npm run build
npx playwright install chromium   # once
npm run e2e                       # whole user journeys in a browser, against stand-in models
```

To try the app without a model server, run `python -m tests.demo_server` in `backend/` and open
http://127.0.0.1:8770.

CI also scans dependencies for known vulnerabilities. To clear one in Python, run
`uv lock --upgrade-package <name>` in `backend/`.

## Never commit

`.env`, `secret.key`, backups, or documents other than the sample corpus. Most are git-ignored; check `git status`
before you commit.

## Releasing

1. Set the version in `backend/pyproject.toml`, `backend/src/ragkit/__init__.py` and `frontend/package.json`, run
   `uv lock` in `backend/` and `npm install --package-lock-only` in `frontend/`, and add it to
   [CHANGELOG.md](CHANGELOG.md).
2. Push to `main` and wait for CI to pass.
3. Rehearse the image builds without publishing: `gh workflow run release.yml`.
4. Tag and push: `git tag -a v0.2.0 -m "Archie 0.2.0" && git push origin v0.2.0`. The release workflow publishes the
   `api`, `ui` and `aio` images to GitHub Container Registry.
5. Create the GitHub release from the tag, with the changelog entry as its notes.
