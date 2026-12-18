"""Per-tenant FinOps token metering, spend estimation, budget guardrails, and CSV export."""

from __future__ import annotations

import csv
import io
import math
import re
from typing import Any

# Published reference rates in USD per 1,000,000 tokens: (input_usd_per_1m, output_usd_per_1m).
# Local reference and local Ollama runs incur $0.00 API spend.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "local_reference_engine": (0.0, 0.0),
    "openai/gpt-4o-mini": (0.15, 0.60),
    "anthropic/claude-3-5-haiku": (0.80, 4.00),
    "gemini/gemini-2.0-flash": (0.10, 0.40),
    "ollama/local": (0.0, 0.0),
}

DEFAULT_MONTHLY_BUDGET_USD = 25.0
DEFAULT_MAX_TOKENS_PER_DAY = 0  # 0 = unlimited token cap unless configured

_TOKEN_SPLIT_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


class BudgetExceededError(Exception):
    """Raised when a tenant has reached a hard-enforced spend or daily token budget cap."""

    def __init__(
        self,
        *,
        tenant_id: str,
        message: str,
        code: str = "TENANT_BUDGET_EXCEEDED",
        budget_summary: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.tenant_id = tenant_id
        self.message = message
        self.code = code
        self.budget_summary = budget_summary or {}


def estimate_tokens(text: str | None) -> int:
    """Deterministic, zero-dependency token estimator (~4 chars/token blended with word/punct units)."""
    if not text:
        return 0
    stripped = text.strip()
    if not stripped:
        return 0
    char_est = math.ceil(len(stripped) / 4.0)
    unit_est = len(_TOKEN_SPLIT_RE.findall(stripped))
    return max(1, math.ceil((char_est + unit_est) / 2.0))


def _normalize_model_key(model_source: str | None) -> str:
    raw = (model_source or "local_reference_engine").strip()
    if raw.startswith("live_external_model:"):
        raw = raw[len("live_external_model:") :].strip()
    return raw or "local_reference_engine"


def lookup_model_pricing(model_source: str | None) -> tuple[float, float, str]:
    """Return (input_usd_per_1m, output_usd_per_1m, pricing_note) for a model_source."""
    key = _normalize_model_key(model_source)
    lower = key.lower()

    if lower in MODEL_PRICING_USD_PER_1M:
        in_rate, out_rate = MODEL_PRICING_USD_PER_1M[lower]
        if in_rate == 0.0 and out_rate == 0.0:
            return (
                0.0,
                0.0,
                f"Local execution ({key}): $0.00/1M input & output tokens.",
            )
        return (
            in_rate,
            out_rate,
            f"Published reference rate for {key}: ${in_rate:.2f}/1M input, ${out_rate:.2f}/1M output (estimate, not billing invoice).",
        )

    if lower.startswith("ollama/"):
        return (
            0.0,
            0.0,
            f"Local Ollama execution ({key}): $0.00/1M input & output tokens.",
        )

    for known_key, (in_rate, out_rate) in MODEL_PRICING_USD_PER_1M.items():
        if known_key != "local_reference_engine" and lower.startswith(known_key):
            return (
                in_rate,
                out_rate,
                f"Matched published reference rate ({known_key}) for {key}: ${in_rate:.2f}/1M input, ${out_rate:.2f}/1M output.",
            )

    # Provider-level fallback for unlisted external models
    if lower.startswith("openai/"):
        in_rate, out_rate = MODEL_PRICING_USD_PER_1M["openai/gpt-4o-mini"]
        return (
            in_rate,
            out_rate,
            f"Fallback OpenAI reference rate for {key}: ${in_rate:.2f}/1M input, ${out_rate:.2f}/1M output.",
        )
    if lower.startswith("anthropic/"):
        in_rate, out_rate = MODEL_PRICING_USD_PER_1M["anthropic/claude-3-5-haiku"]
        return (
            in_rate,
            out_rate,
            f"Fallback Anthropic reference rate for {key}: ${in_rate:.2f}/1M input, ${out_rate:.2f}/1M output.",
        )
    if lower.startswith("gemini/"):
        in_rate, out_rate = MODEL_PRICING_USD_PER_1M["gemini/gemini-2.0-flash"]
        return (
            in_rate,
            out_rate,
            f"Fallback Gemini reference rate for {key}: ${in_rate:.2f}/1M input, ${out_rate:.2f}/1M output.",
        )

    return (
        0.0,
        0.0,
        f"Unlisted model source ({key}): defaulted to $0.00 reference estimate.",
    )


def compute_usage_cost(
    prompt_text: str | None,
    response_text: str | None,
    model_source: str = "local_reference_engine",
) -> dict[str, Any]:
    """Compute deterministic token counts and estimated USD cost for a request/response pair."""
    prompt_tokens = estimate_tokens(prompt_text)
    completion_tokens = estimate_tokens(response_text)
    total_tokens = prompt_tokens + completion_tokens
    in_rate, out_rate, pricing_note = lookup_model_pricing(model_source)
    estimated_usd = round(
        (prompt_tokens / 1_000_000.0) * in_rate + (completion_tokens / 1_000_000.0) * out_rate,
        8,
    )
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "estimated_usd": estimated_usd,
        "pricing_note": pricing_note,
    }


LEDGER_CSV_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "trace_id",
    "tenant_id",
    "model_source",
    "outcome",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "estimated_usd",
)


def export_ledger_csv(rows: list[dict[str, Any]]) -> str:
    """Generate an RFC 4180 CSV ledger string from usage_ledger rows."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(LEDGER_CSV_COLUMNS)
    for row in rows:
        timestamp = str(row.get("timestamp") or row.get("created_at") or "")
        estimated = float(row.get("estimated_usd") or 0.0)
        writer.writerow(
            [
                timestamp,
                str(row.get("trace_id") or ""),
                str(row.get("tenant_id") or ""),
                str(row.get("model_source") or "local_reference_engine"),
                str(row.get("outcome") or ""),
                int(row.get("prompt_tokens") or 0),
                int(row.get("completion_tokens") or 0),
                int(row.get("total_tokens") or 0),
                f"{estimated:.8f}",
            ]
        )
    return buf.getvalue()
