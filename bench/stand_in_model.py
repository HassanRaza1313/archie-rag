"""A pretend Ollama that writes at a fixed speed, so a load test measures Archie and not a model.

  python bench/stand_in_model.py PORT [seconds before the first word] [words per second]

It serves any number of people at the same speed, which no real model does: use bench/live.py against your own model
server for numbers that include it.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

MODEL = "stand-in"


def main(port: int, wait: float = 0.3, speed: float = 50) -> None:
    async def tags(_: Request) -> Response:
        return JSONResponse({"models": [{"name": MODEL, "model": MODEL}]})

    async def chat(request: Request) -> Response:
        prompt = (await request.json())["messages"][-1]["content"]
        # Quote the first source, so the answer passes the same checks a real one does.
        first = re.search(r"write to the desk[^.]*\.", prompt)
        answer = f"You should {first[0][:-1]} [S1]." if first else "The documents do not say."

        async def lines() -> AsyncIterator[str]:
            await asyncio.sleep(wait)
            for word in re.findall(r"\S+\s*", answer):
                yield (
                    json.dumps({"model": MODEL, "message": {"role": "assistant", "content": word}, "done": False})
                    + "\n"
                )
                await asyncio.sleep(1 / speed)
            usage = {"prompt_eval_count": len(prompt) // 4, "eval_count": len(answer) // 4}
            yield json.dumps({"model": MODEL, "message": {"content": ""}, "done": True, **usage}) + "\n"

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    routes = [Route("/api/tags", tags), Route("/api/chat", chat, methods=["POST"])]
    uvicorn.run(Starlette(routes=routes), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main(int(sys.argv[1]), *(float(value) for value in sys.argv[2:4]))
