"""Hop 7: Glass-Box Mechanistic Control Plane integration for ai-platform-mesh.

Connects ai-platform-mesh directly to the sibling `mech-trust-os` repository for
residual-stream activation tapping, steering, circuit breaking, and Merkle-attested
MechanisticReceipts.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


def _ensure_mech_trust_os_on_path() -> Path:
    workspace_root = Path(__file__).resolve().parents[3]
    repo_src = workspace_root / "mech-trust-os" / "src"
    if repo_src.exists() and str(repo_src) not in sys.path:
        sys.path.insert(0, str(repo_src))
    return repo_src


class GlassBoxHopService:
    """Lazy-initialized Hop 7 Glass-Box service backed by mech-trust-os."""

    def __init__(self, signing_key: str = "mesh-glassbox-hop7-hmac-key") -> None:
        self._signing_key = signing_key
        self._initialized = False
        self._engine: Any = None
        self._policy: Any = None
        self._vault: Any = None

    def _init_runtime(self) -> None:
        if self._initialized:
            return
        _ensure_mech_trust_os_on_path()
        from mech_trust_os.cli import default_policy
        from mech_trust_os.kernel import (
            MerkleAuditVault,
            ProbeRuntime,
            ReferenceTransformer,
            SparseAutoencoder,
            SteeringEngine,
        )

        model = ReferenceTransformer(d_model=32, d_mlp=64, seed=42)
        registry = model.build_default_registry(layer_index=1)
        sae = SparseAutoencoder(d_model=model.d_model, n_latents=64, k=4, seed=7)
        runtime = ProbeRuntime(model=model, registry=registry, sae=sae)
        self._engine = SteeringEngine(runtime)
        self._policy = default_policy()
        self._vault = MerkleAuditVault(signing_key=self._signing_key)
        self._initialized = True

    def govern(
        self,
        *,
        prompt: str,
        output_text: str,
        tenant_id: str,
        trace_id: str,
    ) -> dict[str, Any]:
        self._init_runtime()
        from mech_trust_os.adapters.mesh_bridge import emit_inferlens_overhead_record

        res = self._engine.execute(prompt, self._policy)
        effective_out = (
            f"[ABORTED: {res.abort_code}]" if res.status == "ABORTED" else output_text
        )
        rec = self._vault.record(prompt, effective_out, res)
        return {
            "hop": "hop-7-glassbox",
            "tenant_id": tenant_id,
            "trace_id": trace_id,
            "status": res.status,
            "abort_code": res.abort_code,
            "policy_id": res.policy_id,
            "max_feature_deltas": res.max_feature_deltas,
            "interventions": rec.interventions,
            "receipt": rec.to_dict(),
            "inferlens_overhead": emit_inferlens_overhead_record(res),
        }

    def stream_frames(
        self,
        *,
        prompt: str,
        output_text: str,
        stream_id: str,
    ) -> list[str]:
        self._init_runtime()
        from mech_trust_os.adapters.mesh_bridge import emit_semantic_trust_sse_frames

        res = self._engine.execute(prompt, self._policy)
        effective_out = (
            f"[ABORTED: {res.abort_code}]" if res.status == "ABORTED" else output_text
        )
        rec = self._vault.record(prompt, effective_out, res)
        return emit_semantic_trust_sse_frames(res, rec, stream_id=stream_id)

    def vault_summary(self) -> dict[str, Any]:
        self._init_runtime()
        return self._vault.export_compliance_packet()
