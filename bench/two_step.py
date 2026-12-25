"""Hard questions for the search: answers in a second document, look-alike documents, and nothing to find.

  python bench/two_step.py MODEL_CACHE_DIR

Ten pairs of documents, where the first refers to the second, among 150 office handbooks that differ in place, building
and numbers. Standard settings, FastEmbed search and ranking models, no chat model.
"""

# ruff: noqa: E501
from __future__ import annotations

import asyncio
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from live import load_question, write_corpus

# question, (title, first document), (title, document it refers to), words only the answer has
PAIRS = [
    (
        "Who signs off my hotel in Porto if it costs 240 euros a night?",
        (
            "Trip booking guide",
            "Book hotels through the travel desk. Hotels above 180 euros a night need a signature under the expense approval rules.",
        ),
        (
            "Expense approval rules",
            "Amounts over a set limit are signed by the regional finance lead, never by the line manager.",
        ),
        "regional finance lead",
    ),
    (
        "What happens if I lose my office badge?",
        ("Badge handbook", "A lost badge counts as a security event. Follow the incident procedure the same day."),
        (
            "Incident procedure",
            "Call extension 4410 at once. The duty officer writes a report and blocks all accesses.",
        ),
        "4410",
    ),
    (
        "How long do we keep the contracts of customers who left?",
        (
            "Customer offboarding",
            "When a customer leaves, their contracts are archived. How long they are kept is set out in the retention schedule.",
        ),
        ("Retention schedule", "Signed agreements: eleven years. Mail: three years. Job applications: six months."),
        "eleven years",
    ),
    (
        "Can I bring my dog to the Lyon office?",
        ("Lyon office welcome", "Pets are treated as visitors in Lyon; see the visitor rules."),
        (
            "Visitor rules",
            "Every guest is announced a day before, wears a sticker and stays with their host. No more than two per host.",
        ),
        "sticker",
    ),
    (
        "Which laptop does a new data analyst get?",
        (
            "Starting as a data analyst",
            "In your first week you get a laptop of class C, as listed in the hardware catalogue.",
        ),
        (
            "Hardware catalogue",
            "Class A: 13 inch, 16 GB. Class B: 14 inch, 32 GB. Class C: 16 inch, 64 GB and a graphics card.",
        ),
        "64 GB",
    ),
    (
        "How do I get paid for working on a public holiday?",
        (
            "Working on holidays",
            "Work on a public holiday must be agreed beforehand and is paid with supplement H from the pay supplements table.",
        ),
        (
            "Pay supplements table",
            "Supplement N adds 25 percent. Supplement S adds 50 percent. Supplement H adds 125 percent.",
        ),
        "125 percent",
    ),
    (
        "What do I do with a supplier who wants to be paid in advance?",
        (
            "Paying suppliers",
            "Advance payments are the exception. They are handled like a loan and follow the credit guideline.",
        ),
        ("Credit guideline", "A bank guarantee is required for the full sum, and the treasurer decides within a week."),
        "bank guarantee",
    ),
    (
        "Is the server room cooled at the weekend?",
        ("Server room", "Cooling of the server room follows schedule 3 of the building operations plan."),
        (
            "Building operations plan",
            "Schedule 1 runs on working days. Schedule 2 runs from May to September. Schedule 3 runs around the clock all year.",
        ),
        "around the clock",
    ),
    (
        "How do I report that a colleague was treated unfairly?",
        (
            "Working together",
            "Unfair treatment is never accepted here. Raise it through the channel described in the speak-up policy.",
        ),
        (
            "Speak-up policy",
            "Write to the ombudsperson, Ms Okafor, or use the letterbox on floor two. Names are kept secret.",
        ),
        "Okafor",
    ),
    (
        "Can I take my parental leave in two parts?",
        ("Family time", "Parental leave can be planned freely within the limits of works agreement 17."),
        (
            "Works agreement 17",
            "Blocks must last at least eight weeks each, and there may be no more than three of them.",
        ),
        "eight weeks",
    ),
]

# About things these documents mention, but don't say: Archie should decline.
NOTHING = [
    "How much does parking cost at the Madrid office?",
    "Who is the site manager of the Berlin office?",
    "What is the wifi password for visitors?",
    "How many employees work in the Lyon office?",
    "When was the retention schedule last approved?",
    "What does the hardware catalogue say about phones?",
    "How much is the canteen lunch in Porto?",
    "Which hotel in Leeds does the travel desk recommend?",
    "Who is the ombudsperson's deputy?",
    "Can I expense a taxi to the airport?",
]


def write_pairs(folder: Path) -> None:
    for _, *documents, _ in PAIRS:
        for title, text in documents:
            (folder / f"{title.lower().replace(' ', '-')}.md").write_text(f"# {title}\n\n{text}\n", encoding="utf-8")


async def best(agent: Any, kb: str, question: str) -> float:
    from ragkit.access import MANAGER

    return max((s["relevance"] for s in await agent.search(kb, question, MANAGER)), default=0.0)


async def main(cache: Path) -> None:
    from ragkit.access import MANAGER
    from ragkit.agent import Agent
    from ragkit.cache import AnswerCache
    from ragkit.config import KnowledgeBaseConfig
    from ragkit.index import VectorIndex
    from ragkit.jobs import BUILD_STAGES, Builder
    from ragkit.providers import ProviderRegistry
    from ragkit.settings import Settings
    from ragkit.storage import Database

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name:
        root = Path(name)
        write_corpus(root / "data", 150)
        write_pairs(root / "data")
        settings = Settings(state_dir=root / "state", data_roots=[root], model_cache_dir=cache, log_level="WARNING")
        config = KnowledgeBaseConfig.model_validate(
            {
                "source": {"path": str(root / "data")},
                "embedding": {"provider": "fastembed", "model": "BAAI/bge-small-en-v1.5"},
                "agent": {"verification": "off"},
            }
        )
        db, index, providers = Database(settings.db_path), VectorIndex(settings), ProviderRegistry(settings)
        kb = db.create_kb("two steps", config)
        db.create_job(kb, db.get_config(kb)[0], BUILD_STAGES)
        job = db.claim_job()
        assert job is not None
        print(await Builder(db, index, providers, settings).run(job))
        agent = Agent(db, index, providers, AnswerCache(db))
        first = both = 0
        for question, (_, text), (_, _), words in PAIRS:
            found = await agent.search(kb, question, MANAGER)
            context = "\n".join(str(source.get("text") or source["preview"]) for source in found)
            has_first, has_second = text[:40] in context, words in context
            first, both = first + has_first, both + has_second
            print(f"{'both ' if has_second else 'first' if has_first else 'none '} {len(found)} passages  {question}")
        print(f"first document {first} of {len(PAIRS)}, the one with the answer {both} of {len(PAIRS)}")

        right = 0
        for number in range(30):
            question = load_question(number * 7)
            place, building = re.search(r"at the (\w+) office, building (\d+)", question).groups()  # type: ignore[union-attr]
            found = await agent.search(kb, question, MANAGER)
            topic = question.split("about ")[1].split(" at ")[0]
            wanted = f"For {topic} at the {place} office, building {building},"
            exists = any(wanted in p.read_text(encoding="utf-8") for p in (root / "data").glob("*.md"))
            right += (wanted in found[0]["text"]) if exists and found else not exists
        print(f"look-alike documents: {right} of 30 right")
        weak = [q for q in NOTHING if not (await best(agent, kb, q)) >= config.agent.confidence_threshold]
        print(f"nothing to find: {len(weak)} of {len(NOTHING)} declined; answered: {sorted(set(NOTHING) - set(weak))}")
        await providers.close()
        index.close()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
