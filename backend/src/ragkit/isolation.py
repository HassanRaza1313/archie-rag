"""Child processes that read untrusted files: capped memory, and a way to stop one that hangs."""

from __future__ import annotations

import contextlib
import sys
from typing import Any


def limit_memory(megabytes: int) -> None:
    """Process-pool initializer: cap the parser's address space so a runaway file cannot exhaust the host."""
    if megabytes and sys.platform != "win32":
        import resource

        limit = megabytes * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def terminate(pool: Any) -> None:
    # shortcut: ProcessPoolExecutor has no public way to stop a running task; kill its workers directly.
    for process in list(getattr(pool, "_processes", {}).values()):
        process.terminate()
    with contextlib.suppress(Exception):
        pool.shutdown(wait=False, cancel_futures=True)
