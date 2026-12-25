"""Optional export of request traces over OTLP, for Langfuse, Phoenix, Grafana, Datadog and the like.

On when OpenTelemetry's own variables name a receiver (OTEL_EXPORTER_OTLP_ENDPOINT, with OTEL_EXPORTER_OTLP_HEADERS
for its key). Sending happens in the background: a slow or missing receiver never delays an answer. Model attributes
follow OpenTelemetry's generative-AI names, so tools show tokens and models without setup.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

from ragkit import __version__

if TYPE_CHECKING:
    from ragkit.telemetry import Trace

logger = logging.getLogger(__name__)
_ENDPOINTS = ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")


class TraceExporter:
    def __init__(self) -> None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        name = os.environ.get("OTEL_SERVICE_NAME", "archie")
        self._provider = TracerProvider(
            resource=Resource.create({"service.name": name, "service.version": __version__}), shutdown_on_exit=False
        )
        self._provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        self._tracer = self._provider.get_tracer("ragkit")

    def export(self, trace: Trace) -> None:
        """Send a finished request: one span for the question, one inside it for each stage."""
        from opentelemetry.trace import SpanKind, Status, StatusCode, set_span_in_context

        def at(milliseconds: float) -> int:
            return int((trace.started_at + milliseconds / 1000) * 1e9)

        attributes: dict[str, Any] = {
            "archie.request_id": trace.id,
            "archie.chatbot_id": trace.kb_id,
            "archie.settings_version": trace.config_version,
            "archie.outcome": trace.outcome,
            "archie.cache_hit": trace.cache_hit,
            "archie.retries": trace.retries,
            "archie.confidence": trace.confidence,
            "archie.verified": trace.verify,
            "archie.cost_usd": trace.cost,
            "archie.decisions": trace.decisions,
            "session.id": trace.session_id,
            # The question as Archie stores it, with what its privacy settings remove; none at the minimal level.
            "input.value": (trace.query or None) if trace.level != "minimal" else None,
        }
        root = self._tracer.start_span("chat", kind=SpanKind.SERVER, start_time=at(0), attributes=_clean(attributes))
        inside = set_span_in_context(root)
        for span in trace.spans:
            details = {f"archie.{key}": value for key, value in span["attributes"].items()}
            kind = SpanKind.INTERNAL
            if span["name"] == "generate":
                kind = SpanKind.CLIENT
                details |= {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": trace.model,
                    "gen_ai.usage.input_tokens": trace.tokens.get("prompt"),
                    "gen_ai.usage.output_tokens": trace.tokens.get("completion"),
                }
            start = at(span["start_ms"])
            child = self._tracer.start_span(
                span["name"], context=inside, kind=kind, start_time=start, attributes=_clean(details)
            )
            if "error" in span:
                child.set_status(Status(StatusCode.ERROR, span["error"]))
            child.end(end_time=start + int(span["duration_ms"] * 1e6))
        if trace.error:
            root.set_status(Status(StatusCode.ERROR, trace.error["message"]))
        root.end(end_time=at(trace.elapsed_ms()))

    def close(self) -> None:
        self._provider.shutdown()


def _clean(attributes: dict[str, Any]) -> dict[str, Any]:
    """Only what a span can carry: plain values, and lists of text."""
    kept: dict[str, Any] = {}
    for key, value in attributes.items():
        if isinstance(value, str | bool | int | float):
            kept[key] = value
        elif isinstance(value, list | tuple):
            kept[key] = [str(item) for item in value]
    return kept


def exporter() -> TraceExporter | None:
    if not any(os.environ.get(name) for name in _ENDPOINTS):
        return None
    try:
        return TraceExporter()
    except ImportError:
        logger.warning("traces are not exported: install the 'otel' extra (pip install 'ragkit[otel]')")
        return None
