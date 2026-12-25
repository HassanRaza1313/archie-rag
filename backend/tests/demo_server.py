"""Archie with deterministic stand-in models, for browser tests and demos: no model server or key needed.

    python -m tests.demo_server 8770        (from backend/, after `npm run build` in frontend/)

Everything but the models is real: the API, the worker, the index, storage and the built interface. State lives in
a temporary folder, so every start is a first run.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import uvicorn

from ragkit.api import create_app
from ragkit.settings import Settings
from tests.conftest import SAMPLE_DIR, FakeRegistry, default_script
from tests.fake_idp import FakeIdp
from tests.pdf_factory import PdfPage, write_pdf

DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def _policy(path: Path) -> None:
    """A PDF last changed long ago: its page can be shown, and its date marks it as old."""
    page = PdfPage().text(72, 720, 18, "Store policy", bold=True)
    page.text(72, 640, 11, "Standard shipping takes three working days and costs four euros per parcel.")
    page.text(72, 560, 11, "Refunds are paid within fourteen days of the return arriving at our warehouse.")
    write_pdf(path, [page], title="Store policy")
    path.write_bytes(path.read_bytes().replace(b"/Title (Store policy)", b"/ModDate (D:20190304050607Z)"))


def _reply(messages: list[dict[str, str]]) -> str:
    """The stand-in model, taught one sum: it writes the query, and the figure comes from running it."""
    prompt = messages[-1]["content"]
    if "Describe this document" in prompt:
        kind = "Policy" if "policy" in prompt.split(">", 1)[0].lower() else "Manual"
        return json.dumps({"kind": kind, "summary": f"A {kind.lower()} for the demo, described in one sentence."})
    if "You turn questions" in prompt:
        wanted = "total revenue in Berlin" in prompt
        return "SELECT city, SUM(revenue) AS revenue FROM sales WHERE city = 'berlin'" if wanted else "NONE"
    if figure := re.search(r"\| Berlin \| ([\d.]+) \|", prompt):
        return f"Berlin made ${float(figure[1]):,.2f} in revenue [S1]."
    return default_script(messages)


def main(port: int) -> None:
    if not (DIST / "index.html").is_file():
        raise SystemExit("build the interface first: npm run build (in frontend/)")
    with tempfile.TemporaryDirectory(prefix="archie-demo-", ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        shutil.copytree(SAMPLE_DIR, root / "data" / "sample")
        _policy(root / "data" / "sample" / "store-policy.pdf")
        sales = (
            "City,Month,Revenue\nBerlin,2025-01,$1200.50\nParis,2025-01,$2500\nBerlin,2025-02,$800\nTotal,,$4500.50\n"
        )
        (root / "data" / "sample" / "sales.csv").write_text(sales, encoding="utf-8")
        (root / "data" / "sample" / "hr").mkdir()
        (root / "data" / "sample" / "hr" / "night-shifts.md").write_text(
            "# Night shifts\n\n## Allowance\n\nThe night shift allowance is 18 percent of the hourly wage.\n"
        )
        settings = Settings(
            state_dir=root / "state",
            data_roots=[root / "data"],
            qdrant_mode="embedded",
            rerank_provider="fastembed",
            ui_dist_dir=DIST,
            openai_api_key="demo",  # a second provider that charges per token; the stand-in answers for it
        )
        providers = FakeRegistry()
        providers.provider.script = _reply
        app = create_app(settings, providers=providers, in_process_worker=True)  # type: ignore[arg-type]
        people = {
            "ada": {"name": "Ada Colleague", "email": "ada@example.com", "email_verified": True},
            "sam": {"name": "Sam Stranger", "email": "sam@elsewhere.example", "email_verified": True},
        }
        with FakeIdp(port + 1, people):  # a sign-in service to connect, one port up
            uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8770)
