"""CLI entrypoints for AI Platform Mesh: serve, e2e, and verify-receipt."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import uvicorn

from platform_mesh.api import create_app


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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
