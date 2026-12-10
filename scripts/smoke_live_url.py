"""Standalone smoke test CLI for any live AI Platform Mesh deployment.

Usage:
    python scripts/smoke_live_url.py --base-url https://ai-platform-mesh.fly.dev
    python scripts/smoke_live_url.py --base-url http://127.0.0.1:8080 --api-key mesh-key-alpha-dev
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx


@dataclass
class CheckResult:
    name: str
    method: str
    path: str
    passed: bool
    status_code: int | None
    latency_ms: float
    detail: str


def _probe(
    client: httpx.Client,
    *,
    name: str,
    method: str,
    path: str,
    validator: Any,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
) -> CheckResult:
    t0 = time.perf_counter()
    try:
        resp = client.request(method, path, headers=headers, json=json_body)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        ok, detail = validator(resp)
        return CheckResult(
            name=name,
            method=method,
            path=path,
            passed=ok,
            status_code=resp.status_code,
            latency_ms=elapsed_ms,
            detail=detail,
        )
    except Exception as exc:  # pragma: no cover - network failure path
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return CheckResult(
            name=name,
            method=method,
            path=path,
            passed=False,
            status_code=None,
            latency_ms=elapsed_ms,
            detail=f"{type(exc).__name__}: {exc}",
        )


def _validate_health(resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code != 200:
        return False, f"expected HTTP 200, got {resp.status_code}"
    data = resp.json()
    if data.get("status") != "ok":
        return False, f"unexpected health payload: {data}"
    return True, f"service={data.get('service')} version={data.get('version')}"


def _validate_overview(resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code != 200:
        return False, f"expected HTTP 200, got {resp.status_code}"
    data = resp.json()
    if not isinstance(data, dict) or not any(
        k in data for k in ("what_this_does_not_show", "stations", "services", "headline")
    ):
        return False, f"missing expected overview keys: {list(data.keys())[:8]}"
    return True, f"keys={len(data)}"


def _validate_metrics(resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code != 200:
        return False, f"expected HTTP 200, got {resp.status_code}"
    body = resp.text
    if "platform_mesh_" not in body and "# HELP" not in body:
        return False, "missing Prometheus metric families in /metrics"
    lines = [ln for ln in body.splitlines() if ln and not ln.startswith("#")]
    return True, f"samples={len(lines)}"


def _validate_root(resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code != 200:
        return False, f"expected HTTP 200, got {resp.status_code}"
    ctype = resp.headers.get("content-type", "")
    if "text/html" not in ctype.lower() and "<html" not in resp.text.lower():
        return False, f"expected HTML response, got content-type={ctype!r}"
    return True, f"bytes={len(resp.content)}"


def _validate_execute(resp: httpx.Response) -> tuple[bool, str]:
    if resp.status_code not in (200, 403):
        return False, f"expected HTTP 200 or 403, got {resp.status_code}"
    data = resp.json()
    if "trace_id" not in data and "outcome" not in data:
        return False, f"missing trace_id/outcome in execute response: {list(data.keys())[:8]}"
    return True, f"outcome={data.get('outcome')} trace_id={str(data.get('trace_id', ''))[:12]}"


def _is_loopback(url: str) -> bool:
    host = (httpx.URL(url).host or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def run_smoke_checks(
    base_url: str,
    *,
    api_key: str | None = None,
    workflow: str = "rag",
    prompt: str = "What is the sign convention of SQLite FTS5 bm25() scores?",
    timeout: float = 15.0,
    client: httpx.Client | None = None,
) -> list[CheckResult]:
    """Run all public (and optional authenticated) smoke checks against base_url."""
    normalized = base_url.rstrip("/")
    own_client = client is None
    http = client or httpx.Client(
        base_url=normalized,
        timeout=timeout,
        follow_redirects=True,
        trust_env=not _is_loopback(normalized),
    )

    try:
        results: list[CheckResult] = [
            _probe(http, name="health", method="GET", path="/health", validator=_validate_health),
            _probe(
                http,
                name="overview",
                method="GET",
                path="/v1/mesh/overview",
                validator=_validate_overview,
            ),
            _probe(
                http,
                name="metrics",
                method="GET",
                path="/metrics",
                validator=_validate_metrics,
            ),
            _probe(http, name="studio_ui", method="GET", path="/", validator=_validate_root),
        ]

        if api_key:
            results.append(
                _probe(
                    http,
                    name="execute",
                    method="POST",
                    path="/v1/mesh/execute",
                    headers={"X-API-Key": api_key},
                    json_body={"prompt": prompt, "workflow": workflow},
                    validator=_validate_execute,
                )
            )
        return results
    finally:
        if own_client:
            http.close()


def format_report(base_url: str, results: list[CheckResult]) -> str:
    passed = sum(1 for r in results if r.passed)
    total = len(results)
    lines = [
        f"AI Platform Mesh Smoke Check -> {base_url}",
        "-" * 76,
        f"{'CHECK':<14} {'STATUS':<6} {'HTTP':<6} {'LATENCY':>10}  DETAIL",
        "-" * 76,
    ]
    for r in results:
        tag = "PASS" if r.passed else "FAIL"
        code = str(r.status_code) if r.status_code is not None else "ERR"
        lines.append(f"{r.name:<14} {tag:<6} {code:<6} {r.latency_ms:>8.2f}ms  {r.detail}")
    lines.append("-" * 76)
    lines.append(f"Summary: {passed}/{total} checks passed")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Smoke test a live AI Platform Mesh deployment URL."
    )
    parser.add_argument(
        "--base-url",
        required=True,
        help="Deployed base URL (e.g. https://ai-platform-mesh.fly.dev)",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Optional X-API-Key to also probe POST /v1/mesh/execute",
    )
    parser.add_argument(
        "--workflow",
        default="rag",
        choices=["rag", "clinical", "chat"],
        help="Workflow for optional /v1/mesh/execute probe (default: rag)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=15.0,
        help="Per-request timeout in seconds (default: 15.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output instead of table",
    )
    args = parser.parse_args(argv)

    results = run_smoke_checks(
        args.base_url,
        api_key=args.api_key,
        workflow=args.workflow,
        timeout=args.timeout,
    )
    all_passed = all(r.passed for r in results)

    if args.as_json:
        print(
            json.dumps(
                {
                    "base_url": args.base_url,
                    "all_passed": all_passed,
                    "checks": [asdict(r) for r in results],
                },
                indent=2,
            )
        )
    else:
        print(format_report(args.base_url, results))

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
