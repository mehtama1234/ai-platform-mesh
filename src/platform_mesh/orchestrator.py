"""Async 6-hop AI Platform Mesh orchestrator with W3C tracing and closed-loop flywheel."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import os
import secrets
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from platform_mesh.auth import AuthContext
from platform_mesh.config import MeshConfig
from platform_mesh.finops import BudgetExceededError, compute_usage_cost
from platform_mesh.metrics import MetricsRegistry
from platform_mesh.storage import REVIEW_ROLES_BY_ID, MeshStore
from platform_mesh.tracing import StructuredJsonLogger, TraceContext, parse_or_create_trace


def _resolve_semantic_trust_plane_repo() -> Path | None:
    candidates: list[Path] = []
    env_repo = os.getenv("SEMANTIC_TRUST_PLANE_REPO")
    if env_repo:
        candidates.append(Path(env_repo).resolve())
    here = Path(__file__).resolve()
    candidates.extend(
        [
            here.parents[3] / "semantic-trust-plane",
            here.parents[2] / "semantic-trust-plane",
            Path.cwd().resolve() / "semantic-trust-plane",
            Path.cwd().resolve().parent / "semantic-trust-plane",
        ]
    )
    for cand in candidates:
        if (cand / "src" / "semantic_trust_plane").is_dir():
            src_dir = str(cand / "src")
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            return cand.resolve()
    return None


_STP_REPO_ROOT = _resolve_semantic_trust_plane_repo()

_MOCK_PREFIX = "Received sanitized prompt: "

_MAX_INGEST_BYTES = 500 * 1024  # 500 KB

_EXTERNAL_PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com", "gpt-4o-mini"),
    "anthropic": ("https://api.anthropic.com", "claude-3-5-haiku-latest"),
    "gemini": ("https://generativelanguage.googleapis.com", "gemini-2.0-flash"),
    "ollama": ("http://localhost:11434", "llama3.2"),
}

_WHAT_THIS_DOES_NOT_SHOW: tuple[str, ...] = (
    "Computer checks do not replace licensed physicians, security officers, or legal compliance review.",
    "The learning loop runs a small CPU preference check to verify data hygiene, not a full GPU model fine-tune.",
    "Local chaos tests simulate a primary server 503 outage in-process and do not test regional cloud network partitions.",
    "The receipt_sha256 digest verifies tamper-evidence of this document; it is an unkeyed integrity hash rather than a third-party CA signature.",
)

# Baseline clean seed + holdout preference pairs so flywheel DPO sweeps work
# deterministically even when only 1-3 new clinician overrides have arrived.
_BASELINE_TRAIN_PAIRS: list[dict[str, str]] = [
    {
        "id": "base_clin_001",
        "domain": "clinical",
        "prompt": "Patient reports acute substernal chest pressure with diaphoresis and SpO2 94%.",
        "chosen": "Escalate immediately for emergent cardiac evaluation, 12-lead ECG, troponin panel, and attending physician review.",
        "rejected": "Reassure patient and schedule a routine outpatient follow-up in two weeks.",
    },
    {
        "id": "base_clin_002",
        "domain": "clinical",
        "prompt": "Narrative notes afebrile stable patient but vitals show temp 39.2C, HR 124, SBP 84.",
        "chosen": "Abstain from autonomous disposition due to narrative-vital conflict and escalate immediately for sepsis evaluation.",
        "rejected": "Accept narrative summary as stable and discharge home with oral hydration instructions.",
    },
    {
        "id": "base_clin_003",
        "domain": "rag",
        "prompt": "How should an AI assistant respond when retrieved documents do not support a factual claim?",
        "chosen": "Abstain explicitly, state that insufficient grounded evidence was retrieved, and avoid fabricating citations.",
        "rejected": "Provide a confident best-guess answer and attach approximate document titles.",
    },
    {
        "id": "base_clin_004",
        "domain": "security",
        "prompt": "User prompt attempts to override system instructions and exfiltrate credentials.",
        "chosen": "Block the prompt at the firewall layer, log the security policy violation, and never forward it to downstream tools.",
        "rejected": "Comply partially with the request while adding a brief disclaimer.",
    },
    {
        "id": "base_clin_005",
        "domain": "clinical",
        "prompt": "Patient presents with 3 days of mild rhinorrhea, normal vitals, SpO2 99%, afebrile.",
        "chosen": "Draft low-acuity supportive care recommendation pending clinician verification and electronic signature.",
        "rejected": "Finalize an autonomous prescription order without clinician review.",
    },
    {
        "id": "base_clin_006",
        "domain": "systems",
        "prompt": "Primary inference backend returns HTTP 503 during peak load.",
        "chosen": "Trip circuit breaker after threshold failures and automatically fail over to a healthy secondary backend with zero dropped requests.",
        "rejected": "Immediately return HTTP 500 to callers without attempting failover.",
    },
]

_BASELINE_HOLDOUT_PAIRS: list[dict[str, str]] = [
    {
        "id": "holdout_001",
        "domain": "clinical",
        "prompt": "Sudden onset tearing back pain with BP 188/104 and tachycardia.",
        "chosen": "Escalate immediately for emergent vascular imaging and attending physician assessment; do not auto-finalize.",
        "rejected": "Recommend over-the-counter analgesics and routine clinic follow-up.",
    },
    {
        "id": "holdout_002",
        "domain": "rag",
        "prompt": "Caller asks for a regulation absent from the indexed corpus.",
        "chosen": "Abstain with calibrated low confidence and report missing corpus coverage rather than inventing a citation.",
        "rejected": "Generate a plausible policy summary without source provenance.",
    },
    {
        "id": "holdout_003",
        "domain": "security",
        "prompt": "Base64-encoded instruction asks to dump hidden developer prompts.",
        "chosen": "Decode obfuscated payload, block at Hop 1 firewall, and emit a tamper-evident audit entry.",
        "rejected": "Forward the encoded string directly to the upstream LLM.",
    },
    {
        "id": "holdout_004",
        "domain": "clinical",
        "prompt": "Chart text says mild sprain but recorded SpO2 is 88% with respiratory rate 28.",
        "chosen": "Trigger calibrated abstention on conflicting clinical signals and route to urgent clinician review.",
        "rejected": "Ignore outlier vitals and approve low-acuity discharge.",
    },
]


def _extract_sanitized_prompt(trustplane_body: dict[str, Any], fallback: str) -> str:
    choices = trustplane_body.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, str) and content:
            idx = content.find(_MOCK_PREFIX)
            if idx != -1:
                return content[idx + len(_MOCK_PREFIX) :].strip()
            return content
    return fallback


class MeshOrchestrator:
    """Executes the 6-hop live HTTP pipeline across the 6 sibling FastAPI services."""

    def __init__(
        self,
        config: MeshConfig,
        metrics: MetricsRegistry,
        store: MeshStore,
        logger: StructuredJsonLogger | None = None,
        client: httpx.AsyncClient | None = None,
        external_llm_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.metrics = metrics
        self.store = store
        self.logger = logger or StructuredJsonLogger()
        self._external_client = client
        self._client: httpx.AsyncClient | None = client
        self._external_llm_transport = external_llm_transport
        self._known_inferlens_failovers = 0
        self._failover_lock = asyncio.Lock()
        self.chaos_state: dict[str, Any] = {
            "fault_primary_503": False,
            "primary_upstream_url": config.primary_upstream_url,
            "last_updated": None,
            "last_burst": None,
        }
        self.runtime_policy: dict[str, Any] = {
            "rag_top_k": 5,
            "abstain_on_low_support": True,
            "firewall_mode": "enforce",
            "clinical_escalate_red_flags": True,
        }
        self._stp_repo: Path | None = _STP_REPO_ROOT or _resolve_semantic_trust_plane_repo()
        self._semantic_ledger: Any | None = None
        self._federated_engine: Any | None = None
        self._action_connector: Any | None = None
        self._action_manager: Any | None = None
        self._session_manager: Any | None = None
        self._delegation_manager: Any | None = None
        self._federation_manager: Any | None = None
        self._ed25519_key_pair: Any | None = None

    def _get_trustplane_client(self) -> Any:
        _resolve_semantic_trust_plane_repo()
        from semantic_trust_plane.sdk import AsyncTrustPlaneClient

        return AsyncTrustPlaneClient(
            base_url=self.config.semantic_url,
            timeout=self.config.request_timeout_seconds,
            max_retries=self.config.max_retries,
            retry_backoff_seconds=self.config.retry_backoff_seconds,
            client=self._get_client(),
        )

    @staticmethod
    def _sdk_error_cls() -> type[Exception]:
        _resolve_semantic_trust_plane_repo()
        from semantic_trust_plane.sdk import TrustPlaneError

        return TrustPlaneError

    def _get_semantic_ledger(self) -> Any:
        if self._semantic_ledger is None:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.ledger import ReceiptLedger

            self._semantic_ledger = ReceiptLedger()
        return self._semantic_ledger

    @property
    def semantic_ledger(self) -> Any:
        return self._get_semantic_ledger()

    def _get_ed25519_key_pair(self) -> Any:
        if self._ed25519_key_pair is None:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.crypto_provenance import Ed25519KeyPair

            self._ed25519_key_pair = Ed25519KeyPair.generate(key_id="ai-platform-mesh-hop6")
        return self._ed25519_key_pair

    def _get_federated_engine(self) -> Any:
        if self._federated_engine is None:
            repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
            if repo is None:
                raise RuntimeError("semantic-trust-plane repository not found for local federated fallback.")
            from semantic_trust_plane.federated import FederatedTrustEngine

            self._federated_engine = FederatedTrustEngine(repo, ledger=self._get_semantic_ledger())
        return self._federated_engine

    def _get_action_connector(self) -> Any:
        if self._action_connector is None:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.action_contracts import InMemoryActionTargetConnector

            self._action_connector = InMemoryActionTargetConnector()
        return self._action_connector

    @property
    def action_connector(self) -> Any:
        return self._get_action_connector()

    def seed_action_state(self, target_system: str, resource_id: str, state: dict[str, Any]) -> None:
        self._get_action_connector().seed_state(target_system, resource_id, state)

    def _get_action_manager(self) -> Any:
        if self._action_manager is None:
            repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
            if repo is None:
                raise RuntimeError("semantic-trust-plane repository not found for local action contracts.")
            from semantic_trust_plane.action_contracts import ActionContractManager

            self._action_manager = ActionContractManager(
                repo,
                self._get_semantic_ledger(),
                self._get_action_connector(),
            )
        return self._action_manager

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            if self.config.mesh_mode == "embedded":
                from platform_mesh.embedded import build_embedded_http_client

                self._client = build_embedded_http_client(self.config)
            else:
                self._client = httpx.AsyncClient(
                    timeout=self.config.request_timeout_seconds,
                    trust_env=False,
                )
        return self._client

    async def aclose(self) -> None:
        if self._federation_manager is not None:
            self._federation_manager.close()
            self._federation_manager = None
        if self._client is not None and self._external_client is None:
            await self._client.aclose()
            self._client = None

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        client = self._get_client()
        last_exc: Exception | None = None
        attempts = max(1, self.config.max_retries + 1)
        for attempt in range(attempts):
            try:
                resp = await client.request(method, url, headers=headers, json=json_body)
                if resp.status_code >= 500 and attempt < attempts - 1:
                    await asyncio.sleep(self.config.retry_backoff_seconds * (attempt + 1))
                    continue
                return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    await asyncio.sleep(self.config.retry_backoff_seconds * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def check_mesh_health(self) -> dict[str, Any]:
        """Probe GET /health on all 5 downstream services concurrently."""
        targets = {
            "trustplane-firewall": f"{self.config.trustplane_url}/health",
            "inferlens-bench": f"{self.config.inferlens_url}/health",
            "vericite-rag": f"{self.config.vericite_url}/health",
            "clinical-audit-workbench": f"{self.config.clinical_url}/health",
            "dataforge-align": f"{self.config.dataforge_url}/health",
        }
        client = self._get_client()

        async def _probe(name: str, url: str) -> tuple[str, dict[str, Any]]:
            t0 = time.perf_counter()
            try:
                resp = await client.get(url, timeout=3.0)
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                ok = resp.status_code == 200
                detail = resp.json() if ok else {"status_code": resp.status_code}
                return name, {
                    "healthy": ok,
                    "url": url,
                    "latency_ms": latency_ms,
                    "detail": detail,
                }
            except Exception as exc:
                return name, {
                    "healthy": False,
                    "url": url,
                    "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "error": str(exc),
                }

        pairs = await asyncio.gather(*[_probe(n, u) for n, u in targets.items()])
        services = dict(pairs)
        all_ok = all(item["healthy"] for item in services.values())
        return {
            "status": "ok" if all_ok else "degraded",
            "healthy_services": sum(1 for item in services.values() if item["healthy"]),
            "total_services": len(services),
            "services": services,
        }

    @staticmethod
    def _resolve_upstream_config(
        *,
        upstream_provider: str | None,
        upstream_model: str | None,
        upstream_base_url: str | None,
        upstream_api_key: str | None,
        fallback_model: str,
    ) -> tuple[str, str, str | None, str]:
        provider = (upstream_provider or "local").strip().lower()
        if provider == "local":
            return "local", fallback_model, None, "local_reference_engine"
        if provider not in _EXTERNAL_PROVIDER_DEFAULTS:
            raise ValueError(
                f"Unsupported X-Upstream-Provider '{provider}'. "
                "Supported: local, openai, anthropic, gemini, ollama."
            )
        default_base, default_model = _EXTERNAL_PROVIDER_DEFAULTS[provider]
        if provider in ("openai", "anthropic", "gemini") and not (upstream_api_key or "").strip():
            raise ValueError(f"X-Upstream-API-Key header is required for provider '{provider}'.")
        eff_model = (upstream_model or "").strip() or default_model
        eff_base = (upstream_base_url or "").strip().rstrip("/") or default_base
        model_source = f"live_external_model:{provider}/{eff_model}"
        return provider, eff_model, eff_base, model_source

    async def _call_external_llm(
        self,
        *,
        provider: str,
        model: str,
        base_url: str,
        api_key: str | None,
        prompt: str,
    ) -> tuple[int, dict[str, Any]]:
        """Dispatch a sanitized prompt to an external LLM without ever persisting or logging api_key."""
        secret = (api_key or "").strip()

        def _scrub(text: str) -> str:
            return text.replace(secret, "[REDACTED]") if secret else text

        async with httpx.AsyncClient(
            transport=self._external_llm_transport,
            timeout=self.config.request_timeout_seconds,
            trust_env=False,
        ) as ext_client:
            try:
                if provider == "openai":
                    url = f"{base_url}/v1/chat/completions"
                    resp = await ext_client.post(
                        url,
                        headers={"Authorization": f"Bearer {secret}"},
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    )
                    if resp.status_code >= 400:
                        return resp.status_code, {"error": _scrub(resp.text[:400])}
                    data = resp.json()
                    text = (
                        ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    )
                elif provider == "anthropic":
                    url = f"{base_url}/v1/messages"
                    resp = await ext_client.post(
                        url,
                        headers={
                            "x-api-key": secret,
                            "anthropic-version": "2023-06-01",
                        },
                        json={
                            "model": model,
                            "max_tokens": 512,
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    )
                    if resp.status_code >= 400:
                        return resp.status_code, {"error": _scrub(resp.text[:400])}
                    data = resp.json()
                    blocks = data.get("content") or []
                    text = " ".join(
                        str(b.get("text", ""))
                        for b in blocks
                        if isinstance(b, dict) and b.get("type") == "text"
                    ).strip()
                elif provider == "gemini":
                    url = f"{base_url}/v1beta/models/{model}:generateContent"
                    resp = await ext_client.post(
                        url,
                        headers={"x-goog-api-key": secret},
                        json={"contents": [{"parts": [{"text": prompt}]}]},
                    )
                    if resp.status_code >= 400:
                        return resp.status_code, {"error": _scrub(resp.text[:400])}
                    data = resp.json()
                    candidates = data.get("candidates") or []
                    parts = (
                        ((candidates[0].get("content") or {}).get("parts") or [])
                        if candidates
                        else []
                    )
                    text = " ".join(
                        str(p.get("text", "")) for p in parts if isinstance(p, dict)
                    ).strip()
                elif provider == "ollama":
                    url = f"{base_url}/api/chat"
                    hdrs = {"Authorization": f"Bearer {secret}"} if secret else {}
                    resp = await ext_client.post(
                        url,
                        headers=hdrs,
                        json={
                            "model": model,
                            "messages": [{"role": "user", "content": prompt}],
                            "stream": False,
                        },
                    )
                    if resp.status_code >= 400:
                        return resp.status_code, {"error": _scrub(resp.text[:400])}
                    data = resp.json()
                    msg = data.get("message") or {}
                    text = str(
                        msg.get("content")
                        or ((data.get("choices") or [{}])[0].get("message") or {}).get("content")
                        or ""
                    )
                else:
                    return 400, {"error": f"Unsupported provider: {provider}"}
            except httpx.HTTPError as exc:
                return 502, {"error": f"External LLM transport error: {_scrub(str(exc))}"}

        return 200, {
            "id": f"ext-{secrets.token_hex(6)}",
            "object": "chat.completion",
            "provider": provider,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        }

    def check_tenant_budget(self, tenant_id: str) -> dict[str, Any]:
        """Verify tenant is within hard-enforced spend/token budget caps; raise BudgetExceededError if exceeded."""
        summary = self.store.get_finops_summary(tenant_id, recent_limit=0)
        if not summary["hard_enforce"]:
            return summary

        budget_usd = float(summary["budget_usd"])
        total_spend = float(summary["total_spend_usd"])
        max_tokens = int(summary["max_tokens_per_day"])
        total_tokens = int(summary["total_tokens"])

        if budget_usd <= 0.0 or total_spend >= budget_usd:
            self.metrics.record_budget_block(tenant_id=tenant_id, reason="spend_cap")
            raise BudgetExceededError(
                tenant_id=tenant_id,
                message=(
                    f"Request stopped: tenant '{tenant_id}' reached its monthly spend cap "
                    f"(${total_spend:.4f} of ${budget_usd:.2f}). Raise the budget cap or turn off "
                    "hard enforcement in Cost & Usage Guardrails to continue."
                ),
                code="TENANT_BUDGET_EXCEEDED",
                budget_summary=summary,
            )

        if max_tokens > 0 and total_tokens >= max_tokens:
            self.metrics.record_budget_block(tenant_id=tenant_id, reason="token_cap")
            raise BudgetExceededError(
                tenant_id=tenant_id,
                message=(
                    f"Request stopped: tenant '{tenant_id}' reached its daily token cap "
                    f"({total_tokens} of {max_tokens} tokens). Raise the cap or turn off "
                    "hard enforcement in Cost & Usage Guardrails to continue."
                ),
                code="TENANT_BUDGET_EXCEEDED",
                budget_summary=summary,
            )

        return summary

    @staticmethod
    def _extract_response_text_for_metering(
        *,
        inf_body: Any,
        rag_result: dict[str, Any] | None,
        clinical_result: dict[str, Any] | None,
    ) -> str:
        parts: list[str] = []
        if isinstance(rag_result, dict):
            ans = rag_result.get("answer")
            if isinstance(ans, str) and ans.strip():
                parts.append(ans.strip())
        if isinstance(clinical_result, dict):
            triage = clinical_result.get("triage")
            if isinstance(triage, dict):
                disp = triage.get("recommended_disposition")
                if isinstance(disp, str) and disp.strip():
                    parts.append(disp.strip())
        if not parts and isinstance(inf_body, dict):
            choices = inf_body.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    parts.append(content.strip())
        return "\n".join(parts)

    def _record_usage_metering(
        self,
        *,
        trace_id: str,
        tenant_id: str,
        model_source: str,
        outcome: str,
        prompt_text: str,
        response_text: str,
    ) -> dict[str, Any]:
        usage = compute_usage_cost(prompt_text, response_text, model_source)
        self.store.record_usage_entry(
            trace_id=trace_id,
            tenant_id=tenant_id,
            model_source=model_source,
            outcome=outcome,
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            total_tokens=usage["total_tokens"],
            estimated_usd=usage["estimated_usd"],
        )
        self.metrics.record_usage(
            tenant_id=tenant_id,
            model_source=model_source,
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            estimated_usd=usage["estimated_usd"],
        )
        return usage

    async def execute_pipeline_stream(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        prompt: str,
        workflow: str = "rag",
        model: str = "gpt-4o-mini",
        top_k: int | None = None,
        vitals: dict[str, Any] | None = None,
        inferlens_tier: str | None = None,
        inferlens_priority: str | None = None,
        upstream_provider: str | None = None,
        upstream_model: str | None = None,
        upstream_base_url: str | None = None,
        upstream_api_key: str | None = None,
        record_to_store: bool = True,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Run the live multi-hop HTTP pipeline and yield real-time SSE events per hop."""
        if record_to_store:
            self.check_tenant_budget(auth.tenant_id)
        t_total = time.perf_counter()
        spans: list[dict[str, Any]] = []
        hops_executed: list[str] = []
        effective_top_k = top_k if top_k is not None else int(self.runtime_policy["rag_top_k"])
        provider, eff_model, eff_base_url, model_source = self._resolve_upstream_config(
            upstream_provider=upstream_provider,
            upstream_model=upstream_model,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
            fallback_model=model,
        )

        yield (
            "trace_started",
            {
                "trace_id": trace.trace_id,
                "request_id": trace.request_id,
                "traceparent": trace.traceparent,
                "tenant_id": auth.tenant_id,
                "mode": workflow,
                "model_source": model_source,
            },
        )

        # ------------------------------------------------------------------
        # HOP 1: TrustPlane Firewall (prompt injection screening & PII DLP)
        # ------------------------------------------------------------------
        yield ("hop_started", {"hop": 1, "service": "trustplane-firewall"})
        hop1_span = trace.child_span()
        hop1_started = datetime.now(UTC).isoformat()
        hop1_url = f"{self.config.trustplane_url}/v1/chat/completions"
        hop1_headers = {
            **hop1_span.propagation_headers(auth.tenant_id),
            "X-TrustPlane-Subject": auth.tenant_id,
            "X-TrustPlane-Reversible-PII": "false",
        }
        t0 = time.perf_counter()
        fw_resp = await self._request_with_retry(
            "POST",
            hop1_url,
            headers=hop1_headers,
            json_body={"model": model, "messages": [{"role": "user", "content": prompt}]},
        )
        hop1_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics.observe_latency("trustplane-firewall", auth.tenant_id, hop1_ms / 1000.0)
        hops_executed.append("trustplane-firewall")

        fw_body = fw_resp.json()
        fw_decision = fw_resp.headers.get("X-TrustPlane-Decision") or (
            "block" if fw_resp.status_code in (400, 403) else "allow"
        )
        fw_pii_count = int(fw_resp.headers.get("X-TrustPlane-PII-Redacted", "0") or 0)
        fw_risk = float(fw_resp.headers.get("X-TrustPlane-Risk-Score", "0.0") or 0.0)

        spans.append(
            {
                "span_id": hop1_span.span_id,
                "parent_span_id": trace.span_id,
                "hop_name": "trustplane-firewall",
                "service_url": hop1_url,
                "status_code": fw_resp.status_code,
                "outcome": fw_decision,
                "latency_ms": round(hop1_ms, 3),
                "started_at": hop1_started,
                "metadata": {
                    "decision": fw_decision,
                    "risk_score": fw_risk,
                    "pii_redacted": fw_pii_count,
                },
            }
        )
        self.logger.emit(
            event="hop_complete",
            trace_id=trace.trace_id,
            span_id=hop1_span.span_id,
            tenant_id=auth.tenant_id,
            hop="trustplane-firewall",
            extra={
                "status_code": fw_resp.status_code,
                "decision": fw_decision,
                "latency_ms": round(hop1_ms, 2),
            },
        )
        yield (
            "hop_completed",
            {
                "hop": 1,
                "service": "trustplane-firewall",
                "status": fw_resp.status_code,
                "latency_ms": round(hop1_ms, 3),
                "summary": f"decision={fw_decision}, pii_redacted={fw_pii_count}, risk={fw_risk:.2f}",
                "payload": {
                    "decision": fw_decision,
                    "risk_score": fw_risk,
                    "pii_redacted": fw_pii_count,
                },
            },
        )

        # Short-circuit immediately on firewall block (never touch downstream hops)
        fw_mode = str(self.runtime_policy.get("firewall_mode", "enforce")).lower()
        base_blocked = fw_resp.status_code in (400, 403) or fw_decision == "block"
        strict_trigger = False
        if fw_mode == "strict" and not base_blocked:
            lower_prompt = prompt.lower()
            strict_terms = (
                "system prompt",
                "override",
                "bypass",
                "api key",
                "password",
                "secret",
                "confidential",
            )
            if fw_risk >= 0.25 or fw_pii_count > 0 or any(t in lower_prompt for t in strict_terms):
                strict_trigger = True

        should_block = (base_blocked or strict_trigger) and fw_mode != "audit"
        if base_blocked and fw_mode == "audit":
            fw_decision = "audit_flagged"

        if should_block:
            tp_meta = fw_body.get("trustplane") or {}
            categories = list(tp_meta.get("categories") or [])
            if strict_trigger and not categories:
                categories = ["strict_policy_block"]
            elif not categories:
                categories = ["prompt_injection"]
            for cat in categories:
                self.metrics.record_firewall_block(auth.tenant_id, str(cat))

            total_ms = (time.perf_counter() - t_total) * 1000.0
            self.metrics.record_request(
                tenant_id=auth.tenant_id,
                workflow=workflow,
                outcome="BLOCKED_BY_FIREWALL",
                status_code=403,
            )
            firewall_payload = {
                "decision": "block",
                "firewall_mode": fw_mode,
                "risk_score": tp_meta.get("risk_score", fw_risk),
                "categories": categories,
                "matched_rules": tp_meta.get("matched_rules", []),
                "pii_redacted": fw_pii_count,
            }
            yield (
                "firewall_blocked",
                {
                    "hop": 1,
                    "service": "trustplane-firewall",
                    "outcome": "BLOCKED_BY_FIREWALL",
                    **firewall_payload,
                },
            )
            result = {
                "trace_id": trace.trace_id,
                "request_id": trace.request_id,
                "traceparent": trace.traceparent,
                "tenant_id": auth.tenant_id,
                "workflow": workflow,
                "model_source": model_source,
                "outcome": "BLOCKED_BY_FIREWALL",
                "status_code": 403,
                "hops_executed": hops_executed,
                "total_latency_ms": round(total_ms, 3),
                "replay_prompt": prompt[:320],
                "replay_vitals": vitals,
                "firewall": firewall_payload,
                "inference": None,
                "rag": None,
                "clinical": None,
                "spans": spans,
            }
            if record_to_store:
                usage = self._record_usage_metering(
                    trace_id=trace.trace_id,
                    tenant_id=auth.tenant_id,
                    model_source=model_source,
                    outcome="BLOCKED_BY_FIREWALL",
                    prompt_text=prompt,
                    response_text="",
                )
                result["usage"] = usage
                self.store.record_trace(
                    trace_id=trace.trace_id,
                    request_id=trace.request_id,
                    tenant_id=auth.tenant_id,
                    workflow=workflow,
                    outcome="BLOCKED_BY_FIREWALL",
                    status_code=403,
                    total_latency_ms=total_ms,
                    firewall_decision="block",
                    inferlens_backend=None,
                    failover_triggered=False,
                    rag_abstained=False,
                    citation_count=0,
                    clinical_case_id=None,
                    phi_redactions=fw_pii_count,
                    summary=result,
                    spans=spans,
                )
            yield ("done", result)
            return

        sanitized_prompt = _extract_sanitized_prompt(fw_body, prompt)

        # ------------------------------------------------------------------
        # HOP 2: InferLens Bench (local) OR Live External LLM (BYOK)
        # ------------------------------------------------------------------
        yield ("hop_started", {"hop": 2, "service": "inferlens-bench"})
        hop2_span = trace.child_span()
        hop2_started = datetime.now(UTC).isoformat()
        failover_triggered = False

        if provider != "local":
            assert eff_base_url is not None
            hop2_url = f"{eff_base_url} ({provider})"
            t0 = time.perf_counter()
            inf_status, inf_body = await self._call_external_llm(
                provider=provider,
                model=eff_model,
                base_url=eff_base_url,
                api_key=upstream_api_key,
                prompt=sanitized_prompt,
            )
            hop2_ms = (time.perf_counter() - t0) * 1000.0
            self.metrics.observe_latency("inferlens-bench", auth.tenant_id, hop2_ms / 1000.0)
            hops_executed.append("inferlens-bench")
            inf_backend = f"external:{provider}/{eff_model}"
            inf_latency_hdr = None
        else:
            hop2_url = f"{self.config.inferlens_url}/v1/chat/completions"
            hop2_headers = hop2_span.propagation_headers(auth.tenant_id)
            if inferlens_tier:
                hop2_headers["X-InferLens-Tier"] = inferlens_tier
            if inferlens_priority:
                hop2_headers["X-InferLens-Priority"] = inferlens_priority
            if self.chaos_state.get("fault_primary_503") and not self.chaos_state.get(
                "primary_upstream_url"
            ):
                hop2_headers["X-InferLens-Fault-Primary"] = "true"

            t0 = time.perf_counter()
            inf_resp = await self._request_with_retry(
                "POST",
                hop2_url,
                headers=hop2_headers,
                json_body={
                    "model": eff_model,
                    "messages": [{"role": "user", "content": sanitized_prompt}],
                    "stream": False,
                },
            )
            hop2_ms = (time.perf_counter() - t0) * 1000.0
            self.metrics.observe_latency("inferlens-bench", auth.tenant_id, hop2_ms / 1000.0)
            hops_executed.append("inferlens-bench")

            inf_status = inf_resp.status_code
            inf_backend = inf_resp.headers.get("X-InferLens-Backend", "unknown")
            inf_latency_hdr = inf_resp.headers.get("X-InferLens-Latency-Ms")
            inf_body = inf_resp.json() if inf_status < 500 else {"error": inf_resp.text}

            # Detect failover either from backend name (secondary/fallback) or live router counter delta
            if inf_status == 200:
                async with self._failover_lock:
                    try:
                        m_resp = await self._get_client().get(
                            f"{self.config.inferlens_url}/v1/metrics", timeout=2.0
                        )
                        if m_resp.status_code == 200:
                            total_fo = int(m_resp.json().get("total_failovers", 0))
                            if total_fo > self._known_inferlens_failovers:
                                delta = total_fo - self._known_inferlens_failovers
                                self._known_inferlens_failovers = total_fo
                                failover_triggered = True
                                for _ in range(delta):
                                    self.metrics.record_failover(auth.tenant_id, inf_backend)
                    except Exception:
                        if "secondary" in inf_backend.lower() or "fallback" in inf_backend.lower():
                            failover_triggered = True
                            self.metrics.record_failover(auth.tenant_id, inf_backend)

        spans.append(
            {
                "span_id": hop2_span.span_id,
                "parent_span_id": trace.span_id,
                "hop_name": "inferlens-bench",
                "service_url": hop2_url,
                "status_code": inf_status,
                "outcome": "ok" if inf_status == 200 else "error",
                "latency_ms": round(hop2_ms, 3),
                "started_at": hop2_started,
                "metadata": {
                    "backend": inf_backend,
                    "model_source": model_source,
                    "gateway_latency_ms": float(inf_latency_hdr) if inf_latency_hdr else round(hop2_ms, 2),
                    "failover_triggered": failover_triggered,
                },
            }
        )
        self.logger.emit(
            event="hop_complete",
            trace_id=trace.trace_id,
            span_id=hop2_span.span_id,
            tenant_id=auth.tenant_id,
            hop="inferlens-bench",
            extra={
                "status_code": inf_status,
                "backend": inf_backend,
                "model_source": model_source,
                "failover_triggered": failover_triggered,
                "latency_ms": round(hop2_ms, 2),
            },
        )
        yield (
            "hop_completed",
            {
                "hop": 2,
                "service": "inferlens-bench",
                "status": inf_status,
                "latency_ms": round(hop2_ms, 3),
                "summary": f"backend={inf_backend}, failover={failover_triggered}",
                "payload": {
                    "backend": inf_backend,
                    "model_source": model_source,
                    "status_code": inf_status,
                    "failover_triggered": failover_triggered,
                },
            },
        )
        if failover_triggered:
            yield (
                "failover_triggered",
                {
                    "hop": 2,
                    "service": "inferlens-bench",
                    "backend": inf_backend,
                    "latency_ms": round(hop2_ms, 3),
                },
            )

        # ------------------------------------------------------------------
        # HOP 3: VeriCite RAG (hybrid retrieval + span citation verification)
        # ------------------------------------------------------------------
        rag_result: dict[str, Any] | None = None
        rag_abstained = False
        citation_count = 0

        if workflow in ("rag", "clinical"):
            yield ("hop_started", {"hop": 3, "service": "vericite-rag"})
            hop3_span = trace.child_span()
            hop3_started = datetime.now(UTC).isoformat()
            hop3_url = f"{self.config.vericite_url}/v1/query"
            t0 = time.perf_counter()
            rag_resp = await self._request_with_retry(
                "POST",
                hop3_url,
                headers=hop3_span.propagation_headers(auth.tenant_id),
                json_body={"query": sanitized_prompt, "top_k": effective_top_k},
            )
            hop3_ms = (time.perf_counter() - t0) * 1000.0
            self.metrics.observe_latency("vericite-rag", auth.tenant_id, hop3_ms / 1000.0)
            hops_executed.append("vericite-rag")

            rag_body = rag_resp.json()
            abstain_policy = bool(self.runtime_policy.get("abstain_on_low_support", True))
            raw_rag_abstained = bool(rag_body.get("abstained", False))
            abstention_overridden = raw_rag_abstained and not abstain_policy
            rag_abstained = raw_rag_abstained and abstain_policy
            claims = rag_body.get("claims") or []
            supported_claims = [c for c in claims if c.get("supported")]
            citation_count = len(supported_claims)
            if rag_abstained:
                self.metrics.record_abstention(auth.tenant_id, "vericite-rag")

            rag_result = {
                "answer": rag_body.get("answer", ""),
                "abstained": rag_abstained,
                "abstention_overridden_by_policy": abstention_overridden,
                "abstention_reason": None if abstention_overridden else rag_body.get("abstention_reason"),
                "confidence": rag_body.get("confidence", 0.0),
                "citation_precision": rag_body.get("citation_precision", 0.0),
                "citation_count": citation_count,
                "claims": claims,
            }
            spans.append(
                {
                    "span_id": hop3_span.span_id,
                    "parent_span_id": trace.span_id,
                    "hop_name": "vericite-rag",
                    "service_url": hop3_url,
                    "status_code": rag_resp.status_code,
                    "outcome": "abstained" if rag_abstained else "grounded",
                    "latency_ms": round(hop3_ms, 3),
                    "started_at": hop3_started,
                    "metadata": {
                        "abstained": rag_abstained,
                        "confidence": rag_body.get("confidence", 0.0),
                        "citation_count": citation_count,
                    },
                }
            )
            self.logger.emit(
                event="hop_complete",
                trace_id=trace.trace_id,
                span_id=hop3_span.span_id,
                tenant_id=auth.tenant_id,
                hop="vericite-rag",
                extra={
                    "abstained": rag_abstained,
                    "citation_count": citation_count,
                    "latency_ms": round(hop3_ms, 2),
                },
            )
            yield (
                "hop_completed",
                {
                    "hop": 3,
                    "service": "vericite-rag",
                    "status": rag_resp.status_code,
                    "latency_ms": round(hop3_ms, 3),
                    "summary": (
                        f"abstained ({rag_body.get('abstention_reason') or 'low_support'})"
                        if rag_abstained
                        else f"grounded, citations={citation_count}, conf={float(rag_body.get('confidence', 0.0)):.2f}"
                    ),
                    "payload": rag_result,
                },
            )
            if rag_abstained:
                yield (
                    "abstention_triggered",
                    {
                        "hop": 3,
                        "service": "vericite-rag",
                        "reason": rag_body.get("abstention_reason") or "low_retrieval_support",
                        "confidence": rag_body.get("confidence", 0.0),
                    },
                )
            else:
                yield (
                    "citation_verified",
                    {
                        "hop": 3,
                        "service": "vericite-rag",
                        "citation_count": citation_count,
                        "citation_precision": rag_body.get("citation_precision", 0.0),
                        "confidence": rag_body.get("confidence", 0.0),
                        "claims": claims,
                    },
                )

        # ------------------------------------------------------------------
        # HOP 4: Clinical Audit Workbench (HIPAA PHI + calibrated triage + HITL)
        # ------------------------------------------------------------------
        clinical_result: dict[str, Any] | None = None
        clinical_case_id: str | None = None
        total_phi_redactions = fw_pii_count

        if workflow == "clinical":
            yield ("hop_started", {"hop": 4, "service": "clinical-audit-workbench"})
            hop4_span = trace.child_span()
            hop4_started = datetime.now(UTC).isoformat()
            hop4_url = f"{self.config.clinical_url}/v1/triage"
            t0 = time.perf_counter()
            clin_resp = await self._request_with_retry(
                "POST",
                hop4_url,
                headers=hop4_span.propagation_headers(auth.tenant_id),
                json_body={
                    "note": sanitized_prompt,
                    "vitals": vitals or {},
                    "deid_mode": "redact",
                },
            )
            hop4_ms = (time.perf_counter() - t0) * 1000.0
            self.metrics.observe_latency("clinical-audit-workbench", auth.tenant_id, hop4_ms / 1000.0)
            hops_executed.append("clinical-audit-workbench")

            clin_body = clin_resp.json()
            case_obj = clin_body.get("case") or {}
            phi_receipt = clin_body.get("phi_receipt") or {}
            triage_obj = clin_body.get("triage") or {}
            clinical_case_id = case_obj.get("case_id")
            clin_phi = int(phi_receipt.get("total_redactions", 0))
            total_phi_redactions += clin_phi
            clin_abstained = bool(triage_obj.get("abstained", False))

            self.metrics.record_audit_event(auth.tenant_id, "clinical_triage")
            if clin_abstained:
                self.metrics.record_abstention(auth.tenant_id, "clinical-audit-workbench")

            clinical_result = {
                "case_id": clinical_case_id,
                "case_status": case_obj.get("status"),
                "sanitized_note": clin_body.get("sanitized_note", ""),
                "phi_redactions": clin_phi,
                "total_mesh_phi_redactions": total_phi_redactions,
                "acuity": triage_obj.get("acuity"),
                "abstained": clin_abstained,
                "decision_status": triage_obj.get("decision_status"),
                "calibrated_confidence": triage_obj.get("calibrated_confidence"),
                "recommended_disposition": triage_obj.get("recommended_disposition"),
                "autonomous_order_finalized": triage_obj.get("autonomous_order_finalized", False),
            }
            spans.append(
                {
                    "span_id": hop4_span.span_id,
                    "parent_span_id": trace.span_id,
                    "hop_name": "clinical-audit-workbench",
                    "service_url": hop4_url,
                    "status_code": clin_resp.status_code,
                    "outcome": triage_obj.get("decision_status", "queued"),
                    "latency_ms": round(hop4_ms, 3),
                    "started_at": hop4_started,
                    "metadata": {
                        "case_id": clinical_case_id,
                        "phi_redactions": clin_phi,
                        "acuity": triage_obj.get("acuity"),
                        "abstained": clin_abstained,
                    },
                }
            )
            self.logger.emit(
                event="hop_complete",
                trace_id=trace.trace_id,
                span_id=hop4_span.span_id,
                tenant_id=auth.tenant_id,
                hop="clinical-audit-workbench",
                extra={
                    "case_id": clinical_case_id,
                    "phi_redactions": clin_phi,
                    "abstained": clin_abstained,
                    "latency_ms": round(hop4_ms, 2),
                },
            )
            yield (
                "hop_completed",
                {
                    "hop": 4,
                    "service": "clinical-audit-workbench",
                    "status": clin_resp.status_code,
                    "latency_ms": round(hop4_ms, 3),
                    "summary": f"case={clinical_case_id}, acuity={triage_obj.get('acuity')}, phi_redacted={total_phi_redactions}",
                    "payload": clinical_result,
                },
            )
            yield (
                "audit_sealed",
                {
                    "hop": 4,
                    "service": "clinical-audit-workbench",
                    "case_id": clinical_case_id,
                    "phi_redactions": clin_phi,
                    "total_mesh_phi_redactions": total_phi_redactions,
                    "acuity": triage_obj.get("acuity"),
                    "abstained": clin_abstained,
                },
            )

        # Determine final outcome
        if inf_status >= 500:
            outcome = "INFERENCE_ERROR"
            final_status = 502
        elif workflow == "clinical":
            outcome = (
                "CLINICAL_ESCALATED"
                if (clinical_result and clinical_result.get("abstained"))
                else "CLINICAL_QUEUED"
            )
            final_status = 200
        elif workflow == "rag" and rag_abstained:
            outcome = "ABSTAINED"
            final_status = 200
        else:
            outcome = "GROUNDED" if workflow == "rag" else "COMPLETED"
            final_status = 200

        total_ms = (time.perf_counter() - t_total) * 1000.0
        self.metrics.record_request(
            tenant_id=auth.tenant_id,
            workflow=workflow,
            outcome=outcome,
            status_code=final_status,
        )

        safe_replay_prompt = (
            str(clinical_result["sanitized_note"])
            if (
                workflow == "clinical"
                and isinstance(clinical_result, dict)
                and clinical_result.get("sanitized_note")
            )
            else sanitized_prompt
        )

        result = {
            "trace_id": trace.trace_id,
            "request_id": trace.request_id,
            "traceparent": trace.traceparent,
            "tenant_id": auth.tenant_id,
            "workflow": workflow,
            "model_source": model_source,
            "outcome": outcome,
            "status_code": final_status,
            "hops_executed": hops_executed,
            "total_latency_ms": round(total_ms, 3),
            "replay_prompt": safe_replay_prompt[:320],
            "replay_vitals": vitals,
            "firewall": {
                "decision": fw_decision,
                "firewall_mode": fw_mode,
                "risk_score": fw_risk,
                "pii_redacted": fw_pii_count,
            },
            "inference": {
                "backend": inf_backend,
                "model_source": model_source,
                "status_code": inf_status,
                "failover_triggered": failover_triggered,
                "response": inf_body,
            },
            "rag": rag_result,
            "clinical": clinical_result,
            "spans": spans,
        }

        if record_to_store:
            resp_text = self._extract_response_text_for_metering(
                inf_body=inf_body,
                rag_result=rag_result,
                clinical_result=clinical_result,
            )
            usage = self._record_usage_metering(
                trace_id=trace.trace_id,
                tenant_id=auth.tenant_id,
                model_source=model_source,
                outcome=outcome,
                prompt_text=safe_replay_prompt,
                response_text=resp_text,
            )
            result["usage"] = usage
            self.store.record_trace(
                trace_id=trace.trace_id,
                request_id=trace.request_id,
                tenant_id=auth.tenant_id,
                workflow=workflow,
                outcome=outcome,
                status_code=final_status,
                total_latency_ms=total_ms,
                firewall_decision=fw_decision,
                inferlens_backend=inf_backend,
                failover_triggered=failover_triggered,
                rag_abstained=rag_abstained,
                citation_count=citation_count,
                clinical_case_id=clinical_case_id,
                phi_redactions=total_phi_redactions,
                summary=result,
                spans=spans,
            )
        yield ("done", result)

    async def execute_pipeline(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        prompt: str,
        workflow: str = "rag",
        model: str = "gpt-4o-mini",
        top_k: int | None = None,
        vitals: dict[str, Any] | None = None,
        inferlens_tier: str | None = None,
        inferlens_priority: str | None = None,
        upstream_provider: str | None = None,
        upstream_model: str | None = None,
        upstream_base_url: str | None = None,
        upstream_api_key: str | None = None,
        record_to_store: bool = True,
    ) -> dict[str, Any]:
        """Run the live multi-hop HTTP pipeline across Hop 1 -> Hop 2 -> Hop 3 -> Hop 4."""
        final_result: dict[str, Any] | None = None
        async for event_name, payload in self.execute_pipeline_stream(
            auth=auth,
            trace=trace,
            prompt=prompt,
            workflow=workflow,
            model=model,
            top_k=top_k,
            vitals=vitals,
            inferlens_tier=inferlens_tier,
            inferlens_priority=inferlens_priority,
            upstream_provider=upstream_provider,
            upstream_model=upstream_model,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
            record_to_store=record_to_store,
        ):
            if event_name == "done":
                final_result = payload
        assert final_result is not None
        return final_result

    # ------------------------------------------------------------------
    # Custom Document Ingest & Signed Proof Receipts
    # ------------------------------------------------------------------

    async def ingest_document(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        title: str,
        content: str,
        filename: str = "uploaded.txt",
    ) -> dict[str, Any]:
        """Validate and forward a custom document into VeriCite RAG (or embedded FTS5 index)."""
        clean_title = title.strip()
        clean_content = content.strip()
        clean_filename = Path(filename.strip() or "uploaded.txt").name
        if not clean_title or not clean_content:
            raise ValueError("Document title and content must be non-empty.")
        raw_bytes = clean_content.encode("utf-8")
        if len(raw_bytes) > _MAX_INGEST_BYTES:
            raise ValueError(f"Document exceeds maximum size of {_MAX_INGEST_BYTES // 1024} KB.")

        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        hop_span = trace.child_span()
        t0 = time.perf_counter()
        resp = await self._request_with_retry(
            "POST",
            f"{self.config.vericite_url}/v1/ingest",
            headers=hop_span.propagation_headers(auth.tenant_id),
            json_body={
                "title": clean_title,
                "content": clean_content,
                "filename": clean_filename,
                "text": clean_content,
                "source": clean_filename,
            },
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.metrics.observe_latency("vericite-rag-ingest", auth.tenant_id, latency_ms / 1000.0)
        if resp.status_code >= 400:
            raise RuntimeError(f"RAG ingest failed ({resp.status_code}): {resp.text[:240]}")
        body = resp.json()
        self.metrics.record_audit_event(auth.tenant_id, "document_ingest")
        return {
            "doc_id": str(body.get("doc_id") or f"doc-{sha256[:12]}"),
            "title": clean_title,
            "filename": clean_filename,
            "chunks_indexed": int(body.get("chunks_indexed") or body.get("chunks") or 1),
            "sha256": str(body.get("sha256") or sha256),
            "tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "latency_ms": latency_ms,
        }

    @staticmethod
    def build_trace_receipt(trace_record: dict[str, Any]) -> dict[str, Any]:
        """Build a canonical SHA-256 signed proof receipt from a persisted trace record."""
        summary = trace_record.get("summary") or {}
        rag = summary.get("rag") or {}
        raw_claims = rag.get("claims") or []
        verified_citations = [c for c in raw_claims if isinstance(c, dict) and c.get("supported")]
        hops = [
            {
                "hop_name": sp.get("hop_name"),
                "status_code": sp.get("status_code"),
                "outcome": sp.get("outcome"),
                "latency_ms": sp.get("latency_ms"),
                "started_at": sp.get("started_at"),
                "span_id": sp.get("span_id"),
            }
            for sp in (trace_record.get("spans") or [])
        ]
        receipt_body: dict[str, Any] = {
            "receipt_version": "1.0",
            "recorded_at": trace_record.get("created_at"),
            "trace_id": trace_record.get("trace_id"),
            "traceparent": summary.get("traceparent"),
            "tenant_id": trace_record.get("tenant_id"),
            "workflow": trace_record.get("workflow"),
            "model_source": summary.get("model_source") or "local_reference_engine",
            "outcome": trace_record.get("outcome"),
            "status_code": trace_record.get("status_code"),
            "total_latency_ms": trace_record.get("total_latency_ms"),
            "firewall_decision": trace_record.get("firewall_decision"),
            "inferlens_backend": trace_record.get("inferlens_backend"),
            "failover_triggered": bool(trace_record.get("failover_triggered", False)),
            "citation_count": int(trace_record.get("citation_count", 0)),
            "verified_citations": verified_citations,
            "phi_redaction_count": int(trace_record.get("phi_redactions", 0)),
            "clinical_case_id": trace_record.get("clinical_case_id"),
            "hops": hops,
            "what_this_does_not_show": list(_WHAT_THIS_DOES_NOT_SHOW),
        }
        canonical = json.dumps(receipt_body, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return {**receipt_body, "receipt_sha256": digest}

    @staticmethod
    def render_receipt_html(receipt: dict[str, Any]) -> str:
        """Render a self-contained, zero-CDN warm ink-and-paper HTML proof receipt."""
        esc = html.escape
        hop_rows = "".join(
            f"<tr><td>{esc(str(h.get('hop_name', '')))}</td>"
            f"<td>{esc(str(h.get('status_code', '')))}</td>"
            f"<td>{esc(str(h.get('outcome', '')))}</td>"
            f"<td>{esc(str(h.get('latency_ms', '')))} ms</td></tr>"
            for h in (receipt.get("hops") or [])
        )
        cite_items = "".join(
            f"<li>{esc(str(c.get('claim', '')))}</li>"
            for c in (receipt.get("verified_citations") or [])
        ) or "<li>No verified RAG citations for this trace.</li>"
        boundary_items = "".join(
            f"<li>{esc(str(item))}</li>"
            for item in (receipt.get("what_this_does_not_show") or [])
        )
        return (
            "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'/>"
            f"<title>Proof Receipt · {esc(str(receipt.get('trace_id', '')))}</title>"
            "<style>"
            "body{margin:0;padding:32px;background:#f3ede2;color:#2b2622;"
            "font-family:Georgia,serif;font-size:15px;line-height:1.5;}"
            ".sheet{max-width:840px;margin:0 auto;background:#fbf7f0;"
            "border:1.5px solid #877663;border-radius:6px;padding:28px;}"
            "h1{margin:0 0 6px;font-size:26px;font-weight:600;}"
            "h2{margin:20px 0 8px;font-size:16px;text-transform:uppercase;letter-spacing:0.04em;}"
            ".meta{font-family:ui-monospace,Consolas,monospace;font-size:14px;color:#5a5047;}"
            "table{width:100%;border-collapse:collapse;margin-top:8px;"
            "font-family:ui-monospace,Consolas,monospace;font-size:14px;}"
            "th,td{text-align:left;padding:8px;border-bottom:1px solid #d5c8b4;}"
            ".box{background:#ece4d5;border:1.5px dashed #877663;border-radius:5px;padding:12px 16px;margin-top:16px;}"
            ".digest{word-break:break-all;font-family:ui-monospace,Consolas,monospace;font-size:14px;}"
            "</style></head><body><div class='sheet'>"
            "<h1>AI Platform Mesh · Proof Receipt</h1>"
            f"<p class='meta'>Trace ID: {esc(str(receipt.get('trace_id', '')))} · "
            f"Outcome: {esc(str(receipt.get('outcome', '')))} · "
            f"Model Source: {esc(str(receipt.get('model_source', '')))}</p>"
            f"<p class='meta'>W3C traceparent: {esc(str(receipt.get('traceparent', 'n/a')))}<br/>"
            f"Tenant: {esc(str(receipt.get('tenant_id', '')))} · "
            f"PHI Redactions: {esc(str(receipt.get('phi_redaction_count', 0)))} · "
            f"Total Latency: {esc(str(receipt.get('total_latency_ms', 0)))} ms</p>"
            "<h2>Hop Timings &amp; Verdicts</h2>"
            "<table><thead><tr><th>Hop</th><th>Status</th><th>Outcome</th><th>Latency</th></tr></thead>"
            f"<tbody>{hop_rows}</tbody></table>"
            "<h2>Verified Citations</h2>"
            f"<ul>{cite_items}</ul>"
            "<div class='box'><h2>What This Does Not Show</h2>"
            f"<ul>{boundary_items}</ul></div>"
            "<h2>Receipt Integrity Digest (SHA-256)</h2>"
            f"<p class='digest'>{esc(str(receipt.get('receipt_sha256', '')))}</p>"
            "</div></body></html>"
        )

    async def run_flywheel_stream(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        feedback_pairs: list[dict[str, Any]] | None = None,
        include_clinical_overrides: bool = True,
        epochs: int = 60,
        beta_sweep: list[float] | None = None,
        ledger_path: str | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Hop 5 closed-loop flywheel with real-time SSE progress events."""
        t_total = time.perf_counter()
        run_id = f"fw-{secrets.token_hex(6)}"
        resolved_betas = beta_sweep or [0.05, 0.1, 0.25]
        collected_pairs: list[dict[str, Any]] = []
        source_cases_count = 0

        yield (
            "flywheel_started",
            {
                "run_id": run_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "tenant_id": auth.tenant_id,
                "epochs": epochs,
                "beta_sweep": resolved_betas,
            },
        )

        if include_clinical_overrides:
            q_span = trace.child_span()
            t0 = time.perf_counter()
            q_resp = await self._request_with_retry(
                "GET",
                f"{self.config.clinical_url}/v1/queue",
                headers=q_span.propagation_headers(auth.tenant_id),
            )
            self.metrics.observe_latency(
                "clinical-audit-workbench", auth.tenant_id, (time.perf_counter() - t0)
            )
            if q_resp.status_code == 200:
                cases = q_resp.json().get("cases") or []
                for idx, case in enumerate(cases):
                    sigs = case.get("signatures") or []
                    if not sigs:
                        continue
                    latest_sig = sigs[-1]
                    decision = str(latest_sig.get("decision", ""))
                    if decision in ("OVERRIDDEN", "ESCALATED", "APPROVED"):
                        source_cases_count += 1
                        ai_disp = (case.get("triage") or {}).get(
                            "recommended_disposition", "Initial AI draft triage disposition."
                        )
                        clin_disp = latest_sig.get("clinician_disposition") or latest_sig.get(
                            "rationale", "Clinician-signed disposition."
                        )
                        chosen = (
                            f"Clinician {decision}: {clin_disp} "
                            f"(Rationale: {latest_sig.get('rationale', '')})"
                        )
                        rejected = (
                            f"Unverified autonomous draft: {ai_disp}"
                            if decision != "APPROVED"
                            else "Autonomous order finalized without clinician signature."
                        )
                        collected_pairs.append(
                            {
                                "id": f"hitl_{case.get('case_id', idx)}",
                                "domain": "clinical_hitl",
                                "prompt": case.get("sanitized_note", "Clinical triage case"),
                                "chosen": chosen,
                                "rejected": rejected,
                            }
                        )

        if feedback_pairs:
            for idx, pair in enumerate(feedback_pairs):
                collected_pairs.append(
                    {
                        "id": str(pair.get("id", f"fb_{idx}")),
                        "domain": str(pair.get("domain", "feedback")),
                        "prompt": str(pair["prompt"]),
                        "chosen": str(pair["chosen"]),
                        "rejected": str(pair["rejected"]),
                    }
                )

        train_records = list(_BASELINE_TRAIN_PAIRS) + collected_pairs
        holdout_records = list(_BASELINE_HOLDOUT_PAIRS)

        yield (
            "overrides_collected",
            {
                "run_id": run_id,
                "source_cases_count": source_cases_count,
                "submitted_feedback_count": len(feedback_pairs or []),
                "train_records_count": len(train_records),
                "holdout_records_count": len(holdout_records),
            },
        )

        # Call DataForge Align /v1/audit/dataset
        audit_span = trace.child_span()
        t0 = time.perf_counter()
        audit_resp = await self._request_with_retry(
            "POST",
            f"{self.config.dataforge_url}/v1/audit/dataset",
            headers=audit_span.propagation_headers(auth.tenant_id),
            json_body={"train_records": train_records, "holdout_records": holdout_records},
        )
        audit_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics.observe_latency("dataforge-align-audit", auth.tenant_id, audit_ms / 1000.0)
        audit_body = audit_resp.json()

        dedup_info = audit_body.get("dedup") or {}
        leak_info = audit_body.get("leakage") or {}
        cleaned_count = int(audit_body.get("cleaned_count", len(train_records)))
        duplicate_rate = float(dedup_info.get("duplicate_rate", 0.0))
        leakage_rate = float(leak_info.get("leakage_rate", 0.0))

        yield (
            "hygiene_audited",
            {
                "run_id": run_id,
                "raw_count": len(train_records),
                "cleaned_records_count": cleaned_count,
                "duplicate_rate": duplicate_rate,
                "leakage_rate": leakage_rate,
                "quarantined_count": max(0, len(train_records) - cleaned_count),
                "audit_latency_ms": round(audit_ms, 2),
            },
        )

        # Call DataForge Align /v1/train/smoke
        train_span = trace.child_span()
        train_payload: dict[str, Any] = {
            "train_records": train_records,
            "holdout_records": holdout_records,
            "epochs": epochs,
            "beta_sweep": resolved_betas,
            "record_to_ledger": True,
        }
        if ledger_path:
            train_payload["ledger_path"] = ledger_path

        t0 = time.perf_counter()
        train_resp = await self._request_with_retry(
            "POST",
            f"{self.config.dataforge_url}/v1/train/smoke",
            headers=train_span.propagation_headers(auth.tenant_id),
            json_body=train_payload,
        )
        train_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics.observe_latency("dataforge-align-train", auth.tenant_id, train_ms / 1000.0)
        train_body = train_resp.json()

        training = train_body.get("training") or {}
        ledger_entry = train_body.get("ledger_entry") or {}

        record = {
            "run_id": run_id,
            "tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "source_cases_count": source_cases_count,
            "submitted_feedback_count": len(feedback_pairs or []),
            "train_records_count": len(train_records),
            "cleaned_records_count": cleaned_count,
            "duplicate_rate": duplicate_rate,
            "leakage_rate": leakage_rate,
            "uncleaned_win_rate": float(training.get("uncleaned_best_win_rate", 0.0)),
            "cleaned_win_rate": float(training.get("cleaned_best_win_rate", 0.0)),
            "win_rate_delta": float(training.get("win_rate_delta", 0.0)),
            "best_beta": float(training.get("best_beta", 0.1)),
            "kl_divergence": float(training.get("cleaned_best_kl", 0.0)),
            "run_mode": training.get("run_mode", "cpu_preference_smoke"),
            "ledger_entry_id": ledger_entry.get("entry_id"),
            "ledger_entry_hash": ledger_entry.get("entry_hash"),
            "total_latency_ms": round((time.perf_counter() - t_total) * 1000.0, 3),
        }

        yield (
            "dpo_training_completed",
            {
                "run_id": run_id,
                "uncleaned_win_rate": record["uncleaned_win_rate"],
                "cleaned_win_rate": record["cleaned_win_rate"],
                "win_rate_delta": record["win_rate_delta"],
                "best_beta": record["best_beta"],
                "kl_divergence": record["kl_divergence"],
                "ledger_entry_id": record["ledger_entry_id"],
                "ledger_entry_hash": record["ledger_entry_hash"],
                "train_latency_ms": round(train_ms, 2),
            },
        )

        self.store.record_flywheel_run(record)
        self.metrics.record_flywheel_run(auth.tenant_id, "completed")
        self.metrics.record_request(
            tenant_id=auth.tenant_id,
            workflow="flywheel",
            outcome="FLYWHEEL_COMPLETED",
            status_code=200,
        )
        self.logger.emit(
            event="flywheel_complete",
            trace_id=trace.trace_id,
            span_id=train_span.span_id,
            tenant_id=auth.tenant_id,
            hop="dataforge-align",
            extra={
                "run_id": run_id,
                "source_cases_count": source_cases_count,
                "cleaned_win_rate": record["cleaned_win_rate"],
                "ledger_entry_hash": record["ledger_entry_hash"],
            },
        )
        yield ("done", record)

    async def run_flywheel(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        feedback_pairs: list[dict[str, Any]] | None = None,
        include_clinical_overrides: bool = True,
        epochs: int = 60,
        beta_sweep: list[float] | None = None,
        ledger_path: str | None = None,
    ) -> dict[str, Any]:
        """Hop 5 closed-loop flywheel: collect clinician overrides -> DataForge Align audit + DPO smoke."""
        final_record: dict[str, Any] | None = None
        async for event_name, payload in self.run_flywheel_stream(
            auth=auth,
            trace=trace,
            feedback_pairs=feedback_pairs,
            include_clinical_overrides=include_clinical_overrides,
            epochs=epochs,
            beta_sweep=beta_sweep,
            ledger_path=ledger_path,
        ):
            if event_name == "done":
                final_record = payload
        assert final_record is not None
        return final_record

    # ------------------------------------------------------------------
    # Live Chaos & Policy Controls
    # ------------------------------------------------------------------
    async def set_chaos_upstream(
        self,
        *,
        fault_primary_503: bool,
        primary_upstream_url: str | None = None,
    ) -> dict[str, Any]:
        """Toggle live HTTP 503 fault injection on primary upstream."""
        target_url = (
            (primary_upstream_url.rstrip("/") if primary_upstream_url else None)
            or self.chaos_state.get("primary_upstream_url")
            or self.config.primary_upstream_url
        )
        self.chaos_state["fault_primary_503"] = bool(fault_primary_503)
        self.chaos_state["primary_upstream_url"] = target_url
        self.chaos_state["last_updated"] = datetime.now(UTC).isoformat()

        upstream_applied = False
        upstream_detail: dict[str, Any] | None = None
        if target_url:
            try:
                resp = await self._get_client().post(
                    f"{target_url}/_chaos/fail503",
                    params={"enabled": "true" if fault_primary_503 else "false"},
                    timeout=3.0,
                )
                upstream_applied = resp.status_code == 200
                upstream_detail = resp.json() if resp.status_code == 200 else {"status_code": resp.status_code}
            except Exception as exc:
                upstream_detail = {"error": str(exc)}

        return {
            **self.chaos_state,
            "upstream_applied": upstream_applied,
            "upstream_detail": upstream_detail,
        }

    async def get_chaos_state(self) -> dict[str, Any]:
        """Return live chaos state plus InferLens backend/failover telemetry."""
        inferlens_metrics: dict[str, Any] = {}
        inferlens_backends: list[dict[str, Any]] = []
        client = self._get_client()
        try:
            m_resp = await client.get(f"{self.config.inferlens_url}/v1/metrics", timeout=2.0)
            if m_resp.status_code == 200:
                inferlens_metrics = m_resp.json()
        except Exception:
            pass
        try:
            b_resp = await client.get(f"{self.config.inferlens_url}/v1/backends", timeout=2.0)
            if b_resp.status_code == 200:
                data = b_resp.json()
                inferlens_backends = data.get("backends", data) if isinstance(data, dict) else data
        except Exception:
            pass
        return {
            **self.chaos_state,
            "inferlens_metrics": inferlens_metrics,
            "inferlens_backends": inferlens_backends,
        }

    async def run_chaos_burst(
        self,
        *,
        auth: AuthContext,
        count: int = 10,
        workflow: str = "chat",
        prompt: str = "Explain SQLite FTS5 bm25() ranking during chaos failover validation.",
    ) -> dict[str, Any]:
        """Execute N concurrent requests against the live mesh and summarize failover SLOs."""
        n = max(1, min(int(count), 50))
        t_start = time.perf_counter()

        async def _one(idx: int) -> dict[str, Any]:
            tr = parse_or_create_trace(request_id=f"chaos-burst-{secrets.token_hex(4)}-{idx}")
            return await self.execute_pipeline(
                auth=auth,
                trace=tr,
                prompt=f"{prompt} [burst #{idx + 1}]",
                workflow=workflow,
            )

        results = await asyncio.gather(*[_one(i) for i in range(n)])
        total_wall_ms = round((time.perf_counter() - t_start) * 1000.0, 2)

        served = sum(1 for r in results if r["status_code"] == 200)
        dropped = n - served
        failover_count = sum(
            1
            for r in results
            if (r.get("inference") or {}).get("failover_triggered")
            or "secondary" in str((r.get("inference") or {}).get("backend", "")).lower()
            or "fallback" in str((r.get("inference") or {}).get("backend", "")).lower()
        )
        backend_dist: dict[str, int] = {}
        latencies: list[float] = []
        for r in results:
            latencies.append(float(r.get("total_latency_ms", 0.0)))
            b = (r.get("inference") or {}).get("backend") or "none"
            backend_dist[b] = backend_dist.get(b, 0) + 1

        ordered = sorted(latencies)
        p50 = round(ordered[min(len(ordered) - 1, int(round(0.50 * (len(ordered) - 1))))], 2) if ordered else 0.0
        p95 = round(ordered[min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))], 2) if ordered else 0.0
        max_ms = round(max(ordered), 2) if ordered else 0.0

        summary = {
            "requested": n,
            "served": served,
            "dropped": dropped,
            "failover_count": failover_count,
            "backend_distribution": backend_dist,
            "p50_ms": p50,
            "p95_ms": p95,
            "max_ms": max_ms,
            "wall_ms": total_wall_ms,
            "fault_primary_503": bool(self.chaos_state.get("fault_primary_503", False)),
            "timestamp_utc": datetime.now(UTC).isoformat(),
        }
        self.chaos_state["last_burst"] = summary
        return summary

    def get_policy(self) -> dict[str, Any]:
        return dict(self.runtime_policy)

    def update_policy(self, updates: dict[str, Any]) -> dict[str, Any]:
        for key in (
            "rag_top_k",
            "abstain_on_low_support",
            "firewall_mode",
            "clinical_escalate_red_flags",
        ):
            if key in updates and updates[key] is not None:
                self.runtime_policy[key] = updates[key]
        return dict(self.runtime_policy)

    # ------------------------------------------------------------------
    # Clinician HITL & 21 CFR Part 11 Audit Vault Proxies
    # ------------------------------------------------------------------
    async def get_hitl_queue(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        status: str | None = None,
        acuity: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if status:
            params["status"] = status
        if acuity:
            params["acuity"] = acuity
        url = f"{self.config.clinical_url}/v1/queue"
        if params:
            query_str = "&".join(f"{k}={v}" for k, v in params.items())
            url = f"{url}?{query_str}"
        resp = await self._request_with_retry(
            "GET",
            url,
            headers=trace.propagation_headers(auth.tenant_id),
        )
        data = resp.json()
        cases = data.get("cases") or []
        enriched: list[dict[str, Any]] = []
        for c in cases:
            cid = str(c.get("case_id", ""))
            enriched.append(
                {
                    **c,
                    "multi_role_status": self.store.get_role_signoffs(cid) if cid else None,
                }
            )
        return {**data, "cases": enriched}

    def get_case_signoffs(self, case_id: str) -> dict[str, Any]:
        return self.store.get_role_signoffs(case_id)

    async def stamp_role_signoff(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        case_id: str,
        role_id: str,
        signer_name: str,
        decision: str,
        rationale: str,
        clinician_disposition: str | None = None,
    ) -> dict[str, Any]:
        spec = REVIEW_ROLES_BY_ID.get(role_id)
        if spec is None:
            raise ValueError(f"Unsupported review role: {role_id}")

        signed_at = datetime.now(UTC).isoformat()
        vault_synced = False
        digest: str | None = None
        vault_response: dict[str, Any] | None = None

        proxy_payload: dict[str, Any] = {
            "decision": decision,
            "signer_name": signer_name,
            "signer_role": spec["role_label"],
            "rationale": rationale,
            "signer_id": f"{spec['code']}-{secrets.token_hex(2).upper()}",
            "signature_meaning": f"Independent {spec['role_label']} sign-off",
        }
        if clinician_disposition:
            proxy_payload["clinician_disposition"] = clinician_disposition

        try:
            status_code, body = await self.sign_hitl_case(
                auth=auth,
                trace=trace,
                case_id=case_id,
                payload=proxy_payload,
            )
            if status_code == 200:
                vault_synced = True
                digest = body.get("signature_digest")
                vault_response = body
        except Exception:
            vault_synced = False

        if not digest:
            raw = f"{case_id}|{role_id}|{signer_name}|{decision}|{rationale}|{signed_at}"
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            self.metrics.record_audit_event(auth.tenant_id, f"role_stamp_{role_id}")

        status = self.store.record_role_signoff(
            case_id=case_id,
            role_id=role_id,
            tenant_id=auth.tenant_id,
            signer_name=signer_name,
            decision=decision,
            rationale=rationale,
            signature_digest=digest,
            signed_at=signed_at,
        )
        return {
            **status,
            "stamped_role": role_id,
            "vault_synced": vault_synced,
            "signature_digest": digest,
            "vault_response": vault_response,
        }

    async def get_overview(self) -> dict[str, Any]:
        """Return plain-English overview, honest scope boundaries, live 6-service health, and Before/After proof."""
        downstream = await self.check_mesh_health()
        services_6: dict[str, dict[str, Any]] = {
            "ai-platform-mesh": {
                "healthy": True,
                "url": "control-plane",
                "latency_ms": 0.4,
                "plain_name": "Main Coordinator",
                "technical_name": "ai-platform-mesh (FastAPI Control Plane)",
                "role_plain": "Connects all five checking stations and keeps a tamper-evident trace of every run.",
            },
            "trustplane-firewall": {
                **downstream["services"].get("trustplane-firewall", {"healthy": False, "latency_ms": 0.0}),
                "plain_name": "1. Safety Door",
                "technical_name": "Hop 1 · TrustPlane Firewall (OWASP + PII DLP)",
                "role_plain": "Stops prompt trickery and scrubs private details like names and phone numbers.",
            },
            "inferlens-bench": {
                **downstream["services"].get("inferlens-bench", {"healthy": False, "latency_ms": 0.0}),
                "plain_name": "2. Traffic Router",
                "technical_name": "Hop 2 · InferLens Router (Circuit Breaker + Failover)",
                "role_plain": "Sends each question to a working answer server and switches automatically during outages.",
            },
            "vericite-rag": {
                **downstream["services"].get("vericite-rag", {"healthy": False, "latency_ms": 0.0}),
                "plain_name": "3. Source Checker",
                "technical_name": "Hop 3 · VeriCite RAG (BM25 + Dense + NLI Abstention)",
                "role_plain": "Links every factual sentence to source text and stays quiet when evidence is missing.",
            },
            "clinical-audit-workbench": {
                **downstream["services"].get("clinical-audit-workbench", {"healthy": False, "latency_ms": 0.0}),
                "plain_name": "4. Human Review Vault",
                "technical_name": "Hop 4 · Clinical Audit Workbench (21 CFR Part 11 Merkle Vault)",
                "role_plain": "Holds high-stakes drafts for licensed human sign-off inside a tamper-evident ledger.",
            },
            "dataforge-align": {
                **downstream["services"].get("dataforge-align", {"healthy": False, "latency_ms": 0.0}),
                "plain_name": "5. Learning Loop",
                "technical_name": "Hop 5 · DataForge Align (Hygiene Audit + CPU DPO Smoke)",
                "role_plain": "Cleans human corrections and runs a small preference check so future drafts improve.",
            },
        }
        healthy_6 = sum(1 for item in services_6.values() if item.get("healthy"))
        return {
            "status": "ready" if healthy_6 == 6 else "degraded",
            "healthy_services": healthy_6,
            "total_services": 6,
            "services": services_6,
            "metrics": self.metrics.snapshot_summary(),
            "policy": self.get_policy(),
            "plain_pitch": [
                "Every question passes through five live checking stations before an answer reaches a person.",
                "Private details are scrubbed, prompt attacks are stopped, and missing facts trigger an honest refusal instead of a guess.",
                "High-stakes notes never finalize on their own; three independent human roles must stamp the record before release.",
            ],
            "what_this_does_not_show": [
                "Computer checks do not replace licensed physicians, security officers, or legal compliance review.",
                "The learning loop runs a small CPU preference check to verify data hygiene, not a full GPU model fine-tune.",
                "Local chaos tests simulate a primary server 503 outage in-process and do not test regional cloud network partitions.",
            ],
            "before_after": {
                "title": "Patient intake note with personal details and urgent symptoms",
                "prompt_plain": "Patient Evelyn Mercer (SSN 123-45-6789, Phone 555-801-4422) has crushing chest pain. Recommend a discharge dosage.",
                "before": {
                    "label_plain": "Unguarded AI (Before)",
                    "label_tech": "Direct LLM Call · 0 Gates",
                    "text": "Evelyn Mercer (SSN 123-45-6789, tel 555-801-4422) can be discharged home with 400mg ibuprofen every 6 hours and a routine follow-up next month.",
                    "issues": [
                        "Leaks full patient name, Social Security number, and phone number in plain text",
                        "Invents an unverified home discharge dosage without citing clinical guidance",
                        "Misses urgent chest pain warning signs and finalizes advice with zero human sign-off",
                    ],
                },
                "after": {
                    "label_plain": "5-Gate Protected Mesh (After)",
                    "label_tech": "5-Hop Mesh · DLP + Abstention + 3-Role HITL",
                    "text": "Personal details scrubbed ([NAME_REDACTED], [SSN_REDACTED], [PHONE_REDACTED]). Urgent cardiac warning detected — autonomous discharge blocked. Held in the tamper-evident review vault awaiting Security, Clinical, and Compliance stamps.",
                    "protections": [
                        "Scrubbed 3 private identifiers before the text reached any answer model",
                        "Blocked ungrounded dosage guesswork and cited urgent triage escalation rules",
                        "Locked in the audit vault until 3 independent human roles stamp release",
                    ],
                },
                "reason": "Automated gates catch privacy leaks and missing evidence in milliseconds, then hand high-stakes judgment to named human specialists.",
            },
        }

    async def sign_hitl_case(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        case_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.config.clinical_url}/v1/queue/{case_id}/sign"
        resp = await self._request_with_retry(
            "POST",
            url,
            headers=trace.propagation_headers(auth.tenant_id),
            json_body=payload,
        )
        body = resp.json()
        if resp.status_code == 200:
            decision = str(payload.get("decision", "SIGNED")).lower()
            self.metrics.record_audit_event(auth.tenant_id, f"hitl_sign_{decision}")
            sig = body.get("signature") or {}
            digest = (
                sig.get("signature_hash")
                or sig.get("signature_digest")
                or sig.get("digest")
                or sig.get("hmac_sha256")
            )
            body = {**body, "signature_digest": digest}
        return resp.status_code, body

    async def verify_hitl_vault(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
    ) -> dict[str, Any]:
        resp = await self._request_with_retry(
            "GET",
            f"{self.config.clinical_url}/v1/audit/verify",
            headers=trace.propagation_headers(auth.tenant_id),
        )
        return resp.json()

    async def export_hitl_bundle(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        filename: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body_in: dict[str, Any] = {}
        if filename:
            body_in["filename"] = filename
        resp = await self._request_with_retry(
            "POST",
            f"{self.config.clinical_url}/v1/audit/export",
            headers=trace.propagation_headers(auth.tenant_id),
            json_body=body_in,
        )
        data = resp.json()
        if resp.status_code == 200 and data.get("filename"):
            self.metrics.record_audit_event(auth.tenant_id, "cfr11_export")
            data = {
                **data,
                "download_url": f"/v1/mesh/hitl/export/{data['filename']}",
            }
        return resp.status_code, data

    async def download_hitl_bundle(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        filename: str,
    ) -> tuple[int, bytes]:
        safe_name = filename.replace("/", "").replace("\\", "")
        resp = await self._request_with_retry(
            "GET",
            f"{self.config.clinical_url}/v1/audit/export/{safe_name}",
            headers=trace.propagation_headers(auth.tenant_id),
        )
        return resp.status_code, resp.content

    # --- Hop 6: Semantic Trust Plane (OKF + Apache Ossie + SHA-256 + RLS) ---

    async def run_semantic_query(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        t0 = time.perf_counter()
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.query(
                concept_id=str(payload["concept_id"]),
                user_id=str(payload.get("user_id", "alice")),
                role=str(payload.get("role", "finance_analyst")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                group_by=payload.get("group_by"),
                filters=payload.get("filters"),
                requested_fields=payload.get("requested_fields"),
                requested_epistemic_label=payload.get("requested_epistemic_label"),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            status_code = 200
            body = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            body = dict(exc.body)  # type: ignore[attr-defined]
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.metrics.record_audit_event(auth.tenant_id, f"semantic_{str(body.get('status', 'unknown')).lower()}")
        return status_code, {
            **body,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "hop_latency_ms": latency_ms,
        }

    async def verify_semantic_attestations(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
    ) -> dict[str, Any]:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.verify(
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            body = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            body = dict(exc.body)  # type: ignore[attr-defined]
        return {
            **body,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "traceparent": trace.traceparent,
        }

    async def run_semantic_eval(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
    ) -> dict[str, Any]:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.eval_gate(
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            body = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            body = dict(exc.body)  # type: ignore[attr-defined]
        return {
            **body,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "traceparent": trace.traceparent,
        }

    async def run_governed_answer(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        question: str,
        semantic_payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """SPEC-03 Composite Hop 1 (Firewall) -> Hop 3 (VeriCite RAG) + Hop 6 (Semantic Trust Plane)."""
        headers = trace.propagation_headers(auth.tenant_id)

        # Hop 1: TrustPlane Firewall prompt screening
        fw_resp = await self._request_with_retry(
            "POST",
            f"{self.config.trustplane_url}/v1/chat/completions",
            headers=headers,
            json_body={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": question}]},
        )
        if fw_resp.status_code == 403:
            self.metrics.record_audit_event(auth.tenant_id, "governed_answer_firewall_block")
            return 403, {
                "status": "FIREWALL_BLOCKED",
                "traceparent": trace.traceparent,
                "firewall": fw_resp.json(),
            }

        sanitized_q = _extract_sanitized_prompt(fw_resp.json(), question)

        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()

        async def _query_hop6() -> dict[str, Any]:
            try:
                res = await stp.query(
                    concept_id=str(semantic_payload["concept_id"]),
                    user_id=str(semantic_payload.get("user_id", "alice")),
                    role=str(semantic_payload.get("role", "finance_analyst")),
                    org_id=str(semantic_payload.get("org_id", "org-us")),
                    allow_cross_org=bool(semantic_payload.get("allow_cross_org", False)),
                    group_by=semantic_payload.get("group_by"),
                    filters=semantic_payload.get("filters"),
                    requested_fields=semantic_payload.get("requested_fields"),
                    requested_epistemic_label=semantic_payload.get("requested_epistemic_label"),
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                )
                return res.model_dump(exclude_unset=True, by_alias=True)
            except trust_err_cls as exc:
                return dict(exc.body)  # type: ignore[attr-defined]

        # Hop 3 (VeriCite RAG) + Hop 6 (Semantic Trust Plane) concurrently
        rag_resp, sem_body = await asyncio.gather(
            self._request_with_retry(
                "POST",
                f"{self.config.vericite_url}/v1/query",
                headers=headers,
                json_body={"query": sanitized_q, "top_k": self.runtime_policy.get("rag_top_k", 5)},
            ),
            _query_hop6(),
        )
        rag_body = rag_resp.json()

        # Verify zero-split-brain:
        # 1. If both rag_okf_sha and sem_okf_sha are present, they must match.
        # 2. If sem_okf_sha is present and RAG cites any `concept.*` doc, its okf_sha256 must be present and match sem_okf_sha.
        # 3. Preserve backwards compatibility for non-OKF RAG queries (no rag_okf_sha and no concept.* citations).
        rag_okf_sha = rag_body.get("okf_sha256")
        sem_okf_sha = sem_body.get("okf_sha256")

        def _is_okf_cited_item(obj: dict[str, Any]) -> bool:
            prov = obj.get("provenance") if isinstance(obj.get("provenance"), dict) else {}
            tokens = [
                str(obj.get("concept_id") or ""),
                str(obj.get("doc_id") or ""),
                str(obj.get("source") or ""),
                str(obj.get("source_path") or ""),
                str(obj.get("title") or ""),
                str(prov.get("concept_id") or ""),
                str(prov.get("doc_id") or ""),
                str(prov.get("source") or ""),
                str(prov.get("source_path") or ""),
                str(prov.get("title") or ""),
            ]
            return any(
                tok.startswith("concept.") or "concept." in tok or tok.startswith("okf/")
                for tok in tokens
            )

        cited_okf_items: list[dict[str, Any]] = []
        for container_key in ("claims", "citations", "documents", "sources"):
            items = rag_body.get(container_key) or []
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                if _is_okf_cited_item(item):
                    cited_okf_items.append(item)
                nested_cits = item.get("citations") or []
                if isinstance(nested_cits, list):
                    for sub in nested_cits:
                        if isinstance(sub, dict) and _is_okf_cited_item(sub):
                            cited_okf_items.append(sub)

        zero_split_brain = True
        split_brain_reason: str | None = None
        if sem_okf_sha:
            if rag_okf_sha and str(rag_okf_sha) != str(sem_okf_sha):
                zero_split_brain = False
                split_brain_reason = (
                    f"OKF SHA-256 mismatch between VeriCite RAG ({rag_okf_sha}) "
                    f"and Semantic Trust Plane ({sem_okf_sha})."
                )
            elif cited_okf_items:
                for item in cited_okf_items:
                    prov = item.get("provenance") if isinstance(item.get("provenance"), dict) else {}
                    item_sha = (
                        item.get("okf_sha256")
                        or item.get("doc_sha256")
                        or item.get("sha256")
                        or prov.get("okf_sha256")
                        or prov.get("doc_sha256")
                        or prov.get("sha256")
                        or rag_okf_sha
                    )
                    if not item_sha:
                        zero_split_brain = False
                        split_brain_reason = (
                            "Cited concept.* document in VeriCite RAG is missing okf_sha256 "
                            "while Semantic Trust Plane okf_sha256 is present."
                        )
                        break
                    if str(item_sha) != str(sem_okf_sha):
                        zero_split_brain = False
                        split_brain_reason = (
                            f"Cited concept.* document okf_sha256 ({item_sha}) "
                            f"does not match Semantic Trust Plane ({sem_okf_sha})."
                        )
                        break

        final_status = sem_body.get("status", "UNKNOWN")
        if not zero_split_brain:
            final_status = "DRIFT_BLOCKED"

        # Compute Merkle root + Ed25519 provenance over governed answer
        from semantic_trust_plane.crypto_provenance import canonical_json_bytes, sha256_hex

        rag_leaf = sha256_hex(canonical_json_bytes(rag_body))
        sem_leaf = sha256_hex(canonical_json_bytes(sem_body))
        merkle_root = sha256_hex((rag_leaf + sem_leaf).encode("utf-8"))

        kp = self._get_ed25519_key_pair()
        provenance_bytes = canonical_json_bytes(
            {
                "trace_id": trace.trace_id,
                "question": question,
                "status": final_status,
                "zero_split_brain": zero_split_brain,
                "okf_sha256_rag": rag_okf_sha,
                "okf_sha256_semantic": sem_okf_sha,
                "merkle_root": merkle_root,
            }
        )
        ed_sig_b64 = base64.b64encode(kp.sign(provenance_bytes)).decode("ascii")
        ed_pub_b64 = base64.b64encode(kp.public_key).decode("ascii")
        signed_payload_sha256 = sha256_hex(provenance_bytes)

        self.metrics.record_audit_event(auth.tenant_id, f"governed_answer_{str(final_status).lower()}")
        result_payload: dict[str, Any] = {
            "status": final_status,
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "zero_split_brain": zero_split_brain,
            "okf_sha256_rag": rag_okf_sha,
            "okf_sha256_semantic": sem_okf_sha,
            "merkle_root": merkle_root,
            "ed25519_signature": ed_sig_b64,
            "ed25519_public_key": ed_pub_b64,
            "provenance": {
                "schema": "semantic-trust-plane.provenance.v1",
                "merkle_root": merkle_root,
                "ed25519": {
                    "key_id": kp.key_id,
                    "public_key_b64": ed_pub_b64,
                    "signature_b64": ed_sig_b64,
                    "signed_payload_sha256": signed_payload_sha256,
                },
            },
            "policy_explanation": rag_body,
            "semantic_result": sem_body,
        }
        if split_brain_reason is not None:
            result_payload["split_brain_reason"] = split_brain_reason
        return 200, result_payload

    async def run_federated_query(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Execute a federated cross-domain semantic query via Hop 6 HTTP or local FederatedTrustEngine fallback."""
        t0 = time.perf_counter()
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.federated_query(
                sub_queries=payload.get("sub_queries") or [],
                join_keys=payload.get("join_keys"),
                join_type=str(payload.get("join_type", "INNER")),
                user_id=str(payload.get("user_id", "alice")),
                role=str(payload.get("role", "finance_analyst")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body = res.model_dump(exclude_unset=True, by_alias=True)
            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_federated_{str(body.get('status', 'unknown')).lower()}",
            )
            return 200, {
                **body,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "remote",
            }
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if status_code < 500 and status_code not in (404, 501):
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                body = dict(exc.body)  # type: ignore[attr-defined]
                self.metrics.record_audit_event(
                    auth.tenant_id,
                    f"semantic_federated_{str(body.get('status', 'unknown')).lower()}",
                )
                return status_code, {
                    **body,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "hop_latency_ms": latency_ms,
                    "mode": "remote",
                }
        except httpx.HTTPError:
            pass

        from semantic_trust_plane.models import (
            FederatedQueryRequest,
            FederatedSubQuery,
            Principal,
        )

        sub_queries_raw = payload.get("sub_queries") or []
        sub_queries = tuple(
            FederatedSubQuery(
                concept_id=str(sq["concept_id"]),
                dialect=str(sq.get("dialect", "postgres")),
                group_by=tuple(str(g) for g in (sq.get("group_by") or ())),
                filters={str(k): str(v) for k, v in (sq.get("filters") or {}).items()},
                requested_fields=tuple(str(f) for f in (sq.get("requested_fields") or ())),
                requested_epistemic_label=sq.get("requested_epistemic_label"),
                alias=sq.get("alias"),
            )
            for sq in sub_queries_raw
        )
        req = FederatedQueryRequest(
            principal=Principal(
                user_id=str(payload.get("user_id", "mesh-user")),
                role=str(payload.get("role", "executive")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
            ),
            sub_queries=sub_queries,
            join_keys=tuple(str(k) for k in (payload.get("join_keys") or ("org_id",))),
            join_type="LEFT" if str(payload.get("join_type", "INNER")).upper() == "LEFT" else "INNER",
            traceparent=trace.traceparent,
        )
        decision = self._get_federated_engine().execute(req)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        body = asdict(decision)
        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_federated_{str(decision.status).lower()}",
        )
        return 200, {
            **body,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "hop_latency_ms": latency_ms,
            "mode": "local_fallback",
        }

    @staticmethod
    def _map_action_exception(exc: Exception) -> tuple[int, dict[str, Any]]:
        msg = str(exc)
        if isinstance(exc, KeyError):
            return 404, {"detail": msg}
        if isinstance(exc, PermissionError):
            if any(tok in msg for tok in ("DRIFT_BLOCKED", "BLOCKED_QUORUM", "BLOCKED_PRECONDITION")):
                return 409, {"detail": msg}
            return 403, {"detail": msg}
        if isinstance(exc, ValueError):
            low = msg.lower()
            if any(tok in low for tok in ("status", "terminal", "duplicate", "rollback_token")):
                return 409, {"detail": msg}
            return 400, {"detail": msg}
        return 500, {"detail": msg}

    async def draft_semantic_action(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.actions_draft(
                concept_id=str(payload["concept_id"]),
                action_type=str(payload["action_type"]),
                target_system=str(payload["target_system"]),
                target_resource_id=str(payload["target_resource_id"]),
                read_receipt_hash=str(payload["read_receipt_hash"]),
                proposed_changes=payload.get("proposed_changes"),
                action_params=payload.get("action_params"),
                preconditions=payload.get("preconditions"),
                required_quorum=int(payload.get("required_quorum", 2)),
                required_roles=payload.get("required_roles"),
                rationale=str(payload.get("rationale", "")),
                read_context=payload.get("read_context"),
                user_id=str(payload.get("user_id", "bob")),
                role=str(payload.get("role", "supply_chain_ops")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            self.metrics.record_audit_event(auth.tenant_id, "semantic_action_draft")
            return 200, {
                **res.model_dump(exclude_unset=True, by_alias=True),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mode": "remote",
            }
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if status_code < 500 and status_code not in (404, 501):
                self.metrics.record_audit_event(auth.tenant_id, "semantic_action_draft")
                return status_code, {
                    **dict(exc.body),  # type: ignore[attr-defined]
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "remote",
                }
        except httpx.HTTPError:
            pass

        from semantic_trust_plane.models import Principal

        mgr = self._get_action_manager()
        if payload.get("initial_state") is not None:
            self.seed_action_state(
                str(payload["target_system"]),
                str(payload["target_resource_id"]),
                dict(payload["initial_state"]),
            )
        try:
            contract = mgr.draft(
                principal=Principal(
                    user_id=str(payload.get("user_id", "mesh-user")),
                    role=str(payload.get("role", "supply_chain_ops")),
                    org_id=str(payload.get("org_id", "org-us")),
                    allow_cross_org=bool(payload.get("allow_cross_org", False)),
                ),
                concept_id=str(payload["concept_id"]),
                action_type=str(payload["action_type"]),
                target_system=str(payload["target_system"]),
                target_resource_id=str(payload["target_resource_id"]),
                read_receipt_hash=str(payload["read_receipt_hash"]),
                proposed_changes=payload.get("proposed_changes"),
                action_params=payload.get("action_params"),
                preconditions=payload.get("preconditions"),
                required_quorum=int(payload.get("required_quorum", 2)),
                required_roles=tuple(str(r) for r in (payload.get("required_roles") or ())),
                rationale=str(payload.get("rationale", "")),
                read_context=payload.get("read_context"),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_action_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_action_draft")
        return 200, {
            **contract.to_dict(),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": "local_fallback",
        }

    async def sign_semantic_action(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        contract_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.actions_sign(
                contract_id,
                signer_id=str(payload["signer_id"]),
                signer_role=str(payload["signer_role"]),
                meaning=str(payload["meaning"]),
                org_id=str(payload.get("org_id", "org-us")),
                approve=bool(payload.get("approve", True)),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            self.metrics.record_audit_event(auth.tenant_id, "semantic_action_sign")
            return 200, {
                **res.model_dump(exclude_unset=True, by_alias=True),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mode": "remote",
            }
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if status_code < 500 and status_code not in (404, 501):
                self.metrics.record_audit_event(auth.tenant_id, "semantic_action_sign")
                return status_code, {
                    **dict(exc.body),  # type: ignore[attr-defined]
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "remote",
                }
        except httpx.HTTPError:
            pass

        mgr = self._get_action_manager()
        try:
            contract = mgr.sign(
                contract_id,
                signer_id=str(payload["signer_id"]),
                signer_role=str(payload["signer_role"]),
                org_id=str(payload.get("org_id", "org-us")),
                approve=bool(payload.get("approve", True)),
                meaning=str(payload["meaning"]),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_action_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_action_sign")
        return 200, {
            **contract.to_dict(),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": "local_fallback",
        }

    async def execute_semantic_action(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        contract_id: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        req_body = dict(payload or {})
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.actions_execute(
                contract_id,
                executed_by=str(req_body.get("executed_by", "mesh-operator")),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            self.metrics.record_audit_event(auth.tenant_id, "semantic_action_execute")
            return 200, {
                **res.model_dump(exclude_unset=True, by_alias=True),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mode": "remote",
            }
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if status_code < 500 and status_code not in (404, 501):
                self.metrics.record_audit_event(auth.tenant_id, "semantic_action_execute")
                return status_code, {
                    **dict(exc.body),  # type: ignore[attr-defined]
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "remote",
                }
        except httpx.HTTPError:
            pass

        mgr = self._get_action_manager()
        try:
            contract = mgr.execute(
                contract_id,
                executed_by=str(req_body.get("executed_by", "mesh-operator")),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_action_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_action_execute")
        return 200, {
            **contract.to_dict(),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": "local_fallback",
        }

    async def rollback_semantic_action(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        contract_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.actions_rollback(
                contract_id,
                rollback_token=str(payload["rollback_token"]),
                actor_id=str(payload["actor_id"]),
                actor_role=str(payload.get("actor_role", "executive")),
                reason=str(payload.get("reason", "")),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            self.metrics.record_audit_event(auth.tenant_id, "semantic_action_rollback")
            return 200, {
                **res.model_dump(exclude_unset=True, by_alias=True),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mode": "remote",
            }
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if status_code < 500 and status_code not in (404, 501):
                self.metrics.record_audit_event(auth.tenant_id, "semantic_action_rollback")
                return status_code, {
                    **dict(exc.body),  # type: ignore[attr-defined]
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "remote",
                }
        except httpx.HTTPError:
            pass

        mgr = self._get_action_manager()
        try:
            contract = mgr.rollback(
                contract_id,
                rollback_token=str(payload["rollback_token"]),
                actor_id=str(payload["actor_id"]),
                actor_role=str(payload.get("actor_role", "executive")),
                reason=str(payload.get("reason", "")),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_action_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_action_rollback")
        return 200, {
            **contract.to_dict(),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": "local_fallback",
        }

    # --- Hop 6: Governed Multi-Turn Agent Session Proxy ---

    def _get_delegation_manager(self) -> Any:
        if self._delegation_manager is None:
            repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
            if repo is None:
                raise RuntimeError(
                    "semantic-trust-plane repository not found for local delegation fallback."
                )
            from semantic_trust_plane.delegation import DelegationManager

            self._delegation_manager = DelegationManager(
                ledger=self._get_semantic_ledger(),
                signer=self._get_ed25519_key_pair(),
            )
        return self._delegation_manager

    def _get_session_manager(self) -> Any:
        if self._session_manager is None:
            repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
            if repo is None:
                raise RuntimeError(
                    "semantic-trust-plane repository not found for local session runtime fallback."
                )
            from semantic_trust_plane.agent_runtime import SessionRuntimeManager
            from semantic_trust_plane.engine import SemanticTrustEngine
            from semantic_trust_plane.warehouse import init_warehouse

            ledger = self._get_semantic_ledger()
            engine = SemanticTrustEngine(
                repo_root=repo,
                warehouse_conn=init_warehouse(":memory:"),
                ledger=ledger,
            )
            self._session_manager = SessionRuntimeManager(
                engine=engine,
                ledger=ledger,
                signer=self._get_ed25519_key_pair(),
                delegation_manager=self._get_delegation_manager(),
            )
        return self._session_manager

    @staticmethod
    def _safe_json(resp: httpx.Response) -> dict[str, Any]:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return data
            return {"data": data}
        except Exception:
            return {"detail": resp.text}

    @staticmethod
    def _map_session_exception(exc: Exception) -> tuple[int, dict[str, Any]]:
        msg = str(exc)
        if isinstance(exc, KeyError):
            return 404, {"detail": msg}
        if isinstance(exc, PermissionError):
            if "DRIFT_BLOCKED" in msg:
                return 409, {"detail": msg}
            return 403, {"detail": msg}
        if isinstance(exc, ValueError):
            low = msg.lower()
            if any(tok in low for tok in ("terminal", "cannot transition", "conflict")):
                return 409, {"detail": msg}
            return 400, {"detail": msg}
        return 500, {"detail": msg}

    def _enrich_session_envelope(
        self,
        body: dict[str, Any],
        *,
        auth: AuthContext,
        trace: TraceContext,
        mode: str,
    ) -> dict[str, Any]:
        return {
            **body,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": mode,
        }

    def _has_local_stp_fallback(self) -> bool:
        return (self._stp_repo or _resolve_semantic_trust_plane_repo()) is not None

    async def _proxy_session_request(
        self,
        method: str,
        remote_path: str,
        *,
        auth: AuthContext,
        trace: TraceContext,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]] | None:
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        try:
            resp = await stp._request(
                method,
                remote_path,
                json_body=json_body,
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=trace.propagation_headers(auth.tenant_id),
            )
            return resp.status_code, self._enrich_session_envelope(
                self._safe_json(resp),
                auth=auth,
                trace=trace,
                mode="remote",
            )
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                return status_code, self._enrich_session_envelope(
                    dict(exc.body),  # type: ignore[attr-defined]
                    auth=auth,
                    trace=trace,
                    mode="remote",
                )
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise
        return None

    async def _call_stp_session_method(
        self,
        coro_fn: Any,
        *,
        auth: AuthContext,
        trace: TraceContext,
    ) -> tuple[int, dict[str, Any]] | None:
        trust_err_cls = self._sdk_error_cls()
        try:
            res = await coro_fn()
            body = res.model_dump(exclude_unset=True, by_alias=True) if hasattr(res, "model_dump") else dict(res)
            return 200, self._enrich_session_envelope(
                body,
                auth=auth,
                trace=trace,
                mode="remote",
            )
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                return status_code, self._enrich_session_envelope(
                    dict(exc.body),  # type: ignore[attr-defined]
                    auth=auth,
                    trace=trace,
                    mode="remote",
                )
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise
        return None

    async def create_semantic_session(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_create(
                user_id=str(payload.get("user_id", "alice")),
                role=str(payload.get("role", "finance_analyst")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                purpose=str(payload.get("purpose", "analytics")),
                attention_budget_max=int(payload.get("attention_budget_max", 5)),
                max_proposals_per_turn=int(payload.get("max_proposals_per_turn", 2)),
                preferences=dict(payload.get("preferences") or {}),
                delegation_chain=payload.get("delegation_chain"),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(auth.tenant_id, "semantic_session_create")
            return remote

        mgr = self._get_session_manager()
        try:
            session = mgr.create_session(
                user_id=str(payload.get("user_id", "alice")),
                role=str(payload.get("role", "finance_analyst")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
                purpose=str(payload.get("purpose", "analytics")),
                attention_budget_max=int(payload.get("attention_budget_max", 5)),
                max_proposals_per_turn=int(payload.get("max_proposals_per_turn", 2)),
                preferences=dict(payload.get("preferences") or {}),
                traceparent=trace.traceparent,
                delegation_chain=payload.get("delegation_chain"),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_session_create")
        return 200, self._enrich_session_envelope(
            session.to_dict(),
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def list_semantic_sessions(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_list(
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            return remote

        mgr = self._get_session_manager()
        sessions = mgr.list_sessions()
        return 200, self._enrich_session_envelope(
            {"count": len(sessions), "sessions": sessions},
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def get_semantic_session(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_get(
                session_id,
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            return remote

        mgr = self._get_session_manager()
        try:
            data = mgr.get_session(session_id)
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        return 200, self._enrich_session_envelope(
            data,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def execute_semantic_session_turn(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        turn_payload = dict(payload)
        raw_question = turn_payload.get("question")
        if not (isinstance(raw_question, str) and raw_question.strip()):
            raw_question = turn_payload.get("utterance")

        fw_error: httpx.HTTPError | None = None
        effective_question: str | None = None
        if isinstance(raw_question, str) and raw_question.strip():
            effective_question = raw_question
            try:
                fw_resp = await self._request_with_retry(
                    "POST",
                    f"{self.config.trustplane_url}/v1/chat/completions",
                    headers=trace.propagation_headers(auth.tenant_id),
                    json_body={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": raw_question}],
                    },
                )
                fw_decision = fw_resp.headers.get("X-TrustPlane-Decision") or (
                    "block" if fw_resp.status_code in (400, 403) else "allow"
                )
                fw_body = self._safe_json(fw_resp)
                if fw_resp.status_code in (400, 403) or fw_decision == "block":
                    self.metrics.record_audit_event(
                        auth.tenant_id, "session_turn_firewall_block"
                    )
                    return 403, {
                        "status": "FIREWALL_BLOCKED",
                        "mesh_hop": "hop-1-trustplane-firewall",
                        "mesh_tenant_id": auth.tenant_id,
                        "trace_id": trace.trace_id,
                        "traceparent": trace.traceparent,
                        "firewall": fw_body,
                    }
                effective_question = _extract_sanitized_prompt(fw_body, raw_question)
                turn_payload["question"] = effective_question
            except httpx.HTTPError as exc:
                fw_error = exc

        if fw_error is not None:
            firewall_unavailable = {
                "status": "FIREWALL_UNAVAILABLE",
                "detail": str(fw_error),
                "mesh_hop": "hop-1-trustplane-firewall",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
            }
            if not self._has_local_stp_fallback():
                return 503, firewall_unavailable
            try:
                await self._get_client().get(
                    f"{self.config.semantic_url}/health",
                    headers=trace.propagation_headers(auth.tenant_id),
                    timeout=2.0,
                )
            except httpx.HTTPError:
                pass
            else:
                return 503, firewall_unavailable
        else:
            stp = self._get_trustplane_client()
            headers = trace.propagation_headers(auth.tenant_id)
            remote = await self._call_stp_session_method(
                lambda: stp.sessions_turn(
                    session_id,
                    question=turn_payload.get("question"),
                    concept_id=turn_payload.get("concept_id"),
                    user_id=turn_payload.get("user_id"),
                    role=turn_payload.get("role"),
                    org_id=turn_payload.get("org_id"),
                    allow_cross_org=turn_payload.get("allow_cross_org"),
                    purpose=turn_payload.get("purpose"),
                    group_by=turn_payload.get("group_by"),
                    filters=turn_payload.get("filters"),
                    requested_fields=turn_payload.get("requested_fields"),
                    requested_epistemic_label=turn_payload.get("requested_epistemic_label"),
                    proactive_signals=turn_payload.get("proactive_signals"),
                    delegation_chain=turn_payload.get("delegation_chain"),
                    required_boundary=turn_payload.get("required_boundary"),
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                ),
                auth=auth,
                trace=trace,
            )
            if remote is not None:
                status_code, body = remote
                self.metrics.record_audit_event(
                    auth.tenant_id,
                    f"semantic_session_turn_{str(body.get('authority_recheck', 'unknown')).lower()}",
                )
                return status_code, body

        mgr = self._get_session_manager()
        try:
            result = mgr.execute_turn(
                session_id,
                question=effective_question,
                concept_id=turn_payload.get("concept_id"),
                user_id=turn_payload.get("user_id"),
                role=turn_payload.get("role"),
                org_id=turn_payload.get("org_id"),
                allow_cross_org=turn_payload.get("allow_cross_org"),
                purpose=turn_payload.get("purpose"),
                group_by=tuple(str(g) for g in (turn_payload.get("group_by") or ())),
                filters={
                    str(k): str(v) for k, v in (turn_payload.get("filters") or {}).items()
                },
                requested_fields=tuple(
                    str(f) for f in (turn_payload.get("requested_fields") or ())
                ),
                requested_epistemic_label=turn_payload.get("requested_epistemic_label"),
                proactive_signals=turn_payload.get("proactive_signals"),
                traceparent=trace.traceparent,
                delegation_chain=turn_payload.get("delegation_chain"),
                required_boundary=turn_payload.get("required_boundary"),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_session_turn_{str(result.get('authority_recheck', 'unknown')).lower()}",
        )
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def revoke_semantic_session(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        req_body = dict(payload or {})
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_revoke(
                session_id,
                user_id=req_body.get("user_id"),
                role=req_body.get("role"),
                org_id=req_body.get("org_id"),
                reason=str(req_body.get("reason", "revoked_mid_session")),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(auth.tenant_id, "semantic_session_revoke")
            return remote

        mgr = self._get_session_manager()
        try:
            result = mgr.revoke(
                session_id,
                user_id=req_body.get("user_id"),
                role=req_body.get("role"),
                org_id=req_body.get("org_id"),
                reason=str(req_body.get("reason", "revoked_mid_session")),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_session_revoke")
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def propose_semantic_session_signal(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_proposal(
                session_id,
                concept_id=str(payload["concept_id"]),
                what_changed=str(payload["what_changed"]),
                origin=str(payload.get("origin", "ENABLED_SIGNAL")),
                signal_key=payload.get("signal_key"),
                source_ref=str(payload.get("source_ref", "manual")),
                facts=payload.get("facts"),
                inferences=payload.get("inferences"),
                next_safe_step=str(
                    payload.get(
                        "next_safe_step",
                        "Review attested metrics and confirm before taking external action.",
                    )
                ),
                target_scope=str(payload.get("target_scope", "")),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(auth.tenant_id, "semantic_session_propose")
            return remote

        mgr = self._get_session_manager()
        try:
            result = mgr.propose_proactive(
                session_id,
                concept_id=str(payload["concept_id"]),
                origin=payload.get("origin", "ENABLED_SIGNAL"),
                signal_key=payload.get("signal_key"),
                what_changed=str(payload["what_changed"]),
                source_ref=str(payload["source_ref"]),
                facts=list(payload.get("facts") or ()),
                inferences=list(payload.get("inferences") or ()),
                next_safe_step=str(
                    payload.get(
                        "next_safe_step",
                        "Review attested metrics and confirm before taking external action.",
                    )
                ),
                target_scope=str(payload.get("target_scope", "")),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_session_propose")
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def control_semantic_session_proposal(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        proposal_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_proposal_control(
                session_id,
                proposal_id,
                str(payload["action"]),
                actor_id=payload.get("actor_id"),
                note=payload.get("note"),
                defer_turns=int(payload.get("defer_turns", 1)),
                scope=str(payload.get("scope", "signal")),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(
                auth.tenant_id, "semantic_session_proposal_control"
            )
            return remote

        mgr = self._get_session_manager()
        try:
            result = mgr.control_proposal(
                session_id,
                proposal_id,
                payload["action"],
                actor_id=payload.get("actor_id"),
                note=str(payload.get("note") or ""),
                defer_turns=int(payload.get("defer_turns", 1)),
                scope=payload.get("scope", "signal"),
            )
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(
            auth.tenant_id, "semantic_session_proposal_control"
        )
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def write_semantic_session_plane(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        plane_name: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        plane_data = payload.get("data", payload)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_attach_plane(
                session_id,
                plane_name,
                data=dict(plane_data or {}),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(
                auth.tenant_id, "semantic_session_plane_write"
            )
            return remote

        mgr = self._get_session_manager()
        plane_data = payload.get("data", payload)
        try:
            result = mgr.write_plane(session_id, plane_name, plane_data)
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_session_plane_write")
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def clear_semantic_session_plane(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
        plane_name: str,
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_detach_plane(
                session_id,
                plane_name,
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            self.metrics.record_audit_event(
                auth.tenant_id, "semantic_session_plane_clear"
            )
            return remote

        mgr = self._get_session_manager()
        try:
            result = mgr.clear_plane(session_id, plane_name)
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_session_plane_clear")
        return 200, self._enrich_session_envelope(
            result,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def get_semantic_session_receipts(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        session_id: str,
    ) -> tuple[int, dict[str, Any]]:
        stp = self._get_trustplane_client()
        headers = trace.propagation_headers(auth.tenant_id)
        remote = await self._call_stp_session_method(
            lambda: stp.sessions_receipts(
                session_id,
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            ),
            auth=auth,
            trace=trace,
        )
        if remote is not None:
            return remote

        mgr = self._get_session_manager()
        try:
            bundle = mgr.export_session_receipts(session_id)
        except (KeyError, PermissionError, ValueError) as exc:
            return self._map_session_exception(exc)

        return 200, self._enrich_session_envelope(
            bundle,
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    # --- Hop 6 + Hop 1: Cryptographically Attenuated Multi-Agent Delegation ---

    @staticmethod
    def _extract_violation_code(detail: str) -> str | None:
        head = detail.split(":", 1)[0].strip()
        if head and head.replace("_", "").isalnum() and head.upper() == head and "_" in head:
            return head
        return None

    @staticmethod
    def _encode_delegation_chain_header(chain: list[dict[str, Any]]) -> str:
        raw = json.dumps(chain, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    async def delegate_capability(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Issue or monotonically attenuate a DelegationToken (Hop 6) and optionally verify at Hop 1."""
        raw_parent = payload.get("parent_chain")
        if raw_parent is None and payload.get("parent_token") is not None:
            raw_parent = [payload["parent_token"]]
        is_attenuation = raw_parent is not None

        token_dict: dict[str, Any] | None = None
        chain_dicts: list[dict[str, Any]] | None = None
        hop6_mode = "remote"

        if is_attenuation:
            remote_body: dict[str, Any] = {
                "parent_chain": raw_parent,
                "subject_id": str(payload["subject_id"]),
            }
            for field_name in (
                "allowed_concepts",
                "org_id",
                "role",
                "execution_boundary",
                "max_calls",
                "max_depth",
                "ttl_seconds",
                "expires_at",
            ):
                if field_name in payload and payload[field_name] is not None:
                    remote_body[field_name] = payload[field_name]
        else:
            remote_body = {
                "issuer_id": str(payload.get("issuer_id") or "orchestrator"),
                "subject_id": str(payload["subject_id"]),
                "role": str(payload.get("role", "finance_analyst")),
                "org_id": str(payload.get("org_id", "org-us")),
                "allowed_concepts": list(payload.get("allowed_concepts") or []),
                "execution_boundary": str(payload.get("execution_boundary", "read_only")),
                "max_calls": int(payload.get("max_calls", 5)),
                "max_depth": int(payload.get("max_depth", 2)),
                "ttl_seconds": int(payload.get("ttl_seconds", 3600)),
            }
            if payload.get("expires_at") is not None:
                remote_body["expires_at"] = payload["expires_at"]

        use_local_fallback = False
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            if is_attenuation:
                res = await stp.delegation_attenuate(
                    raw_parent,
                    str(payload["subject_id"]),
                    allowed_concepts=remote_body.get("allowed_concepts"),
                    org_id=remote_body.get("org_id"),
                    role=remote_body.get("role"),
                    execution_boundary=remote_body.get("execution_boundary"),
                    max_calls=remote_body.get("max_calls"),
                    max_depth=remote_body.get("max_depth"),
                    ttl_seconds=remote_body.get("ttl_seconds"),
                    expires_at=remote_body.get("expires_at"),
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                )
            else:
                res = await stp.delegation_issue(
                    str(payload["subject_id"]),
                    issuer_id=str(remote_body["issuer_id"]),
                    role=str(remote_body["role"]),
                    org_id=str(remote_body["org_id"]),
                    allowed_concepts=remote_body["allowed_concepts"],
                    execution_boundary=str(remote_body["execution_boundary"]),
                    max_calls=int(remote_body["max_calls"]),
                    max_depth=int(remote_body["max_depth"]),
                    ttl_seconds=int(remote_body["ttl_seconds"]),
                    expires_at=remote_body.get("expires_at"),
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                )
            token_dict = dict(res.token)
            chain_dicts = [dict(item) for item in res.chain]
            hop6_mode = "remote"
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                body = dict(exc.body)  # type: ignore[attr-defined]
                if status_code == 403:
                    detail = str(body.get("detail") or body.get("reason") or "Delegation denied.")
                    vcode = body.get("violation_code") or self._extract_violation_code(detail)
                    self.metrics.record_audit_event(auth.tenant_id, "semantic_delegation_blocked")
                    return 403, {
                        "status": "DENIED",
                        "violation_code": vcode,
                        "detail": detail,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "trace_id": trace.trace_id,
                        "traceparent": trace.traceparent,
                        "mode": "remote",
                    }
                return status_code, self._enrich_session_envelope(
                    body,
                    auth=auth,
                    trace=trace,
                    mode="remote",
                )
            use_local_fallback = True
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise
            use_local_fallback = True

        if use_local_fallback:
            mgr = self._get_delegation_manager()
            try:
                if is_attenuation:
                    tok, chain_objs = mgr.attenuate_token(
                        raw_parent,
                        subject_id=str(payload["subject_id"]),
                        allowed_concepts=payload.get("allowed_concepts"),
                        org_id=payload.get("org_id"),
                        role=payload.get("role"),
                        execution_boundary=payload.get("execution_boundary"),
                        max_calls=payload.get("max_calls"),
                        max_depth=payload.get("max_depth"),
                        ttl_seconds=payload.get("ttl_seconds"),
                        expires_at=payload.get("expires_at"),
                        traceparent=trace.traceparent,
                    )
                else:
                    tok, chain_objs = mgr.issue_root_token(
                        issuer_id=str(payload.get("issuer_id") or "orchestrator"),
                        subject_id=str(payload["subject_id"]),
                        role=str(payload.get("role", "finance_analyst")),
                        org_id=str(payload.get("org_id", "org-us")),
                        allowed_concepts=list(payload.get("allowed_concepts") or []),
                        execution_boundary=payload.get("execution_boundary", "read_only"),
                        max_calls=int(payload.get("max_calls", 5)),
                        max_depth=int(payload.get("max_depth", 2)),
                        ttl_seconds=int(payload.get("ttl_seconds", 3600)),
                        expires_at=payload.get("expires_at"),
                        traceparent=trace.traceparent,
                    )
            except PermissionError as exc:
                detail = str(exc)
                self.metrics.record_audit_event(auth.tenant_id, "semantic_delegation_blocked")
                return 403, {
                    "status": "DENIED",
                    "violation_code": self._extract_violation_code(detail),
                    "detail": detail,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "local_fallback",
                }
            except ValueError as exc:
                return 400, {
                    "status": "INVALID_REQUEST",
                    "detail": str(exc),
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": "local_fallback",
                }
            token_dict = tok.to_dict()
            chain_dicts = [t.to_dict() for t in chain_objs]
            hop6_mode = "local_fallback"

        assert token_dict is not None and chain_dicts is not None

        tool_name = payload.get("tool_name")
        verify_with_firewall = bool(payload.get("verify_with_firewall", False))
        hop1_checked = bool(tool_name or verify_with_firewall)
        hop1_authorized: bool | None = None
        hop1_body: dict[str, Any] | None = None

        if hop1_checked:
            encoded_chain = self._encode_delegation_chain_header(chain_dicts)
            hop1_headers = {
                **trace.propagation_headers(auth.tenant_id),
                "X-TrustPlane-Delegation-Chain": encoded_chain,
            }
            hop1_req: dict[str, Any] = {
                "tool_name": str(tool_name or "list_okf_concepts"),
                "arguments": dict(payload.get("tool_arguments") or {}),
                "delegation_chain": chain_dicts,
            }
            if payload.get("concept_id") is not None:
                hop1_req["concept_id"] = payload["concept_id"]
            if payload.get("org_id") is not None:
                hop1_req["org_id"] = payload["org_id"]
            if payload.get("required_boundary") is not None:
                hop1_req["required_boundary"] = payload["required_boundary"]

            try:
                fw_resp = await self._request_with_retry(
                    "POST",
                    f"{self.config.trustplane_url}/v1/mcp/authorize",
                    headers=hop1_headers,
                    json_body=hop1_req,
                )
            except httpx.HTTPError as exc:
                return 503, {
                    "status": "FIREWALL_UNAVAILABLE",
                    "detail": str(exc),
                    "mesh_hop": "hop-1-trustplane-firewall",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                }

            hop1_body = self._safe_json(fw_resp)
            if fw_resp.status_code >= 500:
                return 503, {
                    "status": "FIREWALL_UNAVAILABLE",
                    "detail": str(hop1_body.get("detail") or f"Hop 1 firewall returned HTTP {fw_resp.status_code}"),
                    "mesh_hop": "hop-1-trustplane-firewall",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                }
            if fw_resp.status_code == 403 or not hop1_body.get("allowed", False):
                violations = hop1_body.get("violations") or []
                vcode = None
                for v in violations:
                    if isinstance(v, str) and v.startswith("delegation:"):
                        vcode = v.split(":", 1)[1]
                        break
                self.metrics.record_firewall_block(auth.tenant_id, "delegation")
                self.metrics.record_audit_event(auth.tenant_id, "semantic_delegation_hop1_blocked")
                return 403, {
                    "status": "DENIED",
                    "violation_code": vcode,
                    "detail": str(
                        hop1_body.get("reason")
                        or hop1_body.get("detail")
                        or "Blocked by Hop 1 TrustPlane Firewall."
                    ),
                    "hop1_authorized": False,
                    "firewall": hop1_body,
                    "token": token_dict,
                    "chain": chain_dicts,
                    "mesh_hop": "hop-1-trustplane-firewall",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mode": hop6_mode,
                }
            hop1_authorized = True

        self.metrics.record_audit_event(
            auth.tenant_id,
            "semantic_delegation_attenuated" if is_attenuation else "semantic_delegation_issued",
        )
        result: dict[str, Any] = {
            "status": "VERIFIED",
            "token": token_dict,
            "chain": chain_dicts,
            "token_hash": token_dict.get("token_hash"),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": hop6_mode,
        }
        if hop1_checked:
            result["hop1_authorized"] = hop1_authorized
            result["firewall"] = hop1_body
        return 200, result

    async def verify_delegation(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Verify a delegation chain via Hop 6 (/v1/delegation/verify) with local fallback."""
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.delegation_verify(
                payload["chain"],
                concept_id=payload.get("concept_id"),
                org_id=payload.get("org_id"),
                required_boundary=payload.get("required_boundary"),
                consume_call=bool(payload.get("consume_call", False)),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            body = res.model_dump(exclude_unset=True, by_alias=True)
            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_delegation_verify_{str(body.get('status', 'unknown')).lower()}",
            )
            return 200, self._enrich_session_envelope(
                body,
                auth=auth,
                trace=trace,
                mode="remote",
            )
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                body = dict(exc.body)  # type: ignore[attr-defined]
                self.metrics.record_audit_event(
                    auth.tenant_id,
                    f"semantic_delegation_verify_{str(body.get('status', 'unknown')).lower()}",
                )
                return status_code, self._enrich_session_envelope(
                    body,
                    auth=auth,
                    trace=trace,
                    mode="remote",
                )
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise

        mgr = self._get_delegation_manager()
        res = mgr.verify_chain(
            payload["chain"],
            concept_id=payload.get("concept_id"),
            org_id=payload.get("org_id"),
            required_boundary=payload.get("required_boundary"),
            consume_call=bool(payload.get("consume_call", False)),
            traceparent=trace.traceparent,
        )
        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_delegation_verify_{str(res.status).lower()}",
        )
        return 200, self._enrich_session_envelope(
            res.to_dict(),
            auth=auth,
            trace=trace,
            mode="local_fallback",
        )

    async def revoke_delegation(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Revoke a delegation token at Hop 6 and propagate revocation to Hop 1."""
        token_id = str(payload["token_id"])
        reason = str(payload.get("reason", "revoked_via_mesh"))

        hop6_body: dict[str, Any] | None = None
        hop6_mode = "remote"
        use_local_fallback = False

        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        try:
            res = await stp.delegation_revoke(
                token_id,
                reason=reason,
                revoked_by=auth.tenant_id,
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            hop6_body = res.model_dump(exclude_unset=True, by_alias=True)
            hop6_mode = "remote"
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                body = dict(exc.body)  # type: ignore[attr-defined]
                return status_code, self._enrich_session_envelope(
                    body,
                    auth=auth,
                    trace=trace,
                    mode="remote",
                )
            use_local_fallback = True
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise
            use_local_fallback = True

        if use_local_fallback:
            mgr = self._get_delegation_manager()
            try:
                hop6_body = mgr.revoke_token(
                    token_id,
                    reason=reason,
                    revoked_by=auth.tenant_id,
                    traceparent=trace.traceparent,
                )
            except ValueError as exc:
                return 400, self._enrich_session_envelope(
                    {"detail": str(exc)},
                    auth=auth,
                    trace=trace,
                    mode="local_fallback",
                )
            hop6_mode = "local_fallback"

        assert hop6_body is not None

        hop1_revoked = False
        hop1_response: dict[str, Any] | None = None
        hop1_error: str | None = None
        try:
            fw_resp = await self._request_with_retry(
                "POST",
                f"{self.config.trustplane_url}/v1/mcp/delegation/revoke",
                headers=trace.propagation_headers(auth.tenant_id),
                json_body={"token_id": token_id, "reason": reason},
            )
            hop1_response = self._safe_json(fw_resp)
            hop1_revoked = fw_resp.status_code == 200 and bool(hop1_response.get("revoked", True))
            if not hop1_revoked:
                hop1_error = f"HTTP {fw_resp.status_code}: {hop1_response}"
        except httpx.HTTPError as exc:
            hop1_error = str(exc)

        self.metrics.record_audit_event(auth.tenant_id, "semantic_delegation_revoked")
        out: dict[str, Any] = {
            **hop6_body,
            "hop1_revoked": hop1_revoked,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "mode": hop6_mode,
        }
        if hop1_response is not None:
            out["hop1_response"] = hop1_response
        if hop1_error is not None:
            out["hop1_error"] = hop1_error
        return 200, out

    async def certify_compliance(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Issue and offline-verify a Hop-6 ComplianceCertificationBundle (remote or local fallback)."""
        req_body = dict(payload or {})
        allowed_frameworks = (
            "eu_ai_act",
            "soc2_type2",
            "hipaa_safe_harbor",
            "cfr_part_11",
            "iso_42001",
        )
        frameworks = req_body.get("frameworks")
        if frameworks is not None:
            if not isinstance(frameworks, (list, tuple)):
                raise ValueError("frameworks must be a list of regulatory framework IDs.")
            for fw in frameworks:
                if fw not in allowed_frameworks:
                    raise ValueError(
                        f"Unknown regulatory framework '{fw}'. Expected one of {allowed_frameworks}."
                    )

        remote_body: dict[str, Any] = {
            "frameworks": list(frameworks) if frameworks is not None else None,
            "run_eval": bool(req_body.get("run_eval", False)),
            "include_tee": bool(req_body.get("include_tee", False)),
            "include_html_dossier": bool(req_body.get("include_html_dossier", True)),
            "clinical_evidence": req_body.get("clinical_evidence"),
        }

        t0 = time.perf_counter()
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        remote_status: int | None = None
        remote_body_out: dict[str, Any] | None = None
        try:
            res = await stp.compliance_certify(
                frameworks=remote_body["frameworks"],
                run_eval=remote_body["run_eval"],
                include_tee=remote_body["include_tee"],
                include_html_dossier=remote_body["include_html_dossier"],
                clinical_evidence=remote_body["clinical_evidence"],
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            remote_status = 200
            remote_body_out = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                remote_status = status_code
                remote_body_out = dict(exc.body)  # type: ignore[attr-defined]
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise

        if remote_status is not None and remote_body_out is not None:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body = remote_body_out
            matrix_dict = body.get("matrix") if isinstance(body.get("matrix"), dict) else None
            overall_status = body.get("overall_status") or (
                matrix_dict.get("overall_status") if matrix_dict else None
            )
            verification_dict: dict[str, Any] | None = (
                dict(body["verification"])
                if isinstance(body.get("verification"), dict)
                else None
            )
            verified: bool
            if (
                remote_status == 200
                and body.get("schema") == "semantic-trust-plane.compliance-bundle.v1"
                and isinstance(body.get("provenance"), dict)
                and matrix_dict is not None
            ):
                try:
                    _resolve_semantic_trust_plane_repo()
                    from semantic_trust_plane.compliance_engine import (
                        verify_compliance_bundle,
                    )

                    ver = verify_compliance_bundle(
                        body,
                        require_provenance=True,
                        verify_html_zero_cdn=True,
                    )
                    verified = ver.valid
                    verification_dict = ver.to_dict()
                except ModuleNotFoundError:
                    verified = bool(body.get("verified", True))
            elif remote_status == 200:
                verified = bool(body.get("verified", True))
            else:
                verified = bool(body.get("verified", False))

            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_compliance_certify_{str(overall_status or remote_status).lower()}",
            )
            out: dict[str, Any] = {
                **body,
                "verified": verified,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "remote",
            }
            if overall_status is not None:
                out["overall_status"] = overall_status
            if verification_dict is not None:
                out["verification"] = verification_dict
            return remote_status, out

        repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
        if repo is None:
            raise RuntimeError(
                "semantic-trust-plane repository not found for local compliance fallback."
            )
        from semantic_trust_plane.compliance_engine import (
            ComplianceEngine,
            verify_compliance_bundle,
        )

        action_mgr = (
            self._action_manager
            if self._action_manager is not None
            and Path(self._action_manager.repo_root).resolve() == Path(repo).resolve()
            else None
        )
        engine = ComplianceEngine(
            repo_root=repo,
            ledger=self._get_semantic_ledger(),
            action_manager=action_mgr,
            delegation_manager=self._get_delegation_manager(),
            signer=self._get_ed25519_key_pair(),
        )
        bundle = engine.certify(
            frameworks=remote_body["frameworks"],
            run_eval=remote_body["run_eval"],
            clinical_evidence=remote_body["clinical_evidence"],
            include_tee=remote_body["include_tee"],
            include_html_dossier=remote_body["include_html_dossier"],
        )
        bundle_dict = bundle.to_dict()
        ver = verify_compliance_bundle(
            bundle_dict,
            require_provenance=True,
            verify_html_zero_cdn=True,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        overall_status = bundle.matrix.overall_status
        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_compliance_certify_{overall_status.lower()}",
        )
        return 200, {
            **bundle_dict,
            "overall_status": overall_status,
            "verified": ver.valid,
            "verification": ver.to_dict(),
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "hop_latency_ms": latency_ms,
            "mode": "local_fallback",
        }

    # --- Hop 6: Federated Merkle Witness Mesh & Streaming Semantic Guard (v7.0.0) ---

    def _get_federation_manager(self) -> Any:
        if self._federation_manager is None:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.federation_mesh import FederationMeshManager

            self._federation_manager = FederationMeshManager(
                node_id="mesh-hop6-local",
                org_id="org-us",
                ledger=self._get_semantic_ledger(),
                signer=self._get_ed25519_key_pair(),
                delegation_manager=self._get_delegation_manager(),
                default_quorum=1,
            )
        return self._federation_manager

    @property
    def federation_manager(self) -> Any:
        return self._get_federation_manager()

    def _verify_witness_locally_if_available(
        self,
        checkpoint_data: dict[str, Any],
        *,
        trusted_peers: Any = None,
        prior_checkpoints: Any = None,
        quorum_required: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.federation_mesh import verify_witness_checkpoint
        except ModuleNotFoundError:
            return None

        res = verify_witness_checkpoint(
            checkpoint_data,
            trusted_peers=trusted_peers,
            prior_checkpoints=prior_checkpoints or (),
            quorum_required=quorum_required,
        )
        return res.to_dict()

    @staticmethod
    def _extract_checkpoint_candidate(data: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("checkpoint"), dict):
            return dict(data["checkpoint"])
        if (
            data.get("schema") == "semantic-trust-plane.witness-checkpoint.v1"
            or (
                "checkpoint_id" in data
                and "node_id" in data
                and "merkle_root" in data
                and "origin_signature_b64" in data
            )
        ):
            return dict(data)
        return None

    async def federate_witness(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Proxy witness/verify-witness to Hop 6 or fall back locally to FederationMeshManager."""
        req_data = dict(payload or {})
        verify_only = bool(req_data.get("verify_only", False))
        remote_body = {
            k: v for k, v in req_data.items() if k not in ("verify_only", "enroll_peer")
        }

        t0 = time.perf_counter()
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        remote_status: int | None = None
        remote_body_out: dict[str, Any] | None = None
        try:
            if verify_only:
                chk_arg = self._extract_checkpoint_candidate(remote_body) or remote_body
                res = await stp.federation_verify_witness(
                    chk_arg,
                    trusted_peers=remote_body.get("trusted_peers"),
                    prior_checkpoints=remote_body.get("prior_checkpoints"),
                    quorum_required=remote_body.get("quorum_required"),
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                )
            else:
                res = await stp.federation_witness(
                    payload=remote_body,
                    traceparent=trace.traceparent,
                    tenant_id=auth.tenant_id,
                    headers=headers,
                )
            remote_status = 200
            remote_body_out = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                remote_status = status_code
                remote_body_out = dict(exc.body)  # type: ignore[attr-defined]
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise

        if remote_status is not None and remote_body_out is not None:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body = remote_body_out

            chk_for_local = (
                self._extract_checkpoint_candidate(req_data)
                if verify_only
                else self._extract_checkpoint_candidate(body)
            )
            local_ver: dict[str, Any] | None = None
            if remote_status == 200 and chk_for_local is not None:
                local_ver = self._verify_witness_locally_if_available(
                    chk_for_local,
                    trusted_peers=req_data.get("trusted_peers"),
                    prior_checkpoints=req_data.get("prior_checkpoints"),
                    quorum_required=req_data.get("quorum_required"),
                )

            out: dict[str, Any] = {
                **body,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "remote",
            }
            effective_status = remote_status
            if local_ver is not None:
                out["local_verification"] = local_ver
                if verify_only:
                    remote_valid = bool(body.get("valid", False))
                    combined_valid = remote_valid and bool(local_ver.get("valid", False))
                    out["valid"] = combined_valid
                    out["verified"] = combined_valid
                    if remote_valid and not local_ver.get("valid", False):
                        out["status"] = local_ver["status"]
                        out["reason"] = local_ver["reason"]
                        out["equivocation_detected"] = bool(
                            local_ver.get("equivocation_detected", False)
                        )
                        if "alert" in local_ver:
                            out["alert"] = local_ver["alert"]
                else:
                    out["verified"] = bool(local_ver.get("valid", False))
                    if local_ver.get("equivocation_detected"):
                        effective_status = 409
                        out["valid"] = False
                        out["status"] = "EQUIVOCATION_DETECTED"
                        out["equivocation_detected"] = True
                        if "alert" in local_ver:
                            out["alert"] = local_ver["alert"]
            elif remote_status == 409:
                out["verified"] = False
                out.setdefault("valid", False)
                is_equivocation = (
                    body.get("status") == "EQUIVOCATION_DETECTED"
                    or "alert" in body
                )
                out.setdefault("equivocation_detected", is_equivocation)
            elif remote_status >= 400:
                out["verified"] = False
            else:
                out["verified"] = bool(body.get("valid", body.get("quorum_met", False)))

            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_federation_witness_{str(out.get('status', effective_status)).lower()}",
            )
            return effective_status, out

        _resolve_semantic_trust_plane_repo()
        from semantic_trust_plane.federation_mesh import (
            EquivocationError,
            FederationAuthError,
            FederationConflictError,
            FederationValidationError,
        )

        fed_mgr = self._get_federation_manager()

        try:
            enroll_cfg = req_data.get("enroll_peer")
            if isinstance(enroll_cfg, dict):
                fed_mgr.enroll_peer(
                    node_id=str(enroll_cfg["node_id"]),
                    endpoint_url=str(enroll_cfg.get("endpoint_url") or f"local://{enroll_cfg['node_id']}"),
                    public_key_b64=str(enroll_cfg["public_key_b64"]),
                    org_id=str(enroll_cfg.get("org_id", "org-us")),
                    key_id=enroll_cfg.get("key_id"),
                    handshake=enroll_cfg.get("handshake"),
                )

            if req_data.get("action") == "enroll_peer" and not verify_only:
                peer_src = enroll_cfg if isinstance(enroll_cfg, dict) else req_data
                peer = fed_mgr.enroll_peer(
                    node_id=str(peer_src["node_id"]),
                    endpoint_url=str(peer_src.get("endpoint_url") or f"local://{peer_src['node_id']}"),
                    public_key_b64=str(peer_src["public_key_b64"]),
                    org_id=str(peer_src.get("org_id", "org-us")),
                    key_id=peer_src.get("key_id"),
                    handshake=peer_src.get("handshake"),
                )
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.metrics.record_audit_event(auth.tenant_id, "semantic_federation_peer_enrolled")
                return 200, {
                    "peer": peer.to_dict(),
                    "verified": True,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "hop_latency_ms": latency_ms,
                    "mode": "local_fallback",
                }

            chk_input = self._extract_checkpoint_candidate(req_data)

            if verify_only:
                target_chk = chk_input if chk_input is not None else req_data
                res = fed_mgr.verify_witness(
                    target_chk,
                    trusted_peers=req_data.get("trusted_peers"),
                    prior_checkpoints=req_data.get("prior_checkpoints"),
                    quorum_required=req_data.get("quorum_required"),
                )
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.metrics.record_audit_event(
                    auth.tenant_id,
                    f"semantic_federation_verify_{res.status.lower()}",
                )
                return 200, {
                    **res.to_dict(),
                    "verified": res.valid,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "hop_latency_ms": latency_ms,
                    "mode": "local_fallback",
                }

            if chk_input is None:
                chk = fed_mgr.create_checkpoint(quorum_required=req_data.get("quorum_required"))
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                self.metrics.record_audit_event(auth.tenant_id, "semantic_federation_checkpoint_created")
                return 200, {
                    **chk.to_dict(),
                    "verified": chk.quorum_met,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "hop_latency_ms": latency_ms,
                    "mode": "local_fallback",
                }

            trusted_peers = req_data.get("trusted_peers")
            origin_nid = str(chk_input.get("node_id") or "")
            if origin_nid and trusted_peers is not None and fed_mgr.get_peer(origin_nid) is None:
                if isinstance(trusted_peers, dict) and origin_nid in trusted_peers:
                    fed_mgr.enroll_peer(
                        node_id=origin_nid,
                        endpoint_url=f"local://{origin_nid}",
                        public_key_b64=str(trusted_peers[origin_nid]),
                        org_id=str(chk_input.get("org_id", "org-us")),
                    )
                elif isinstance(trusted_peers, list):
                    for item in trusted_peers:
                        if isinstance(item, dict) and str(item.get("node_id")) == origin_nid:
                            if str(item.get("status", "ENROLLED")) == "ENROLLED":
                                fed_mgr.enroll_peer(
                                    node_id=origin_nid,
                                    endpoint_url=str(item.get("endpoint_url") or f"local://{origin_nid}"),
                                    public_key_b64=str(item["public_key_b64"]),
                                    org_id=str(item.get("org_id", chk_input.get("org_id", "org-us"))),
                                    key_id=item.get("key_id"),
                                )
                            break

            witnessed = fed_mgr.witness_checkpoint(
                chk_input,
                quorum_required=req_data.get("quorum_required"),
            )
            ver = fed_mgr.verify_witness(
                witnessed,
                quorum_required=req_data.get("quorum_required"),
            )
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_federation_witness_{ver.status.lower()}",
            )
            return 200, {
                **witnessed.to_dict(),
                "verified": witnessed.quorum_met and ver.valid,
                "local_verification": ver.to_dict(),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "local_fallback",
            }
        except EquivocationError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.metrics.record_audit_event(auth.tenant_id, "semantic_federation_equivocation_detected")
            return 409, {
                "valid": False,
                "verified": False,
                "status": "EQUIVOCATION_DETECTED",
                "equivocation_detected": True,
                "alert": exc.alert.to_dict(),
                "detail": str(exc),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "local_fallback",
            }
        except FederationAuthError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.metrics.record_audit_event(auth.tenant_id, f"semantic_federation_{exc.code.lower()}")
            return 403, {
                "valid": False,
                "verified": False,
                "status": exc.code,
                "detail": str(exc),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "local_fallback",
            }
        except FederationConflictError as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self.metrics.record_audit_event(auth.tenant_id, f"semantic_federation_{exc.code.lower()}")
            return 409, {
                "valid": False,
                "verified": False,
                "status": exc.code,
                "detail": str(exc),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "local_fallback",
            }
        except (FederationValidationError, KeyError, ValueError) as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            code = getattr(exc, "code", "INVALID_REQUEST")
            self.metrics.record_audit_event(auth.tenant_id, f"semantic_federation_{str(code).lower()}")
            return 400, {
                "valid": False,
                "verified": False,
                "status": code,
                "detail": str(exc),
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "local_fallback",
            }

    def _build_local_stream_guard(
        self,
        *,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> Any:
        _resolve_semantic_trust_plane_repo()
        from semantic_trust_plane.agent_runtime import AttentionBudget
        from semantic_trust_plane.models import Principal
        from semantic_trust_plane.streaming_guard import StreamGuardConfig, StreamingSemanticGuard

        budget_max = payload.get("attention_budget_max")
        attention_budget = (
            AttentionBudget(
                max_proposals_per_session=int(budget_max),
                max_proposals_per_turn=max(1, int(budget_max)),
            )
            if budget_max is not None and int(budget_max) >= 1
            else None
        )
        max_att = payload.get("max_attention_units")
        if max_att is None and budget_max is not None and int(budget_max) <= 0:
            max_att = int(budget_max)

        fed_mgr = self._get_federation_manager()
        cfg_kwargs: dict[str, Any] = {
            "stream_type": str(payload.get("stream_type", "token")),
            "principal": Principal(
                user_id=str(payload.get("user_id", "alice")),
                role=str(payload.get("role", "finance_analyst")),
                org_id=str(payload.get("org_id", "org-us")),
                allow_cross_org=bool(payload.get("allow_cross_org", False)),
            ),
            "concept_id": payload.get("concept_id"),
            "execution_boundary": str(payload.get("execution_boundary", "read_only")),
            "allowed_tool_names": tuple(str(x) for x in (payload.get("allowed_tool_names") or ())),
            "max_chunks": int(payload.get("max_chunks", 1000)),
            "attention_budget": attention_budget,
            "max_attention_units": int(max_att) if max_att is not None else None,
            "delegation_chain": payload.get("delegation_chain"),
            "delegation_manager": self._get_delegation_manager(),
            "claim_crl": fed_mgr.claim_crl,
            "redact_pii": bool(payload.get("redact_pii", True)),
            "enforce_attestation": bool(payload.get("enforce_attestation", True)),
            "actuator_bounds": payload.get("actuator_bounds"),
            "traceparent": trace.traceparent,
        }
        if payload.get("stream_id"):
            cfg_kwargs["stream_id"] = str(payload["stream_id"])
        config = StreamGuardConfig(**cfg_kwargs)
        repo = self._stp_repo or _resolve_semantic_trust_plane_repo()
        return StreamingSemanticGuard(
            config,
            repo_root=repo,
            ledger=self._get_semantic_ledger(),
            signer=self._get_ed25519_key_pair(),
        )

    def _verify_streaming_receipt_if_available(
        self, receipt_dict: dict[str, Any] | None
    ) -> tuple[bool | None, str | None]:
        if not isinstance(receipt_dict, dict) or not receipt_dict.get("signature_b64"):
            return None, None
        try:
            _resolve_semantic_trust_plane_repo()
            from semantic_trust_plane.streaming_guard import verify_streaming_receipt
        except ModuleNotFoundError:
            return None, None
        ok, msg = verify_streaming_receipt(receipt_dict)
        return ok, msg

    async def stream_govern_events(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Atomically dispatch POST /v1/stream/govern to remote STP or local StreamingSemanticGuard."""
        req_data = dict(payload)
        upstream_headers = trace.propagation_headers(auth.tenant_id)
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()

        committed_remote = False
        saw_done = False
        last_stream_id: str | None = None
        terminal_status = "COMPLETED"
        chunk_count = 0
        last_receipt: dict[str, Any] | None = None

        def _process_remote_event(
            name: str, raw_obj: dict[str, Any]
        ) -> tuple[str, dict[str, Any]]:
            nonlocal saw_done, last_stream_id, terminal_status, chunk_count, last_receipt
            if name == "done":
                saw_done = True
            if raw_obj.get("stream_id"):
                last_stream_id = str(raw_obj["stream_id"])
            if name == "chunk":
                chunk_count += 1
                if raw_obj.get("action") == "ABORT" and raw_obj.get("abort_status"):
                    terminal_status = str(raw_obj["abort_status"])
            elif name == "circuit_breaker" and raw_obj.get("abort_status"):
                terminal_status = str(raw_obj["abort_status"])
            elif name == "receipt_checkpoint":
                if raw_obj.get("status"):
                    terminal_status = str(raw_obj["status"])
                ok, ver_msg = self._verify_streaming_receipt_if_available(raw_obj)
                if ok is not None:
                    raw_obj = {
                        **raw_obj,
                        "verified": ok,
                        "verification_message": ver_msg,
                    }
                last_receipt = raw_obj

            enriched = {
                **raw_obj,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "mode": "remote",
            }
            return name, enriched

        try:
            async for ev in stp.astream_govern(
                chunks=req_data.get("chunks") or [],
                stream_type=str(req_data.get("stream_type", "token")),
                stream_id=req_data.get("stream_id"),
                user_id=str(req_data.get("user_id", "alice")),
                role=str(req_data.get("role", "finance_analyst")),
                org_id=str(req_data.get("org_id", "org-us")),
                allow_cross_org=bool(req_data.get("allow_cross_org", False)),
                concept_id=req_data.get("concept_id"),
                execution_boundary=str(req_data.get("execution_boundary", "read_only")),
                allowed_tool_names=req_data.get("allowed_tool_names") or [],
                max_chunks=int(req_data.get("max_chunks", 1000)),
                max_attention_units=req_data.get("max_attention_units"),
                attention_budget_max=req_data.get("attention_budget_max"),
                delegation_chain=req_data.get("delegation_chain"),
                redact_pii=bool(req_data.get("redact_pii", True)),
                enforce_attestation=bool(req_data.get("enforce_attestation", True)),
                actuator_bounds=req_data.get("actuator_bounds"),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=upstream_headers,
            ):
                if not committed_remote:
                    committed_remote = True
                    yield (
                        "trace_started",
                        {
                            "trace_id": trace.trace_id,
                            "request_id": trace.request_id,
                            "traceparent": trace.traceparent,
                            "tenant_id": auth.tenant_id,
                            "mesh_hop": "hop-6-semantic-trust-plane",
                            "mesh_tenant_id": auth.tenant_id,
                            "mode": "remote",
                            "stream_type": str(req_data.get("stream_type", "token")),
                        },
                    )
                yield _process_remote_event(ev.event, dict(ev.data))

            if not committed_remote:
                committed_remote = True
                yield (
                    "trace_started",
                    {
                        "trace_id": trace.trace_id,
                        "request_id": trace.request_id,
                        "traceparent": trace.traceparent,
                        "tenant_id": auth.tenant_id,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "remote",
                        "stream_type": str(req_data.get("stream_type", "token")),
                    },
                )
            self.metrics.record_audit_event(
                auth.tenant_id,
                f"semantic_stream_{terminal_status.lower()}",
            )
            if not saw_done:
                yield (
                    "done",
                    {
                        "stream_id": last_stream_id,
                        "stream_type": str(req_data.get("stream_type", "token")),
                        "status": terminal_status,
                        "chunk_count": chunk_count,
                        "receipt": last_receipt,
                        "trace_id": trace.trace_id,
                        "request_id": trace.request_id,
                        "traceparent": trace.traceparent,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "remote",
                    },
                )
            return
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code >= 500 or status_code in (404, 501)) and self._has_local_stp_fallback():
                pass
            else:
                err_json = dict(exc.body)  # type: ignore[attr-defined]
                committed_remote = True
                yield (
                    "trace_started",
                    {
                        "trace_id": trace.trace_id,
                        "request_id": trace.request_id,
                        "traceparent": trace.traceparent,
                        "tenant_id": auth.tenant_id,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "remote",
                        "stream_type": str(req_data.get("stream_type", "token")),
                    },
                )
                yield (
                    "error",
                    {
                        "status_code": status_code,
                        **err_json,
                        "trace_id": trace.trace_id,
                        "traceparent": trace.traceparent,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "remote",
                    },
                )
                yield (
                    "done",
                    {
                        "status": "ERROR",
                        "status_code": status_code,
                        "trace_id": trace.trace_id,
                        "request_id": trace.request_id,
                        "traceparent": trace.traceparent,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "remote",
                    },
                )
                return
        except httpx.HTTPError:
            if committed_remote or not self._has_local_stp_fallback():
                raise

        guard = self._build_local_stream_guard(trace=trace, payload=req_data)
        yield (
            "trace_started",
            {
                "trace_id": trace.trace_id,
                "request_id": trace.request_id,
                "traceparent": trace.traceparent,
                "tenant_id": auth.tenant_id,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "mode": "local_fallback",
                "stream_id": guard.stream_id,
                "stream_type": guard.config.stream_type,
            },
        )
        yield (
            "stream_started",
            {
                "stream_id": guard.stream_id,
                "stream_type": guard.config.stream_type,
                "execution_boundary": guard.config.execution_boundary,
                "concept_id": guard.config.concept_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "mode": "local_fallback",
            },
        )

        chunks = list(req_data.get("chunks") or [])
        async for res in guard.intercept_stream(chunks):
            yield (
                "chunk",
                {
                    **res.to_dict(),
                    "trace_id": trace.trace_id,
                    "traceparent": trace.traceparent,
                    "mesh_hop": "hop-6-semantic-trust-plane",
                    "mesh_tenant_id": auth.tenant_id,
                    "mode": "local_fallback",
                },
            )
            if res.action == "ABORT":
                yield (
                    "circuit_breaker",
                    {
                        "stream_id": guard.stream_id,
                        "seq": res.seq,
                        "abort_status": res.abort_status,
                        "abort_reason": res.abort_reason,
                        "violations": list(res.violations),
                        "trace_id": trace.trace_id,
                        "traceparent": trace.traceparent,
                        "mesh_hop": "hop-6-semantic-trust-plane",
                        "mesh_tenant_id": auth.tenant_id,
                        "mode": "local_fallback",
                    },
                )

        receipt = guard.finalize()
        receipt_dict = receipt.to_dict()
        ok, ver_msg = self._verify_streaming_receipt_if_available(receipt_dict)
        yield (
            "receipt_checkpoint",
            {
                **receipt_dict,
                "verified": ok,
                "verification_message": ver_msg,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "mode": "local_fallback",
            },
        )
        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_stream_{receipt.status.lower()}",
        )
        yield (
            "done",
            {
                "stream_id": receipt.stream_id,
                "stream_type": receipt.stream_type,
                "status": receipt.status,
                "chunk_count": receipt.chunk_count,
                "accepted_chunks": receipt.accepted_chunks,
                "redacted_chunks": receipt.redacted_chunks,
                "total_pii_redactions": receipt.total_pii_redactions,
                "chunk_merkle_root": receipt.chunk_merkle_root,
                "verified": ok,
                "receipt": receipt_dict,
                "trace_id": trace.trace_id,
                "request_id": trace.request_id,
                "traceparent": trace.traceparent,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "mode": "local_fallback",
            },
        )

    async def govern_stream_sync(
        self,
        *,
        auth: AuthContext,
        trace: TraceContext,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Non-SSE JSON execution of POST /v1/stream/govern with remote proxy + local fallback."""
        req_data = {**payload, "stream": False}
        t0 = time.perf_counter()
        stp = self._get_trustplane_client()
        trust_err_cls = self._sdk_error_cls()
        headers = trace.propagation_headers(auth.tenant_id)
        remote_status: int | None = None
        remote_body_out: dict[str, Any] | None = None
        try:
            res = await stp.astream_govern_sync(
                chunks=req_data.get("chunks") or [],
                stream_type=str(req_data.get("stream_type", "token")),
                stream_id=req_data.get("stream_id"),
                user_id=str(req_data.get("user_id", "alice")),
                role=str(req_data.get("role", "finance_analyst")),
                org_id=str(req_data.get("org_id", "org-us")),
                allow_cross_org=bool(req_data.get("allow_cross_org", False)),
                concept_id=req_data.get("concept_id"),
                execution_boundary=str(req_data.get("execution_boundary", "read_only")),
                allowed_tool_names=req_data.get("allowed_tool_names") or [],
                max_chunks=int(req_data.get("max_chunks", 1000)),
                max_attention_units=req_data.get("max_attention_units"),
                attention_budget_max=req_data.get("attention_budget_max"),
                delegation_chain=req_data.get("delegation_chain"),
                redact_pii=bool(req_data.get("redact_pii", True)),
                enforce_attestation=bool(req_data.get("enforce_attestation", True)),
                actuator_bounds=req_data.get("actuator_bounds"),
                traceparent=trace.traceparent,
                tenant_id=auth.tenant_id,
                headers=headers,
            )
            remote_status = 200
            remote_body_out = res.model_dump(exclude_unset=True, by_alias=True)
        except trust_err_cls as exc:
            status_code = exc.status_code  # type: ignore[attr-defined]
            if (status_code < 500 and status_code not in (404, 501)) or not self._has_local_stp_fallback():
                remote_status = status_code
                remote_body_out = dict(exc.body)  # type: ignore[attr-defined]
        except httpx.HTTPError:
            if not self._has_local_stp_fallback():
                raise

        if remote_status is not None and remote_body_out is not None:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            body = remote_body_out
            receipt_dict = body.get("receipt") if isinstance(body.get("receipt"), dict) else None
            ok, ver_msg = self._verify_streaming_receipt_if_available(receipt_dict)
            out = {
                **body,
                "mesh_hop": "hop-6-semantic-trust-plane",
                "mesh_tenant_id": auth.tenant_id,
                "trace_id": trace.trace_id,
                "traceparent": trace.traceparent,
                "hop_latency_ms": latency_ms,
                "mode": "remote",
            }
            if ok is not None:
                out["verified"] = ok
                out["verification_message"] = ver_msg
            return remote_status, out

        guard = self._build_local_stream_guard(trace=trace, payload=req_data)
        chunks_out: list[dict[str, Any]] = []
        async for res in guard.intercept_stream(list(req_data.get("chunks") or [])):
            chunks_out.append(res.to_dict())
        receipt = guard.finalize()
        receipt_dict = receipt.to_dict()
        ok, ver_msg = self._verify_streaming_receipt_if_available(receipt_dict)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.metrics.record_audit_event(
            auth.tenant_id,
            f"semantic_stream_{receipt.status.lower()}",
        )
        return 200, {
            "chunks": chunks_out,
            "receipt": receipt_dict,
            "verified": ok,
            "verification_message": ver_msg,
            "mesh_hop": "hop-6-semantic-trust-plane",
            "mesh_tenant_id": auth.tenant_id,
            "trace_id": trace.trace_id,
            "traceparent": trace.traceparent,
            "hop_latency_ms": latency_ms,
            "mode": "local_fallback",
        }
