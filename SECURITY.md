# Security

## Reporting a vulnerability

Please don't open a public issue. Use **Report a vulnerability** on this repository's
[Security tab](https://github.com/HassanRaza1313/archie-rag/security), and include how to reproduce it, the version, and
what an attacker gains. You will get an answer within 7 days, and a fix or a plan within 30. You are credited in the
release notes unless you'd rather not be.

## Supported versions

Fixes go into the latest release. Until 1.0, older minor versions are not patched.

## What to expect of Archie

- **Untrusted files** (uploads, web pages, connector content) are parsed in child processes with a time limit and an
  optional memory cap. A file that crashes or hangs its reader fails on its own.
- **Untrusted text:** passages that try to instruct the model are screened, and the model only ever reads. It has no
  tools that change anything. The SQL it may write runs read-only in a sandbox.
- **Access:** folders can be limited to chosen people, three roles, passwords or single sign-on (OpenID Connect), scoped API keys, share links with a rate limit and daily cap. A new install without accounts
  is open to its own machine and private network only: add a person or set `RAG_API_KEY` before exposing it.
- **Secrets** (provider keys, connector accounts, sign-in services) are encrypted at rest and never returned by the API.
- **Images** carry a list of their contents (SBOM) and build provenance:
  `docker buildx imagetools inspect ghcr.io/hassanraza1313/ragkit-api:latest --format '{{ json .SBOM }}'`. CI checks
  Python and JavaScript dependencies and the API image on every change.

[architecture.md §7](architecture.md) has the details, including the known limits.
