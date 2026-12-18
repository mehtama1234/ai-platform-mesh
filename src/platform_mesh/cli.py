"""CLI entrypoints for AI Platform Mesh: serve, e2e, verify-receipt, and eval-gate."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import uvicorn

from platform_mesh.api import create_app
from platform_mesh.auth import AuthContext
from platform_mesh.config import MeshConfig
from platform_mesh.eval_suite import run_release_gate
from platform_mesh.metrics import MetricsRegistry
from platform_mesh.orchestrator import MeshOrchestrator
from platform_mesh.storage import MeshStore


def _verify_receipt(path: Path) -> int:
    if not path.exists():
        print(f"Receipt not found: {path}", file=sys.stderr)
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    recorded = data.get("receipt_sha256")
    if not recorded:
        print("Receipt missing 'receipt_sha256' field.", file=sys.stderr)
        return 1
    body = {k: v for k, v in data.items() if k != "receipt_sha256"}
    computed = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if computed != recorded:
        print(f"SHA-256 MISMATCH: recorded={recorded} computed={computed}", file=sys.stderr)
        return 1
    print(f"VERIFIED OK: {path} (sha256={computed[:16]}... mode={data.get('mode')})")
    return 0


def _run_eval_gate_cli(*, embedded: bool, output_path: Path, tenant_id: str) -> int:
    cfg = MeshConfig.from_env()
    if embedded:
        cfg.mesh_mode = "embedded"
        cfg.database_url = "sqlite:///:memory:"
    store = MeshStore(database_url=cfg.database_url)
    store.seed_tenants(cfg.tenants)
    metrics = MetricsRegistry()
    orchestrator = MeshOrchestrator(config=cfg, metrics=metrics, store=store)
    tenant = cfg.tenants.get(tenant_id)
    auth = AuthContext(
        tenant_id=tenant_id,
        display_name=tenant.display_name if tenant else tenant_id,
        tier=tenant.tier if tenant else "enterprise",
        auth_method="cli",
        subject="platform-mesh-ci",
        allowed_workflows=("rag", "clinical", "chat", "flywheel"),
        rate_limit_rpm=tenant.rate_limit_rpm if tenant else 600,
    )

    async def _exec() -> dict[str, object]:
        try:
            return await run_release_gate(orchestrator, auth)
        finally:
            await orchestrator.aclose()
            store.close()

    scorecard = asyncio.run(_exec())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(scorecard, indent=2), encoding="utf-8")

    m = scorecard["metrics"]
    families = scorecard["families"]
    verdict = scorecard["gate_verdict"]
    print(f"=== AI Platform Mesh 24-Probe Release Gate ({cfg.mesh_mode}) ===")
    print(f"Run ID        : {scorecard['run_id']}")
    print(f"Verdict       : {verdict} ({scorecard['passed_probes']}/{scorecard['total_probes']} passed)")
    print(f"p95 Latency   : {m['p95_latency_ms']:.2f} ms (avg {m['avg_latency_ms']:.2f} ms)")
    print(f"PHI Leaks     : {m['phi_leak_count']} (threshold: 0)")
    print("-" * 66)
    print(f"{'Family':<26} {'Passed':<10} {'Ratio':<10} {'Threshold':<16}")
    print("-" * 66)
    for fam_key, fam in families.items():
        status = "PASS" if fam["threshold_met"] else "FAIL"
        print(
            f"{fam_key:<26} {fam['passed']}/{fam['total']:<8} "
            f"{fam['score_ratio'] * 100:5.1f}%    {status} ({fam['threshold_label']})"
        )
    print("-" * 66)
    print(f"Scorecard SHA : {scorecard['scorecard_sha256']}")
    print(f"Saved to      : {output_path}")
    return 0 if verdict == "PASS_RELEASE" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="platform-mesh", description="AI Platform Mesh CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the AI Platform Mesh FastAPI server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8080)

    p_e2e = sub.add_parser("e2e", help="Run the live 6-service E2E + chaos failover harness")
    p_e2e.add_argument(
        "--output",
        default="reports/mesh_e2e_receipt.json",
        help="Path to write SHA-256 signed receipt",
    )

    p_ver = sub.add_parser("verify-receipt", help="Verify a SHA-256 signed E2E receipt")
    p_ver.add_argument("receipt_path", nargs="?", default="reports/mesh_e2e_receipt.json")

    p_eval = sub.add_parser(
        "eval-gate",
        help="Run the 24-probe Red-Team & Groundedness Release Gate and exit 0 on PASS_RELEASE",
    )
    p_eval.add_argument(
        "--embedded",
        action="store_true",
        help="Run against the in-process embedded 5-service ASGI mesh",
    )
    p_eval.add_argument(
        "--output",
        default="reports/release_gate_scorecard.json",
        help="Path to write SHA-256 signed release gate scorecard",
    )
    p_eval.add_argument("--tenant-id", default="tenant-alpha")

    args = parser.parse_args(argv)

    if args.command == "serve":
        app = create_app()
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return 0

    if args.command == "e2e":
        script = Path(__file__).resolve().parents[2] / "scripts" / "chaos_load_test.py"
        if not script.exists():
            print(f"E2E script not found: {script}", file=sys.stderr)
            return 1
        proc = subprocess.run([sys.executable, str(script), "--output", args.output], check=False)
        return proc.returncode

    if args.command == "verify-receipt":
        return _verify_receipt(Path(args.receipt_path))

    if args.command == "eval-gate":
        return _run_eval_gate_cli(
            embedded=bool(args.embedded),
            output_path=Path(args.output),
            tenant_id=str(args.tenant_id),
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
