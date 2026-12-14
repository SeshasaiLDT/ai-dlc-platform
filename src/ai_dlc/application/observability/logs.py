"""Structured JSON logs that always carry the correlation identifiers (AIDLC-64)."""

import json
import logging
from datetime import UTC, datetime

from .tracing import Span, safe_attributes, safe_code

ID_FIELDS = ("trace_id", "span_id", "correlation_id", "request_id", "initiative_id")


class SpanLogSink:
    """One JSON line per span on a standard logger; the runtime ships it to its log store."""

    def __init__(self, logger: logging.Logger | None = None):
        self._logger = logger or logging.getLogger("ai_dlc.trace")

    def record(self, span: Span) -> None:
        line = span.model_dump(mode="json", exclude_none=True)
        line["duration_ms"] = span.duration_ms
        line["message"] = span.name
        self._logger.log(
            logging.WARNING if span.status == "error" else logging.INFO,
            json.dumps(line, sort_keys=True, separators=(",", ":")),
        )


class GatewayLogSink:
    """GatewayTelemetrySink: the Gateway knows the correlation ID, not the trace ID.

    Its lines join a trace through `correlation_id`. The trace-attributed tool span, with
    latency and error code, is emitted by `TracedToolProvider` on the calling side.
    """

    def __init__(self, logger: logging.Logger | None = None, clock=lambda: datetime.now(UTC)):
        self._logger = logger or logging.getLogger("ai_dlc.gateway")
        self._clock = clock

    def record(self, event) -> None:
        line = {
            "message": "gateway.tool",
            "timestamp": self._clock().astimezone(UTC).isoformat(),
            "correlation_id": event.correlation_id,
            "initiative_id": event.initiative_id,
            "duration_ms": event.latency_ms,
            **safe_attributes(
                {"operation": event.action, "tool": event.tool_name, "outcome": event.outcome}
            ),
        }
        self._logger.info(json.dumps(line, sort_keys=True, separators=(",", ":")))


class KnowledgeRetrievalLogSink:
    """RetrievalObserver: one line per retrieval.

    Models, profile, candidate counts, stage timings and fallback reasons. The question, the
    chunks, their sources' names and anything a model returned never reach this line.
    """

    def __init__(self, logger: logging.Logger | None = None, clock=lambda: datetime.now(UTC)):
        self._logger = logger or logging.getLogger("ai_dlc.knowledge")
        self._clock = clock

    def retrieval(self, trace) -> None:
        line: dict = {
            "kind": "knowledge.retrieval",
            "timestamp": self._clock().isoformat(),
            "initiative_id": trace.initiative_id,
            "mode": trace.mode,
            "outcome": trace.outcome,
            "sources": trace.sources,
            "requested": trace.requested,
            "reranked": trace.reranked,
            "candidates": {name: int(count) for name, count in sorted(trace.candidates.items())},
            "duration_ms": {
                name: round(float(value), 1) for name, value in sorted(trace.duration_ms.items())
            },
            "degraded": [code for code in trace.degraded if safe_code(code)],
        }
        for name in ("embedding_profile", "embedding_model", "rerank_model", "error_code"):
            if safe_code(getattr(trace, name)):
                line[name] = getattr(trace, name)
        level = logging.INFO if trace.outcome == "ok" else logging.WARNING
        self._logger.log(level, json.dumps(line, sort_keys=True, separators=(",", ":")))


def log_event(logger: logging.Logger, message: str, *, level: int = logging.INFO, **fields) -> None:
    """A structured application log line. Only identifiers, codes and safe attributes pass."""
    line: dict = {"message": safe_code(message) or "event"}
    for name in (*ID_FIELDS, "execution_id", "task_id"):
        if isinstance(fields.get(name), str):
            line[name] = fields[name]
    if safe_code(fields.get("error_code")):
        line["error_code"] = fields["error_code"]
    line.update(safe_attributes(fields.get("attributes")))
    logger.log(level, json.dumps(line, sort_keys=True, separators=(",", ":")))
