"""Documents and questions in any language (E6): splitting, keyword search, model choice, follow-ups and advice."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit import claims
from ragkit.api import create_app
from ragkit.chunking import chunk_document
from ragkit.config import ChunkingConfig
from ragkit.parsing import Block, ParsedDocument
from ragkit.providers import ByScriptReranker, ProviderError
from ragkit.settings import Settings
from ragkit.textutil import (
    beyond_latin,
    bm25_document_vector,
    bm25_query_vector,
    estimate_tokens,
    looks_english,
    split_sentences,
    words,
)
from tests.conftest import FakeRegistry, FakeReranker, default_script
from tests.test_agent import ask
from tests.test_agent import world_factory as world_factory
from tests.test_api import build, chat, create_kb

CHINESE = "职工每年享有25天带薪年假，另加法定节假日。未休完的假期在三月失效。"


def test_sentences_end_where_each_language_ends_them() -> None:
    assert split_sentences("Der Zug hält. Ärzte warten. Es sind ca. zehn.") == [
        "Der Zug hält.",
        "Ärzte warten.",
        "Es sind ca. zehn.",
    ]
    assert split_sentences("¿Cuándo? «Él» llega.") == ["¿Cuándo?", "«Él» llega."]
    assert split_sentences(CHINESE) == ["职工每年享有25天带薪年假，另加法定节假日。", "未休完的假期在三月失效。"]
    assert split_sentences("ما هو الموعد؟ غدا صباحا.") == ["ما هو الموعد؟", "غدا صباحا."]
    assert split_sentences("छुट्टी मिलती है। बाकी समाप्त होती है।") == ["छुट्टी मिलती है।", "बाकी समाप्त होती है।"]


def test_words_keep_their_vowel_signs_and_unspaced_text_is_searchable() -> None:
    assert words("कर्मचारियों को छुट्टी") == ["कर्मचारियों", "को", "छुट्टी"]
    assert words("带薪年假 PDF文件2") == ["带薪", "薪年", "年假", "pdf", "文件", "2"]
    document = bm25_document_vector(CHINESE)
    assert set(bm25_query_vector("带薪假期")) & set(document)
    assert not set(bm25_query_vector("食堂")) & set(document)


def test_chinese_is_cut_to_the_size_a_model_reads() -> None:
    assert estimate_tokens(CHINESE) >= len(CHINESE) * 0.9 and estimate_tokens("x" * 400) == 100
    text = CHINESE.replace("。", "，") * 60  # one long line with no place to stop
    for strategy in ("structure", "fixed"):
        config = ChunkingConfig(strategy=strategy, chunk_size=128, overlap_pct=0)  # type: ignore[arg-type]
        chunks = chunk_document(ParsedDocument("t", [Block("text", text, 1, 1)]), config)
        assert len(chunks) > 10 and max(estimate_tokens(chunk.text) for chunk in chunks) <= 140
        assert len("".join(chunk.text for chunk in chunks).replace(" ", "")) == len(text)


def test_scripts_and_english_are_told_apart() -> None:
    assert [beyond_latin(t) for t in ("Ärger über naïve Größe", "Tiếng Việt", "Отпуск", CHINESE, "25 €", "CEO 说")] == [
        False,
        False,
        True,
        True,
        False,
        False,
    ]
    assert looks_english("Employees receive 25 days of paid leave per year.")
    assert not looks_english("Die Mitarbeiter bekommen 25 Tage bezahlten Urlaub pro Jahr.")


class Scores:
    def __init__(self, value: float) -> None:
        self.value = value

    def score(self, query: str, texts: list[str]) -> list[float]:
        return [self.value] * len(texts)

    def entailment(self, pairs: list[tuple[str, str]]) -> list[float]:
        return [self.value] * len(pairs)


def test_the_multilingual_models_load_only_when_a_text_needs_them() -> None:
    loaded: list[str] = []

    def other() -> Scores:
        loaded.append("yes")
        return Scores(0.2)

    ranker = ByScriptReranker(Scores(0.9), other)
    assert ranker.score("How many days?", ["25 days", "naïve Größe"]) == [0.9, 0.9] and not loaded
    # One foreign passage among English ones: a single model scores them all, so the numbers compare.
    assert ranker.score("How many days?", ["25 days", CHINESE]) == [0.2, 0.2]
    checker = claims.ByScript(Scores(0.9), other)
    pairs = [("25 days", "25 days"), (CHINESE, "25天"), ("a", "b")]
    assert checker.entailment(pairs) == [0.9, 0.2, 0.9]


async def test_a_ranking_model_that_cannot_load_does_not_stop_answers(world_factory: Any) -> None:
    class Broken(FakeReranker):
        def score(self, query: str, texts: list[str]) -> list[float]:
            raise ProviderError("no download")

    world, kb_id, agent = await world_factory()
    world.registry.reranker = lambda model: Broken()
    result = await ask(agent, kb_id, "What ratio of browns to greens should a compost pile have?")
    assert result["final"]["outcome"] == "answered"
    assert result["sources"][0]["file"] == "home-composting-guide.md"


class Recording(FakeReranker):
    def __init__(self, queries: list[str]) -> None:
        self.queries = queries

    def score(self, query: str, texts: list[str]) -> list[float]:
        self.queries.append(query)
        return super().score(query, texts)


def test_a_chinese_handbook_answers_follow_ups_and_gets_the_right_advice(
    settings: Settings, registry: FakeRegistry, corpus: Path
) -> None:
    for path in corpus.glob("*"):
        path.unlink()
    (corpus / "假期.md").write_text(f"# 假期规定\n\n{CHINESE * 4}\n", encoding="utf-8")
    (corpus / "食堂.md").write_text("# 食堂\n\n食堂在工作日开放，提供热餐和沙拉。\n" * 3, encoding="utf-8")
    registry.provider.script = lambda messages: (
        "未休完的假期什么时候失效" if "Follow-up question" in messages[-1]["content"] else default_script(messages)
    )
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        kb = create_kb(client, corpus, cache={"enabled": False})["id"]
        ranked: list[str] = []
        registry.reranker = lambda model: Recording(ranked)  # type: ignore[method-assign,assignment]
        assert build(client, kb)["status"] == "completed"
        assert ranked and beyond_latin(ranked[0])  # the model for this script was fetched during the build
        first = chat(client, kb, "职工每年带薪年假", session_id="s1")
        assert first[-1]["outcome"] == "answered"
        assert next(e for e in first if e["type"] == "sources")["sources"][0]["file"] == "假期.md"
        # "What about unused ones?" has no word an English rule would catch; it still gets the conversation.
        chat(client, kb, "那么没有用完的那些应该怎么办呢 什么 时候 失效", session_id="s1")
        asked = [call[-1]["content"] for call in registry.provider.chat_calls]
        assert any("Follow-up question" in prompt and "职工每年带薪年假" in prompt for prompt in asked)

        config = client.get(f"/api/kbs/{kb}").json()["config"]
        warnings = client.post(f"/api/kbs/{kb}/configs/validate", json={"config": config}).json()["warnings"]
        assert any("bge-m3" in warning["msg"] for warning in warnings if warning["stage"] == "embedding")
        config["embedding"]["model"] = "bge-m3"
        warnings = client.post(f"/api/kbs/{kb}/configs/validate", json={"config": config}).json()["warnings"]
        assert not any(warning["stage"] == "embedding" for warning in warnings)


@pytest.mark.skipif(not os.environ.get("RAG_TEST_MODELS"), reason="needs the real models (measured workflow)")
def test_the_real_models_rank_and_check_in_nine_languages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "bench"))
    from languages import TEXTS  # type: ignore[import-not-found]

    from ragkit.providers import ProviderRegistry

    cache = Path(os.environ["RAG_TEST_MODELS"])
    ranker = ProviderRegistry(Settings(model_cache_dir=cache)).reranker("Xenova/ms-marco-MiniLM-L-6-v2")
    checker = claims.load(cache)
    assert ranker is not None
    for language, (question, passages, right, wrong) in TEXTS.items():
        answer, *others = ranker.score(question, passages)
        assert answer > 0.8 and max(others) < 0.2, (language, answer, others)  # Archie declines below 0.35
        true, false = checker.entailment([(passages[0], right), (passages[0], wrong)])
        assert true > claims.SUPPORTED > false, (language, true, false)
