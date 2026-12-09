"""W3C traceparent propagation and structured JSON logging."""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

_TRACEPARENT_RE = re.compile(
    r"^(?P<version>[0-9a-f]{2})-(?P<trace_id>[0-9a-f]{32})-(?P<span_id>[0-9a-f]{16})-(?P<flags>[0-9a-f]{2})$"
)


@dataclass(frozen=True)
class TraceContext:
    """W3C Trace Context (traceparent) + X-Request-ID carrier."""

    trace_id: str
    span_id: str
    request_id: str
    trace_flags: str = "01"
    parent_span_id: str | None = None

    @property
    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{self.trace_flags}"

    def child_span(self) -> TraceContext:
        return TraceContext(
            trace_id=self.trace_id,
            span_id=secrets.token_hex(8),
            request_id=self.request_id,
            trace_flags=self.trace_flags,
            parent_span_id=self.span_id,
        )

    def propagation_headers(self, tenant_id: str) -> dict[str, str]:
        return {
            "traceparent": self.traceparent,
            "X-Request-ID": self.request_id,
            "X-Platform-Tenant": tenant_id,
        }


def parse_or_create_trace(
    traceparent: str | None = None,
    request_id: str | None = None,
) -> TraceContext:
    """Parse an incoming W3C traceparent header or generate a fresh trace context."""
    req_id = (request_id or "").strip() or f"req-{secrets.token_hex(8)}"
    if traceparent:
        match = _TRACEPARENT_RE.match(traceparent.strip().lower())
        if match:
            trace_id = match.group("trace_id")
            parent_span = match.group("span_id")
            flags = match.group("flags")
            if trace_id != "0" * 32 and parent_span != "0" * 16:
                return TraceContext(
                    trace_id=trace_id,
                    span_id=secrets.token_hex(8),
                    request_id=req_id,
                    trace_flags=flags,
                    parent_span_id=parent_span,
                )
    return TraceContext(
        trace_id=secrets.token_hex(16),
        span_id=secrets.token_hex(8),
        request_id=req_id,
        trace_flags="01",
    )


class StructuredJsonLogger:
    """Emits single-line JSON log records with trace_id, span_id, tenant_id, and hop."""

    def __init__(self, name: str = "platform_mesh") -> None:
        self._logger = logging.getLogger(name)
        if not self._logger.handlers:
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._logger.addHandler(handler)
            self._logger.setLevel(logging.INFO)
            self._logger.propagate = False

    def emit(
        self,
        *,
        event: str,
        trace_id: str,
        span_id: str,
        tenant_id: str,
        hop: str,
        level: str = "INFO",
        extra: dict[str, Any] | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": level.upper(),
            "event": event,
            "trace_id": trace_id,
            "span_id": span_id,
            "tenant_id": tenant_id,
            "hop": hop,
        }
        if extra:
            payload.update(extra)
        line = json.dumps(payload, sort_keys=True, default=str)
        log_level = getattr(logging, level.upper(), logging.INFO)
        self._logger.log(log_level, line)
        return line
