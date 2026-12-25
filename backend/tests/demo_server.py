"""Archie with deterministic stand-in models, for browser tests and demos: no model server or key needed.

    python -m tests.demo_server 8770        (from backend/, after `npm run build` in frontend/)

Everything but the models is real: the API, the worker, the index, storage and the built interface. State lives in
a temporary folder, so every start is a first run.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import uvicorn

from ragkit.api import create_app
from ragkit.settings import Settings
from tests.conftest import SAMPLE_DIR, FakeRegistry

DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def main(port: int) -> None:
    if not (DIST / "index.html").is_file():
        raise SystemExit("build the interface first: npm run build (in frontend/)")
    with tempfile.TemporaryDirectory(prefix="archie-demo-", ignore_cleanup_errors=True) as folder:
        root = Path(folder)
        shutil.copytree(SAMPLE_DIR, root / "data" / "sample")
        settings = Settings(
            state_dir=root / "state",
            data_roots=[root / "data"],
            qdrant_mode="embedded",
            rerank_provider="fastembed",
            ui_dist_dir=DIST,
        )
        app = create_app(settings, providers=FakeRegistry(), in_process_worker=True)  # type: ignore[arg-type]
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8770)
