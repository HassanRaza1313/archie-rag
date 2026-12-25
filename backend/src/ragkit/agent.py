"""The bounded agent: a fixed state machine that answers one chat request.

    prepare (condense follow-up) -> route -> embed -> cache -> [decompose] -> retrieve <-> reformulate
        -> abstain | generate -> verify -> respond

Every transition is recorded on the request ``Trace``. LLM calls are capped: condense 1, decompose 1,
rewrite <= max_reformulations, generate 1, judge 1 (only with ``verification=llm``).

``Agent.run`` yields events for the UI stream:
``status`` (stage), ``sources`` (labelled context), ``token`` (answer text), ``verdict``, ``done``, ``error``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ragkit import claims, tables
from ragkit import scope as scope_of
from ragkit.access import MANAGER, STRANGER, Hidden, Reader, hidden_from, view_key
from ragkit.cache import AnswerCache, scope_key
from ragkit.config import KnowledgeBaseConfig
from ragkit.enrichment import SUMMARY
from ragkit.index import VectorIndex
from ragkit.privacy import Redactor, redact
from ragkit.providers import ChatOptions, ModelProvider, ProviderError, ProviderRegistry, Reranker
from ragkit.retrieval import Candidate, RetrievalResult, deduplicate, fit_budget, retrieve
from ragkit.router import Profile, profile_of, route
from ragkit.storage import MEMORY_TTL_S, MEMORY_TURNS_KEPT, Database
from ragkit.telemetry import REQUEST_LOGGER, Trace
from ragkit.textutil import estimate_tokens, looks_english, split_sentences

logger = logging.getLogger(__name__)

Event = dict[str, Any]
MAX_REFERENCES = 3  # other documents read because a found passage refers to them
PROFILE_SAMPLE = 2000  # passages per group the router learns its vocabulary from

CONDENSE_PROMPT = """Rewrite the follow-up question as a standalone question in its own language, using the conversation
for context. Reply with the question only. If it already stands alone, repeat it unchanged.

Conversation:
{history}

Follow-up question: {question}"""

REWRITE_PROMPT = """A search for the question below found nothing relevant. Rewrite it for a document search: use
different wording, spell out abbreviations, add likely synonyms. Reply with the rewritten query only.

Question: {question}"""

DECOMPOSE_PROMPT = """Split the question into at most 3 self-contained sub-questions, one per line, no numbering.
If it is a single question, repeat it unchanged.

Question: {question}"""

NEWER_WINS = """(End of sources. Where they contradict each other, answer from the most recently changed one, and \
mention that an older source says otherwise.)"""

JUDGE_PROMPT = """Do the sources support the answer? Reply with JSON only:
{{"verdict": "supported" | "partially_supported" | "unsupported"}}

Sources:
{sources}

Answer:
{answer}"""

_REFERENTIAL = re.compile(
    r"\b(it|its|they|them|their|this|that|these|those|he|she|him|her|the (first|second|third|last|former|latter)"
    r"|what about|how about|and the|more about|tell me more|why)\b",
    re.IGNORECASE,
)
_SMALLTALK = re.compile(
    r"^\s*(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening)|who are you|what can you do)\b[\s!.?]*$",
    re.IGNORECASE,
)
_MULTI_PART = re.compile(r";|\b(compare|versus|vs\.?|as well as|and also)\b", re.IGNORECASE)
_CITATION = re.compile(r"\[\s*(S\d+(?:\s*[,;]\s*S\d+)*)\s*\]")
_DONT_KNOW = re.compile(r"\b(do not|don't|cannot|can't) (know|find|answer)\b", re.IGNORECASE)


@dataclass
class Target:
    """One index a question can search: the chatbot's own, or a group it also searches."""

    kb_id: str
    name: str
    collection: str
    config: KnowledgeBaseConfig  # the group's built settings, with the asking chatbot's ranking and context
    index_hash: str
    hidden: Hidden  # what this reader may not see of it
    only: list[str] | None = None  # the documents this question is limited to; None for all of them


@dataclass
class ChatRequest:
    query: str
    session_id: str | None = None
    filters: dict[str, Any] = field(default_factory=dict)
    profile: dict[str, str] = field(default_factory=dict)
    history: list[tuple[str, str]] | None = None  # (question, answer) pairs from a client that keeps its own
    reader: Reader = STRANGER


def is_referential(question: str) -> bool:
    return bool(_REFERENTIAL.search(question)) or len(question.split()) <= 3


def is_smalltalk(question: str) -> bool:
    return bool(_SMALLTALK.match(question))


def looks_multi_part(question: str) -> bool:
    return question.count("?") >= 2 or bool(_MULTI_PART.search(question))


def cited_labels(answer: str) -> list[int]:
    labels: list[int] = []
    for group in _CITATION.findall(answer):
        labels.extend(int(item.strip()[1:]) for item in re.split(r"[,;]", group))
    return labels


def verify_citations(answer: str, source_count: int) -> tuple[str, str]:
    """Deterministic grounding check: cited labels must exist and most claim sentences must cite one."""
    labels = cited_labels(answer)
    if any(not 1 <= label <= source_count for label in labels):
        return "fail", "cites a source that was not provided"
    if not labels:
        return ("pass", "states the answer is unknown") if _DONT_KNOW.search(answer) else ("fail", "no citations")
    claims = [s for s in split_sentences(answer) if len(s) >= 40 and not s.endswith("?")]
    cited = [s for s in claims if _CITATION.search(s)]
    if claims and len(cited) / len(claims) < 0.5:
        return "fail", f"only {len(cited)} of {len(claims)} claims cite a source"
    return "pass", f"{len(set(labels))} source(s) cited"


def support_of(checked: list[claims.Claim]) -> float | None:
    """Share of checked sentences their sources back; None when nothing was checked."""
    return round(sum(c.support >= claims.SUPPORTED for c in checked) / len(checked), 3) if checked else None


def redacts_prompt(config: KnowledgeBaseConfig, llm: ModelProvider) -> bool:
    mode = config.privacy.redact_prompt
    return mode == "always" or (mode == "auto" and llm.is_remote)


def old_before(config: KnowledgeBaseConfig) -> str:
    """The date before which a source counts as old; empty when the chatbot marks none."""
    months = config.context.old_after_months
    return (datetime.now(UTC) - timedelta(days=30.44 * months)).date().isoformat() if months else ""


def source_label(index: int, candidate: Candidate, old: str = "") -> dict[str, Any]:
    payload = candidate.payload
    date = payload.get("document_date")
    return {
        "label": f"S{index}",
        "chunk_id": candidate.id,
        "group": payload.get("group"),
        "file": payload.get("file_name"),
        "file_type": payload.get("file_type"),
        "date": date,
        "old": bool(date and date < old),
        "calculated": bool(payload.get("calculated")),
        "document_uri": payload.get("document_uri"),
        "section": payload.get("section") or None,
        "page_start": payload.get("page_start"),
        "page_end": payload.get("page_end"),
        "relevance": round(candidate.relevance, 3),
        "preview": candidate.text[:400],
        "text": candidate.text,
    }


def format_sources(sources: list[Candidate], redactor: Redactor | None) -> str:
    blocks = []
    dates = set()
    for index, candidate in enumerate(sources, start=1):
        payload = candidate.payload
        parts = (payload.get("group"), payload.get("file_name"), payload.get("section"))
        where = " › ".join(part for part in parts if part)
        pages = payload.get("page_start")
        if pages and payload.get("page_end") and payload["page_end"] != pages:
            where += f" (pp. {pages}-{payload['page_end']})"
        elif pages:
            where += f" (p. {pages})"
        if date := payload.get("document_date"):
            where += f", last changed {date}"
            dates.add(date)
        text = redactor.redact(candidate.text) if redactor else candidate.text
        blocks.append(f"[S{index}] {where}\n{text}")
    if len(dates) > 1:
        blocks.append(NEWER_WINS)
    return "\n\n".join(blocks)


def source_names(payload: dict[str, Any]) -> list[str]:
    """What an answer may call this source: its title, and its file name with or without the ending."""
    file = str(payload.get("file_name") or "")
    return [str(payload.get("title") or ""), file, file.rpartition(".")[0]]


def format_profile(profile: dict[str, str]) -> str:
    items = [f"{key}: {value}" for key, value in profile.items() if value]
    return f"\nAbout the user (personalise tone, not facts): {'; '.join(items)}\n" if items else ""


def answer_summary(trace: Trace) -> dict[str, Any]:
    """The one-line account shown under an answer: how much was searched, kept and how sure Archie was."""
    return {
        "searched": trace.funnel.get("fused", 0),
        "used": trace.funnel.get("context", 0),
        "confidence": trace.confidence,
        "retries": trace.retries,
        "seconds": round(trace.elapsed_ms() / 1000, 2),
    }


def _within(filters: dict[str, Any] | None, only: list[str] | None) -> dict[str, Any] | None:
    """The caller's filters, and the documents a question is limited to."""
    if only is None:
        return filters
    asked = (filters or {}).get("document_uri")
    if asked is not None:
        wanted = asked if isinstance(asked, list) else [asked]
        only = [uri for uri in only if uri in wanted]
    return {**(filters or {}), "document_uri": only}


def suggest_questions(payloads: list[dict[str, Any]], limit: int = 3) -> list[str]:
    """Starter questions from section headings, one document at a time, for the empty chat."""
    by_document: dict[str, list[str]] = {}
    for payload in payloads:
        title = str(payload.get("title") or payload.get("file_name") or "").strip()
        if payload.get("content_type") == SUMMARY:
            continue
        section = str(payload.get("section") or "").split(" › ")[-1].strip()
        if not title or not section or section == title or len(section) > 60:
            continue
        sections = by_document.setdefault(title, [])
        if section not in sections:
            sections.append(section)
    questions: list[str] = []
    for depth in range(max((len(s) for s in by_document.values()), default=0)):
        for title, sections in by_document.items():
            if depth < len(sections) and len(questions) < limit:
                questions.append(f"What does {title} say about {sections[depth].lower()}?")
    return questions


class Agent:
    def __init__(
        self,
        db: Database,
        index: VectorIndex,
        providers: ProviderRegistry,
        cache: AnswerCache,
        observer: Callable[[Trace], None] | None = None,
    ) -> None:
        self.db = db
        self.index = index
        self.providers = providers
        self.cache = cache
        self.observer = observer
        self._profiles: dict[str, Profile] = {}  # by collection; a rebuild makes a new collection

    async def run(self, kb_id: str, request: ChatRequest) -> AsyncIterator[Event]:
        kb = await asyncio.to_thread(self.db.get_kb, kb_id)
        if kb is None:
            yield {"type": "error", "message": "knowledge base not found"}
            return
        version, config = await asyncio.to_thread(self.db.serving_config, kb_id)
        trace = Trace(
            kb_id,
            version,
            request.query,
            request.session_id,
            level=config.telemetry.level,
        )
        try:
            async for event in self._events(kb, config, request, trace):
                yield event
        finally:
            self._price(trace, config)
            self._finish(trace, config)

    async def try_out(
        self, kb_id: str, query: str, version: int | None = None, model: tuple[str, str] | None = None
    ) -> dict[str, Any]:
        """Answer a question with another settings version or (provider, model), leaving no mark.

        Nothing is remembered or reused, and it is not counted in Activity: it is a test, not a visitor's question.
        """
        kb = await asyncio.to_thread(self.db.get_kb, kb_id)
        if kb is None:
            raise KeyError(kb_id)
        used, config = await asyncio.to_thread(self.db.serving_config, kb_id, version)
        provider, name = model or (config.generation.provider, config.generation.model)
        config = config.model_copy(
            update={
                "cache": config.cache.model_copy(update={"enabled": False}),
                "generation": config.generation.model_copy(update={"provider": provider, "model": name}),
            }
        )
        trace = Trace(kb_id, used, "", model=name)
        answer, error, done = "", None, {}
        sources: list[dict[str, Any]] = []
        async for event in self._events(kb, config, ChatRequest(query, reader=MANAGER), trace):
            if event["type"] == "token":
                answer += event["text"]
            elif event["type"] == "sources":
                sources = event["sources"]
            elif event["type"] == "error":
                error = (trace.error or {}).get("message") or event["message"]
            elif event["type"] == "done":
                done = event
        self._price(trace, config)
        return {
            "version": used,
            "provider": provider,
            "model": name,
            "outcome": trace.outcome,
            "answer": answer.strip(),
            "sources": sources,
            "citations": done.get("citations", []),
            "claims": done.get("claims", []),
            "verify": trace.verify,
            "total_ms": round(trace.elapsed_ms(), 1),
            "tokens": trace.tokens,
            "cost": trace.cost,
            "error": error,
        }

    async def _events(
        self, kb: dict[str, Any], config: KnowledgeBaseConfig, request: ChatRequest, trace: Trace
    ) -> AsyncIterator[Event]:
        """The answer as it is made, with every failure turned into an error event."""
        targets = await asyncio.to_thread(self._targets, kb, config, trace, request.reader)
        if not targets:
            trace.outcome = "error"
            trace.error = {"stage": "prepare", "type": "NotBuilt", "message": "build the knowledge base first"}
            message = "This chatbot has not been built yet."
            if config.retrieval.groups:
                message = "Build this chatbot, or the chatbots it searches, first."
            yield {"type": "error", "message": message, "trace_id": trace.id}
            return
        if any(request.filters.get(name) for name in scope_of.CHOICES):
            targets = await asyncio.to_thread(self._pick, targets, request.filters, trace)
        current_stage = "prepare"
        try:
            async for event in self._answer(kb, config, request, trace, targets):
                if event["type"] == "status":
                    current_stage = event["stage"]
                yield event
        except ProviderError as exc:
            trace.outcome = "error"
            trace.error = {"stage": current_stage, "type": "ProviderError", "message": str(exc)}
            message = "Archie couldn't reach its model server. Try again shortly; details are in Activity."
            yield {"type": "error", "message": message, "trace_id": trace.id}
        except Exception as exc:
            logger.exception("chat failed at %s", current_stage)
            trace.outcome = "error"
            trace.error = {"stage": current_stage, "type": type(exc).__name__, "message": str(exc)[:500]}
            yield {"type": "error", "message": "Something went wrong; see the trace for details.", "trace_id": trace.id}

    def _price(self, trace: Trace, config: KnowledgeBaseConfig) -> None:
        price = self.db.model_price(config.generation.provider, config.generation.model)
        if price:  # at today's price, so a later change leaves past answers as they were
            sent = trace.tokens.get("prompt", 0) + trace.helper_tokens[0]
            written = trace.tokens.get("completion", 0) + trace.helper_tokens[1]
            trace.cost = round((sent * price["input"] + written * price["output"]) / 1_000_000, 8)

    async def search(self, kb_id: str, query: str, reader: Reader = STRANGER) -> list[dict[str, Any]]:
        """The passages an answer would be written from, without writing one."""
        kb = await asyncio.to_thread(self.db.get_kb, kb_id)
        if kb is None:
            return []
        version, config = await asyncio.to_thread(self.db.serving_config, kb_id)
        trace = Trace(kb_id, version, "")  # collects notes; a search is not a chat, so it is not kept
        targets = await asyncio.to_thread(self._targets, kb, config, trace, reader)
        memo: dict[tuple[str, ...], list[list[float] | None]] = {}
        vectors: dict[str, list[list[float] | None]] = {
            t.kb_id: await self._embed(t.config, [query], memo) if t.config.retrieval.mode != "keyword" else [None]
            for t in targets
        }
        reranker = await self._reranker(config, trace)
        candidates = config.retrieval.candidates
        result = await self._retrieve_all([query], vectors, targets, config, reranker, None, candidates)
        if config.context.follow_references and result.selected:
            result.selected += await self._follow_references(
                query, result.selected, targets, reranker, None, memo, trace
            )
        return [source_label(i, c, old_before(config)) for i, c in enumerate(result.selected, start=1)]

    def _targets(self, kb: dict[str, Any], config: KnowledgeBaseConfig, trace: Trace, reader: Reader) -> list[Target]:
        targets = []
        own = kb["active_collection"]
        if own and not (config.retrieval.groups and not self.db.collection_stats(own).get("chunks")):
            hidden = hidden_from(self.db, kb, reader)
            targets.append(
                Target(kb["id"], kb["name"], kb["active_collection"], config, kb["built_index_hash"] or "", hidden)
            )
        for group_id in dict.fromkeys(config.retrieval.groups):
            group = self.db.get_kb(group_id) if group_id != kb["id"] else None
            if group is None or not group["active_collection"] or group["built_version"] is None:
                trace.decide(f"skipped {group['name'] if group else group_id}: not built or no longer exists")
                continue
            _, built = self.db.get_config(group_id, group["built_version"])
            # The group's own search settings fit its index; ranking and context follow the asking chatbot.
            merged = built.model_copy(update={"rerank": config.rerank, "context": config.context})
            collection, index_hash = group["active_collection"], group["built_index_hash"]
            hidden = hidden_from(self.db, group, reader)  # each group's own rules
            targets.append(Target(group_id, group["name"], collection, merged, index_hash, hidden))
        return targets

    async def _profile(self, target: Target) -> Profile:
        if target.collection not in self._profiles:
            if len(self._profiles) > 64:
                self._profiles.clear()
            payloads = await asyncio.to_thread(self.index.sample_payloads, target.collection, PROFILE_SAMPLE)
            self._profiles[target.collection] = profile_of(payloads)
        return self._profiles[target.collection]

    async def _embed(
        self, config: KnowledgeBaseConfig, queries: list[str], memo: dict[tuple[str, ...], list[list[float] | None]]
    ) -> list[list[float] | None]:
        """Query vectors in this config's search model; each model embeds each query once per request."""
        key = (config.embedding.provider, config.embedding.model, *queries)
        if key not in memo:
            provider = self.providers.get(config.embedding.provider)
            memo[key] = list(await provider.embed(config.embedding.model, queries, "query"))
        return memo[key]

    def _finish(self, trace: Trace, config: KnowledgeBaseConfig) -> None:
        if config.telemetry.questions == "off":
            trace.forget_question()
        elif config.telemetry.questions == "redacted":
            trace.redact(Redactor(config.privacy.detectors).redact)
        if trace.level != "minimal":
            self.db.insert_trace(trace.to_record())
        REQUEST_LOGGER.info(trace.log_line())
        if self.observer:
            self.observer(trace)

    async def _answer(
        self, kb: dict[str, Any], config: KnowledgeBaseConfig, request: ChatRequest, trace: Trace, targets: list[Target]
    ) -> AsyncIterator[Event]:
        llm = self.providers.get(config.generation.provider)
        trace.model = config.generation.model
        remembers = request.session_id and config.telemetry.questions != "off"
        session_id = f"{kb['id']}:{request.session_id}" if remembers else None  # one chatbot's memory only
        history = (
            await asyncio.to_thread(self.db.turns, session_id, config.cache.memory_turns, time.time() - MEMORY_TTL_S)
            if config.cache.memory and session_id
            else (request.history or [])[-config.cache.memory_turns :]
        )
        question = request.query.strip()

        condensed = False
        # Which words point back is only known for English, so any other question is read with the conversation.
        if history and (is_referential(question) or not looks_english(question)):
            yield {"type": "status", "stage": "condense"}
            with trace.span("condense"):
                transcript = "\n".join(f"User: {q}\nAssistant: {a[:600]}" for q, a in history)
                question = (
                    await self._complete(
                        llm, config, CONDENSE_PROMPT.format(history=transcript, question=question), trace
                    )
                    or question
                )
            condensed = True
            trace.decide("condensed follow-up into a standalone question")

        if is_smalltalk(question):
            trace.decide("small talk: answered without searching")
            name = request.profile.get("name")
            answer = (
                f"Hi{' ' + name if name else ''}! Ask me anything about the documents in "
                f"'{kb['name']}' and I will answer with sources."
            )
            trace.outcome = "answered"
            yield {"type": "token", "text": answer}
            await self._remember(session_id, request.query, answer)
            yield {"type": "done", "outcome": "answered", "citations": [], "trace_id": trace.id}
            return
        trace.decide("searched the documents")

        memo: dict[tuple[str, ...], list[list[float] | None]] = {}
        vector = None
        if config.cache.enabled and config.cache.semantic:
            yield {"type": "status", "stage": "embed"}
            with trace.span("embed"):
                vector = (await self._embed(config, [question], memo))[0]

        personalised = any(request.profile.values())
        index_hash = kb["built_index_hash"] or ""
        if config.retrieval.groups:  # an answer also depends on every group's index
            index_hash = hashlib.sha256("|".join(f"{t.kb_id}:{t.index_hash}" for t in targets).encode()).hexdigest()
        scope = scope_key(kb["id"], index_hash, config.query_fingerprint())
        if view := view_key([t.hidden for t in targets]):
            scope += f":{view}"
        # The cache writes questions down, so it follows the same choice. One naming a person rarely comes twice anyway.
        private = not config.keeps_questions() or (
            config.telemetry.questions == "redacted" and redact(question, config.privacy.detectors) != question
        )
        cacheable = config.cache.enabled and not (condensed or personalised or request.filters or private)
        if config.cache.enabled and not cacheable:
            reason = (
                "follow-up"
                if condensed
                else "personalised request"
                if personalised
                else "filtered request"
                if request.filters
                else "private question"
            )
            trace.decide(f"cache bypassed: {reason}")
        if cacheable:
            with trace.span("cache") as attributes:
                hit = await asyncio.to_thread(self.cache.lookup, scope, question, vector, config.cache)
                attributes["hit"] = bool(hit)
            if hit:
                trace.cache_hit, trace.outcome = True, "cache_hit"
                trace.decide(f"cache hit ({hit.match}, similarity {hit.similarity:.2f})")
                yield {"type": "sources", "sources": hit.citations}
                yield {"type": "token", "text": hit.answer}
                await self._remember(session_id, request.query, hit.answer)
                yield {"type": "done", "outcome": "cache_hit", "citations": hit.citations, "trace_id": trace.id}
                return

        queries = [question]
        if "decompose" in config.agent.strategies and looks_multi_part(question):
            yield {"type": "status", "stage": "decompose"}
            with trace.span("decompose"):
                lines = (
                    await self._complete(llm, config, DECOMPOSE_PROMPT.format(question=question), trace)
                ).splitlines()
            sub_questions = [line.strip(" -•\t") for line in lines if line.strip(" -•\t")][:3]
            if len(sub_questions) > 1:
                queries = sub_questions
                trace.decide(f"decomposed into {len(sub_questions)} sub-questions")

        routed = targets
        if len(targets) > 1 and config.retrieval.routing == "auto":
            yield {"type": "status", "stage": "route"}
            with trace.span("route") as attributes:
                profiles = {t.name: await self._profile(t) for t in targets}
                decision = route(question, profiles)
                attributes["groups"] = decision.chosen
            routed = [t for t in targets if t.name in decision.chosen]
            trace.decide(f"routed: {decision.reason}")
        elif len(targets) > 1:
            trace.decide(f"searched all {len(targets)} groups")

        # Runs beside the search, so an exact figure adds little waiting. Filters pick passages; tables ignore them.
        calculation = None
        if config.agent.calculate and not request.filters and any(self.index.tables.has(t.collection) for t in routed):
            calculation = asyncio.create_task(self._calculate(llm, config, question, routed, trace))

        reranker = await self._reranker(config, trace)
        candidates = config.retrieval.candidates
        filters = {key: value for key, value in request.filters.items() if key not in scope_of.CHOICES} or None
        everywhere = routed
        routed = await self._named(question, targets, trace) or routed
        retry_strategies = [s for s in config.agent.strategies if s != "decompose"]
        attempt = 0
        while True:
            dense = [t for t in routed if t.config.retrieval.mode != "keyword"]
            vectors: dict[str, list[list[float] | None]] = {t.kb_id: [None] * len(queries) for t in routed}
            missing = any((t.config.embedding.provider, t.config.embedding.model, *queries) not in memo for t in dense)
            if missing:
                yield {"type": "status", "stage": "embed"}
            with trace.span("embed") if missing else contextlib.nullcontext():
                for t in dense:
                    vectors[t.kb_id] = await self._embed(t.config, queries, memo)
            yield {"type": "status", "stage": "retrieve"}
            with trace.span("retrieve", attempt=attempt) as attributes:
                result = await self._retrieve_all(queries, vectors, routed, config, reranker, filters, candidates)
                attributes.update(result.funnel, confidence=result.confidence)
            confident = bool(result.selected) and result.confidence >= config.agent.confidence_threshold
            if not confident and routed is not everywhere and not attempt:
                trace.decide("nothing good in the named document: searched everything")
                routed = everywhere
                continue
            if confident or attempt >= config.agent.max_reformulations or not retry_strategies:
                break
            strategy = retry_strategies[attempt % len(retry_strategies)]
            attempt += 1
            reason = "no results" if not result.selected else f"confidence {result.confidence:.2f}"
            trace.decide(f"retry {attempt}: {strategy} ({reason})")
            yield {"type": "status", "stage": f"reformulate:{strategy}"}
            if strategy == "rewrite":
                with trace.span("rewrite"):
                    rewritten = await self._complete(llm, config, REWRITE_PROMPT.format(question=question), trace)
                queries = [rewritten or question]
            else:  # broaden: more candidates, every group; what the person limited it to still holds
                candidates, routed = candidates * 2, targets

        if config.context.follow_references and confident:
            result.selected += await self._follow_references(
                question, result.selected, targets, reranker, filters, memo, trace
            )
        if calculation:
            yield {"type": "status", "stage": "calculate"}
            if calculated := await calculation:
                result.selected.insert(0, calculated)
                result.confidence = 1.0
        trace.funnel, trace.confidence, trace.retries = result.funnel, result.confidence, attempt
        trace.candidates = [c.summary(rank) for rank, c in enumerate(result.ranked[:10], start=1)]

        if not result.selected or result.confidence < config.agent.confidence_threshold:
            trace.outcome = "abstained"
            trace.decide("abstained: " + ("no relevant chunks" if not result.selected else "low confidence"))
            closest = [
                source_label(i, c, old_before(config)) | {"closest": True}
                for i, c in enumerate(result.ranked[:3], start=1)
            ]
            answer = config.agent.abstain_message
            yield {"type": "sources", "sources": closest}
            yield {"type": "token", "text": answer}
            await self._remember(session_id, request.query, answer)
            yield {
                "type": "done",
                "outcome": "abstained",
                "citations": closest,
                "summary": answer_summary(trace),
                "trace_id": trace.id,
            }
            return

        sources = [source_label(i, c, old_before(config)) for i, c in enumerate(result.selected, start=1)]
        yield {"type": "sources", "sources": sources}
        redact_prompt = redacts_prompt(config, llm)
        if redact_prompt:
            trace.decide("sources redacted for a remote model")
        prompt = config.generation.prompt_template.format(
            profile=format_profile(request.profile),
            sources=format_sources(result.selected, Redactor(config.privacy.detectors) if redact_prompt else None),
            question=question,
        )
        trace.prompt = prompt
        buffered = config.agent.verification != "off" and config.agent.on_verify_fail == "abstain"
        yield {"type": "status", "stage": "generate"}
        options = self._chat_options(config)
        parts: list[str] = []
        with trace.span("generate") as attributes:
            messages = [
                {"role": "system", "content": config.generation.system_prompt},
                {"role": "user", "content": prompt},
            ]
            async for token in llm.chat(messages, options):
                if trace.ttft_ms is None:
                    trace.ttft_ms = trace.elapsed_ms()
                parts.append(token)
                if not buffered:
                    yield {"type": "token", "text": token}
            attributes.update(
                prompt_tokens=options.usage.prompt_tokens or estimate_tokens(prompt),
                completion_tokens=options.usage.completion_tokens,
            )
        trace.tokens = {
            "prompt": options.usage.prompt_tokens or estimate_tokens(prompt),
            "completion": options.usage.completion_tokens,
        }
        answer = "".join(parts).strip()

        verdict, reason = "skipped", "verification off"
        checked: list[claims.Claim] = []
        if config.agent.verification != "off":
            yield {"type": "status", "stage": "verify"}
            with trace.span("verify", method=config.agent.verification) as attributes:
                if config.agent.verification == "claims":
                    checked, verdict, reason = await self._check_claims(answer, result.selected, trace)
                    attributes["support"] = support_of(checked)
                elif config.agent.verification == "citations":
                    verdict, reason = verify_citations(answer, len(sources))
                else:
                    verdict, reason = await self._judge(llm, config, prompt, answer, trace)
        trace.verify = verdict
        outcome = "answered"
        if verdict == "fail" and config.agent.on_verify_fail == "abstain":
            outcome, answer = "abstained", config.agent.abstain_message
            trace.decide(f"abstained: answer failed verification ({reason})")
        if buffered:
            yield {"type": "token", "text": answer}
        yield {"type": "verdict", "verdict": verdict, "reason": reason}
        trace.outcome = outcome

        used = sorted(set(cited_labels(answer)))
        citations = [sources[label - 1] for label in used if 1 <= label <= len(sources)] or (
            sources if outcome == "answered" else []
        )
        await self._remember(session_id, request.query, answer)
        if cacheable and outcome == "answered" and verdict != "fail":
            await asyncio.to_thread(self.cache.record, scope, question, vector, answer, citations, config.cache)
        yield {
            "type": "done",
            "outcome": outcome,
            "citations": citations,
            "verify": verdict,
            "verify_reason": reason,
            "claims": [
                {
                    "text": c.text,
                    "support": round(c.support, 3),
                    "backed": c.support >= claims.SUPPORTED,
                    "sources": [f"S{label}" for label in c.labels],
                }
                for c in checked
            ]
            if outcome == "answered"
            else [],
            "summary": answer_summary(trace),
            "tokens": trace.tokens,
            "trace_id": trace.id,
        }

    def _pick(self, targets: list[Target], filters: dict[str, Any], trace: Trace) -> list[Target]:
        """The targets limited to the folder or kind a person picked."""
        limited = []
        for target in targets:
            uris = scope_of.picked(self.db.document_reports(target.collection), filters)
            limited.append(replace(target, only=[uri for uri in uris if not target.hidden.covers(uri)]))
        trace.decide(f"limited to {sum(len(t.only or ()) for t in limited)} documents the person picked")
        return [t for t in limited if t.only] or limited[:1]

    async def _named(self, question: str, targets: list[Target], trace: Trace) -> list[Target]:
        """The targets limited to documents the question names; empty when it names none."""
        if not scope_of.may_name_document(question):
            return []

        def find() -> list[Target]:
            found = []
            for target in targets:
                # shortcut: reads every document's title for such a question; keep titles in memory past ~20,000.
                uris = scope_of.named(question, self.db.document_reports(target.collection), target.hidden)
                if target.only is not None:
                    uris = [uri for uri in uris if uri in set(target.only)]
                if uris:
                    found.append(replace(target, only=uris))
            return found

        found = await asyncio.to_thread(find)
        if found:
            trace.decide("the question names " + ", ".join(uri for t in found for uri in t.only or ()))
        return found

    async def _follow_references(
        self,
        question: str,
        selected: list[Candidate],
        targets: list[Target],
        reranker: Reranker | None,
        filters: dict[str, Any] | None,
        memo: dict[tuple[str, ...], list[list[float] | None]],
        trace: Trace,
    ) -> list[Candidate]:
        """The best passage of each document that a found passage refers to: "see the travel policy".

        Such a passage often shares no words with the question, so no search for the question would find it."""

        def find() -> list[tuple[Target, str, str]]:
            found: dict[tuple[str, str], tuple[Target, str, str]] = {}
            for target in targets:
                mine = [c for c in selected if len(targets) == 1 or c.payload.get("group") == target.name]
                if not mine:
                    continue
                # shortcut: reads every document's title per question; keep titles in memory past ~20,000 documents.
                reports = self.db.document_reports(target.collection)
                known = {c.payload.get("document_uri") for c in selected}
                for candidate in mine:
                    for uri, sentence in scope_of.referred(candidate.text, reports, target.hidden):
                        if uri not in known and (target.only is None or uri in target.only):
                            found.setdefault((target.kb_id, uri), (target, uri, sentence))
            return list(found.values())[:MAX_REFERENCES]

        added: list[Candidate] = []
        references = await asyncio.to_thread(find)
        with trace.span("references", found=len(references)) if references else contextlib.nullcontext():
            for target, uri, sentence in references:
                # The sentence says what to look for there ("class C, as listed in the hardware catalogue").
                query = f"{question} {sentence}"
                config = target.config.model_copy(
                    update={"rerank": target.config.rerank.model_copy(update={"min_relevance": 0.0, "top_n": 1})}
                )
                vector = (await self._embed(config, [query], memo))[0] if config.retrieval.mode != "keyword" else None
                read = await retrieve(
                    query,
                    vector,
                    collection=target.collection,
                    config=config,
                    index=self.index,
                    reranker=reranker,
                    filters=_within(filters, [uri]),
                    candidates=config.retrieval.candidates,
                    hidden=target.hidden,
                )
                used = sum(estimate_tokens(c.text) for c in (*selected, *added))
                for candidate in read.selected:
                    if used + estimate_tokens(candidate.text) <= config.context.token_budget:
                        if len(targets) > 1:
                            candidate.payload = {**candidate.payload, "group": target.name}
                        added.append(candidate)
                        trace.decide(f"followed a reference to {uri}")
        return added

    async def _retrieve_all(
        self,
        queries: list[str],
        vectors: dict[str, list[list[float] | None]],
        targets: list[Target],
        config: KnowledgeBaseConfig,
        reranker: Reranker | None,
        filters: dict[str, Any] | None,
        candidates: int,
    ) -> RetrievalResult:
        jobs = [(i, target) for i in range(len(queries)) for target in targets]
        results = await asyncio.gather(
            *(
                retrieve(
                    queries[i],
                    vectors[target.kb_id][i],
                    collection=target.collection,
                    config=target.config,
                    index=self.index,
                    reranker=reranker,
                    filters=_within(filters, target.only),
                    candidates=candidates,
                    hidden=target.hidden,
                )
                for i, target in jobs
            )
        )
        if config.retrieval.groups:  # name the group on each passage, for citations and the prompt
            for (_, target), result in zip(jobs, results, strict=True):
                for candidate in result.ranked:
                    candidate.payload = {**candidate.payload, "group": target.name}
        # Any group may hold the answer to a question, so the best group sets its confidence.
        by_query: list[list[RetrievalResult]] = [[] for _ in queries]
        for (i, _), result in zip(jobs, results, strict=True):
            by_query[i].append(result)
        per_query = [self._merge(found, config, config.rerank.top_n, max) for found in by_query]
        # Every sub-question needs evidence, so the weakest one sets the confidence.
        return self._merge(per_query, config, config.rerank.top_n * len(queries), min)

    @staticmethod
    def _merge(
        results: list[RetrievalResult], config: KnowledgeBaseConfig, top_n: int, confidence: Callable[..., float]
    ) -> RetrievalResult:
        if len(results) == 1:
            return results[0]

        def best_of(lists: list[list[Candidate]]) -> list[Candidate]:
            best: dict[str, Candidate] = {}
            for candidate in (c for found in lists for c in found):
                if candidate.id not in best or candidate.relevance > best[candidate.id].relevance:
                    best[candidate.id] = candidate
            return sorted(best.values(), key=lambda c: c.relevance, reverse=True)

        pool = best_of([r.selected for r in results])
        if config.context.dedup:
            pool = deduplicate(pool, config.context.near_duplicate_threshold)
        selected = fit_budget(pool, top_n, config.context.token_budget)
        keys = dict.fromkeys(key for r in results for key in r.funnel)
        funnel = {key: sum(r.funnel.get(key, 0) for r in results) for key in keys}
        funnel["context"] = len(selected)
        funnel["context_tokens"] = sum(estimate_tokens(c.text) for c in selected)
        ranked = best_of([r.ranked for r in results])  # the closest passages, shown when Archie abstains
        return RetrievalResult(selected, ranked, funnel, confidence(r.confidence for r in results))

    async def _calculate(
        self, llm: ModelProvider, config: KnowledgeBaseConfig, question: str, targets: list[Target], trace: Trace
    ) -> Candidate | None:
        """Work the answer out from the tables, when the question needs it. A failure leaves the search to answer."""
        workspace = None
        try:
            with trace.span("calculate") as attributes:
                hidden = set().union(*(self.db.edited_documents(t.kb_id) for t in targets))
                files = [
                    (t.name if len(targets) > 1 else "", self.index.tables.path(t.collection))
                    for t in targets
                    if self.index.tables.has(t.collection)
                ]
                workspace = await asyncio.to_thread(tables.Workspace, files, hidden, [t.hidden for t in targets])
                if not workspace.views:
                    return None
                described = await asyncio.to_thread(workspace.describe, question)
                if redacts_prompt(config, llm):
                    described = Redactor(config.privacy.detectors).redact(described)
                prompt = tables.QUERY_PROMPT.format(tables=described, question=question)
                query = tables.query_of(await self._complete(llm, config, prompt, trace, max_tokens=500))
                if query is None:
                    trace.decide("tables: the question needs no calculation")
                    return None
                try:
                    result = await asyncio.to_thread(workspace.run, query)
                except tables.QueryError as exc:
                    fix = tables.FIX_PROMPT.format(prompt=prompt, query=query, error=exc)
                    query = tables.query_of(await self._complete(llm, config, fix, trace, max_tokens=500))
                    if query is None:
                        attributes["failed"] = str(exc)
                        trace.decide("tables: gave up on a query that failed")
                        return None
                    result = await asyncio.to_thread(workspace.run, query)
                attributes["query"] = result.query
                if not result.sources or all(value is None for row in result.rows for value in row):
                    trace.decide("tables: the query found nothing")
                    return None
        except Exception as exc:
            logger.warning("calculation failed: %s", type(exc).__name__)  # the message may quote the question
            trace.decide(f"tables: could not calculate ({type(exc).__name__})")
            return None
        finally:
            if workspace:
                await asyncio.to_thread(workspace.close)
        trace.decide(f"calculated from {', '.join(s['file_name'] for s in result.sources)}")
        first = result.sources[0]
        payload = {**first, "calculated": True}
        if len(result.sources) > 1:
            names = dict.fromkeys(source["file_name"] for source in result.sources)
            payload = {"file_name": ", ".join(names), "group": first["group"], "calculated": True}
        text = tables.as_text(question, result)
        return Candidate(id="calculated", text=text, payload=payload | {"text": text}, relevance=1.0)

    async def _check_claims(
        self, answer: str, passages: list[Candidate], trace: Trace
    ) -> tuple[list[claims.Claim], str, str]:
        """Each cited sentence against its passages; falls back to the citation check without the model."""
        labels = cited_labels(answer)
        if not labels or any(not 1 <= label <= len(passages) for label in labels):
            return [], *verify_citations(answer, len(passages))
        try:
            model = await asyncio.to_thread(self.providers.claim_checker)
            stated = claims.claims_of(answer, len(passages))
            names = [source_names(p.payload) for p in passages]
            checked = await asyncio.to_thread(claims.check, model, stated, [p.text for p in passages], names)
        except Exception as exc:
            trace.decide(f"claim check unavailable, checked citations instead ({type(exc).__name__})")
            logger.warning("claim check unavailable: %s", exc)
            return [], *verify_citations(answer, len(passages))
        for claim in checked:  # figures from a calculation are compared, not judged by the language model
            cited = [passages[label - 1] for label in claim.labels]
            if any(p.payload.get("calculated") for p in cited):
                matches = tables.numbers_match(claims.hypothesis(claim.text), "\n".join(p.text for p in cited))
                claim.support = claim.support if matches is None else float(matches)
        verdict, reason = claims.verdict(checked)
        trace.decide(f"claim check: {reason}")
        return checked, verdict, reason

    async def _reranker(self, config: KnowledgeBaseConfig, trace: Trace) -> Reranker | None:
        if not config.rerank.enabled:
            return None
        try:
            return await asyncio.to_thread(self.providers.reranker, config.rerank.model)
        except Exception as exc:
            trace.decide(f"reranker unavailable, using retrieval scores ({type(exc).__name__})")
            logger.warning("reranker %s unavailable: %s", config.rerank.model, exc)
            return None

    @staticmethod
    def _chat_options(
        config: KnowledgeBaseConfig, *, max_tokens: int | None = None, temperature: float | None = None
    ) -> ChatOptions:
        generation = config.generation
        return ChatOptions(
            model=generation.model,
            temperature=generation.temperature if temperature is None else temperature,
            max_tokens=max_tokens or generation.max_tokens,
            context_window=generation.context_window,
            thinking=generation.thinking,
        )

    async def _complete(
        self, llm: ModelProvider, config: KnowledgeBaseConfig, prompt: str, trace: Trace, max_tokens: int = 200
    ) -> str:
        """A short, deterministic helper call (condense, rewrite, decompose, judge)."""
        options = self._chat_options(config, max_tokens=max_tokens, temperature=0.0)
        options.thinking = False
        messages = [{"role": "user", "content": prompt}]
        reply = "".join([token async for token in llm.chat(messages, options)])
        trace.helper_tokens[0] += options.usage.prompt_tokens or estimate_tokens(prompt)
        trace.helper_tokens[1] += options.usage.completion_tokens
        return reply.strip().strip('"')

    async def _judge(
        self, llm: ModelProvider, config: KnowledgeBaseConfig, prompt: str, answer: str, trace: Trace
    ) -> tuple[str, str]:
        reply = await self._complete(llm, config, JUDGE_PROMPT.format(sources=prompt, answer=answer), trace)
        match = re.search(r"\{.*\}", reply, re.DOTALL)
        try:
            verdict = json.loads(match.group()).get("verdict", "") if match else ""
        except json.JSONDecodeError:
            verdict = ""
        if verdict == "unsupported":
            return "fail", "judge: unsupported"
        if verdict in ("supported", "partially_supported"):
            return "pass", f"judge: {verdict}"
        return "skipped", "judge reply was not valid JSON"

    async def _remember(self, session_id: str | None, question: str, answer: str) -> None:
        if session_id:
            await asyncio.to_thread(self.db.add_turn, session_id, question, answer, MEMORY_TURNS_KEPT)
