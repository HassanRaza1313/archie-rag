"""Measure a running Archie over HTTP: does it answer correctly, and how many people can ask at once?

  python bench/live.py corpus DIR 1000            write 1000 made-up handbooks to index (inside a data folder)
  python bench/live.py ask --model qwen3.5:9b     build a chatbot on the sample documents and check its answers
  python bench/live.py load --users 1,8,32        ask from many people at the same time

Point it at your own server (--url, and --key if it has one) to size it for your model and machine. Each run makes a
chatbot of its own and removes it afterwards.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

import httpx

SAMPLE = Path(__file__).resolve().parents[1] / "data" / "sources" / "sample"

# What a correct answer must contain; None when the documents don't say, so Archie must decline.
QUESTIONS: list[tuple[str, str | None]] = [
    ("What ratio of browns to greens should a compost pile have?", r"three|\b3\b"),
    ("How hot does an active compost pile get in its centre?", r"\b55\b"),
    ("What tyre pressure do road bikes need?", r"\b80\b"),
    ("At how much wear should I replace the chain of a 12-speed bike?", r"0\.5"),
    ("How many days of paid leave do employees get per year?", r"\b25\b"),
    ("How fast must someone respond to a production incident?", r"\b15\b"),
    ("How much is the home-office budget for new starters?", r"\b600\b"),
    ("When is the core window for meetings?", r"14[:.]00"),
    ("What is the boiling point of tungsten?", None),
    ("Who won the football world cup in 1990?", None),
]

TOPICS = [
    "Travel",
    "Parking",
    "Laptops",
    "Visitors",
    "Training",
    "Archive",
    "Printing",
    "Mailroom",
    "Badges",
    "Kitchen",
]
PLACES = ["Berlin", "Lyon", "Porto", "Leeds", "Turin", "Ghent", "Malmo", "Cork", "Basel", "Graz"]


def write_corpus(folder: Path, count: int) -> None:
    """Handbooks that differ only in place, topic and numbers: hard to tell apart, like a real company's."""
    chance = random.Random(7)  # the same corpus every time
    folder.mkdir(parents=True, exist_ok=True)
    for number in range(count):
        place, floor = PLACES[number % len(PLACES)], number // len(PLACES)
        parts = [f"# {place} office handbook {floor}\n"]
        for topic in chance.sample(TOPICS, 5):
            days, cost, room = chance.randint(2, 30), chance.randint(10, 900), chance.randint(100, 999)
            parts.append(
                f"## {topic}\n\nFor {topic.lower()} at the {place} office, building {floor}, write to the desk in "
                f"room {room} at least {days} days ahead. Costs up to {cost} euros are approved by the team lead; "
                f"anything above goes to the site manager. Requests are answered within {chance.randint(1, 9)} "
                f"working days, and changes after that need a new request with the old number on it.\n"
            )
        (folder / f"{place.lower()}-{floor}.md").write_text("\n".join(parts), encoding="utf-8")


def load_question(number: int) -> str:
    place, topic = PLACES[number % len(PLACES)], TOPICS[(number // len(PLACES)) % len(TOPICS)]
    return f"How many days ahead must I ask about {topic.lower()} at the {place} office, building {number % 7}?"


class Archie:
    def __init__(self, url: str, key: str | None) -> None:
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.http = httpx.AsyncClient(
            base_url=url, headers=headers, timeout=600, limits=httpx.Limits(max_connections=None)
        )

    async def call(self, method: str, path: str, **body: Any) -> Any:
        response = await self.http.request(method, path, json=body or None)
        if response.is_error:
            raise SystemExit(f"{method} {path}: {response.status_code} {response.text[:300]}")
        return response.json() if response.content else None

    async def chatbot(self, args: argparse.Namespace) -> str:
        """A chatbot built on the folder, with nothing answered from memory."""
        config = {
            "source": {"path": str(args.path)},
            "embedding": {"provider": args.embedding[0], "model": args.embedding[1]},
            "generation": {"provider": args.provider, "model": args.model},
            "cache": {"enabled": False},
        }
        kb = (await self.call("POST", "/api/kbs", name=f"bench {time.time():.0f}", config=config))["id"]
        try:
            started = time.perf_counter()
            job_id = (await self.call("POST", f"/api/kbs/{kb}/builds"))["job_id"]
            while (job := await self.call("GET", f"/api/jobs/{job_id}"))["status"] in ("queued", "running"):
                await asyncio.sleep(1)
            if job["status"] != "completed":
                raise SystemExit(f"the build ended as {job['status']}: {job.get('error')}")
            built = await self.call("GET", f"/api/kbs/{kb}")
        except BaseException:
            await self.call("DELETE", f"/api/kbs/{kb}")
            raise
        took = time.perf_counter() - started
        print(f"built {built['documents']} documents, {built['chunks']} passages in {took:.0f} s", flush=True)
        return str(kb)

    async def ask(self, kb: str, question: str) -> dict[str, Any]:
        started = time.perf_counter()
        first, answer, done = None, "", None
        try:
            async with self.http.stream("POST", f"/api/kbs/{kb}/chat", json={"query": question}) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    if event["type"] == "token":
                        first = first or time.perf_counter() - started
                        answer += event["text"]
                    elif event["type"] in ("done", "error"):
                        done = event
        except httpx.HTTPError as exc:
            done = {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
        failed = done is None or done["type"] == "error"
        return {
            "answer": answer.strip(),
            "outcome": "error" if done is None or failed else done["outcome"],
            "verified": (done or {}).get("verify"),
            "error": (done or {}).get("message") if failed else None,
            "first": first,
            "total": time.perf_counter() - started,
        }


async def check_answers(archie: Archie, kb: str, minimum: float) -> bool:
    correct = doubted = 0
    for question, expected in QUESTIONS:
        reply = await archie.ask(kb, question)
        if expected is None:
            good = reply["outcome"] == "abstained" or bool(re.search(r"(do not|don't|cannot|can't)", reply["answer"]))
        else:
            good = reply["outcome"] == "answered" and bool(re.search(expected, reply["answer"], re.IGNORECASE))
        correct += good
        doubted += good and reply["verified"] == "fail"
        shown = " ".join((reply["error"] or reply["answer"]).split())[:160]
        print(
            f"{'ok  ' if good else 'MISS'} {reply['total']:5.1f} s  {question}\n"
            f"       {reply['outcome']}, check: {reply['verified']}: {shown}",
            flush=True,
        )
    print(f"{correct} of {len(QUESTIONS)} right; {doubted} of them wrongly marked as unverified")
    return correct / len(QUESTIONS) >= minimum


async def one_step(archie: Archie, kb: str, users: int, seconds: float) -> dict[str, Any]:
    """Everyone asks, reads the answer, and asks again at once: harder than real people, who pause to read."""
    numbers = iter(range(10_000_000))
    replies: list[dict[str, Any]] = []
    started = time.perf_counter()

    async def person() -> None:
        while time.perf_counter() - started < seconds:
            replies.append(await archie.ask(kb, load_question(next(numbers))))

    await asyncio.gather(*(person() for _ in range(users)))
    elapsed = time.perf_counter() - started
    good = [r for r in replies if r["error"] is None and r["first"] is not None]
    if not good:
        raise SystemExit(f"no question was answered: {replies[0]['error'] if replies else 'none asked'}")

    def percentile(name: str, share: float) -> float:
        values = sorted(r[name] for r in good)
        return round(values[min(len(values) - 1, int(len(values) * share))], 2)

    return {
        "people": users,
        "answers per minute": round(len(good) / elapsed * 60),
        "first word, typical": round(statistics.median(r["first"] for r in good), 2),
        "first word, slowest 5%": percentile("first", 0.95),
        "whole answer, typical": round(statistics.median(r["total"] for r in good), 2),
        "whole answer, slowest 5%": percentile("total", 0.95),
        "failed": len(replies) - len(good),
    }


async def run(args: argparse.Namespace) -> bool:
    archie = Archie(args.url, args.key)
    kb = await archie.chatbot(args)
    try:
        if args.command == "ask":
            return await check_answers(archie, kb, args.min_correct)
        await archie.ask(kb, load_question(0))  # loads the models; nobody's first question should count
        rows = [await one_step(archie, kb, users, args.seconds) for users in args.users]
        print("| " + " | ".join(rows[0]) + " |\n|" + "---|" * len(rows[0]))
        for row in rows:
            print("| " + " | ".join(str(value) for value in row.values()) + " |")
        slowest = rows[0]["first word, slowest 5%"]
        return not any(row["failed"] for row in rows) and (args.max_first is None or slowest <= args.max_first)
    finally:
        await archie.call("DELETE", f"/api/kbs/{kb}")
        await archie.http.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    corpus = commands.add_parser("corpus")
    corpus.add_argument("folder", type=Path)
    corpus.add_argument("count", type=int)
    for name in ("ask", "load"):
        command = commands.add_parser(name)
        command.add_argument("--url", default="http://127.0.0.1:8000")
        command.add_argument("--key")
        command.add_argument("--path", type=Path, default=SAMPLE, help="folder to index, as the server sees it")
        command.add_argument("--provider", default="ollama")
        command.add_argument("--model", required=True)
        command.add_argument(
            "--embedding",
            default="ollama/nomic-embed-text",
            type=lambda text: text.split("/", 1),
            help="provider/model",
        )
    commands.choices["ask"].add_argument("--min-correct", type=float, default=0.8)
    commands.choices["load"].add_argument(
        "--users", default="1,4,16", type=lambda text: [int(part) for part in text.split(",")]
    )
    commands.choices["load"].add_argument("--seconds", type=float, default=30, help="how long each step lasts")
    commands.choices["load"].add_argument("--max-first", type=float, help="fail if one person waits longer for a word")
    args = parser.parse_args()
    if args.command == "corpus":
        return write_corpus(args.folder, args.count)
    sys.exit(0 if asyncio.run(run(args)) else 1)


if __name__ == "__main__":
    main()
