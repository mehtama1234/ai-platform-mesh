"""Configuration model and environment loader for AI Platform Mesh."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class TenantPolicy:
    """Per-tenant authentication and rate-limit configuration."""

    tenant_id: str
    display_name: str
    api_key: str
    tier: str = "standard"
    rate_limit_rpm: int = 120
    allowed_workflows: tuple[str, ...] = ("rag", "clinical", "chat", "flywheel", "semantic")


def default_tenants() -> dict[str, TenantPolicy]:
    """Built-in deterministic local dev tenants (overridable via PLATFORM_MESH_TENANTS_JSON)."""
    return {
        "tenant-alpha": TenantPolicy(
            tenant_id="tenant-alpha",
            display_name="Alpha Research Org",
            api_key=os.getenv("PLATFORM_MESH_ALPHA_KEY", "mesh-key-alpha-dev"),
            tier="enterprise",
            rate_limit_rpm=300,
        ),
        "tenant-clinical": TenantPolicy(
            tenant_id="tenant-clinical",
            display_name="Clinical Operations Unit",
            api_key=os.getenv("PLATFORM_MESH_CLINICAL_KEY", "mesh-key-clinical-dev"),
            tier="regulated",
            rate_limit_rpm=240,
        ),
        "tenant-sandbox": TenantPolicy(
            tenant_id="tenant-sandbox",
            display_name="Sandbox Tenant",
            api_key=os.getenv("PLATFORM_MESH_SANDBOX_KEY", "mesh-key-sandbox-dev"),
            tier="standard",
            rate_limit_rpm=60,
        ),
    }


@dataclass
class MeshConfig:
    """Runtime settings for the 6-hop platform mesh."""

    trustplane_url: str = "http://127.0.0.1:8001"
    inferlens_url: str = "http://127.0.0.1:8002"
    vericite_url: str = "http://127.0.0.1:8003"
    clinical_url: str = "http://127.0.0.1:8004"
    dataforge_url: str = "http://127.0.0.1:8005"
    semantic_url: str = "http://127.0.0.1:8006"
    primary_upstream_url: str | None = None
    mesh_mode: str = "http"

    database_url: str = "sqlite:///platform_mesh.sqlite"
    jwt_secret: str = "platform-mesh-dev-jwt-secret-rotate-in-prod"
    jwt_ttl_seconds: int = 3600
    request_timeout_seconds: float = 15.0
    max_retries: int = 1
    retry_backoff_seconds: float = 0.05
    migrations_dir: str = str(Path(__file__).resolve().parents[2] / "migrations")
    static_dir: str = str(Path(__file__).resolve().parents[2] / "static")
    tenants: dict[str, TenantPolicy] = field(default_factory=default_tenants)

    @classmethod
    def from_env(cls) -> MeshConfig:
        tenants = default_tenants()
        raw_tenants = os.getenv("PLATFORM_MESH_TENANTS_JSON")
        if raw_tenants:
            parsed = json.loads(raw_tenants)
            tenants = {}
            for item in parsed:
                policy = TenantPolicy(
                    tenant_id=item["tenant_id"],
                    display_name=item.get("display_name", item["tenant_id"]),
                    api_key=item["api_key"],
                    tier=item.get("tier", "standard"),
                    rate_limit_rpm=int(item.get("rate_limit_rpm", 120)),
                    allowed_workflows=tuple(
                        item.get(
                            "allowed_workflows",
                            ("rag", "clinical", "chat", "flywheel", "semantic"),
                        )
                    ),
                )
                tenants[policy.tenant_id] = policy

        return cls(
            trustplane_url=os.getenv("TRUSTPLANE_URL", "http://127.0.0.1:8001").rstrip("/"),
            inferlens_url=os.getenv("INFERLENS_URL", "http://127.0.0.1:8002").rstrip("/"),
            vericite_url=os.getenv("VERICITE_URL", "http://127.0.0.1:8003").rstrip("/"),
            clinical_url=os.getenv("CLINICAL_URL", "http://127.0.0.1:8004").rstrip("/"),
            dataforge_url=os.getenv("DATAFORGE_URL", "http://127.0.0.1:8005").rstrip("/"),
            semantic_url=os.getenv("SEMANTIC_URL", "http://127.0.0.1:8006").rstrip("/"),
            primary_upstream_url=(
                os.getenv("PRIMARY_UPSTREAM_URL", "").rstrip("/") or None
            ),
            mesh_mode=(os.getenv("PLATFORM_MESH_MODE", "http").strip().lower() or "http"),
            database_url=os.getenv("DATABASE_URL", "sqlite:///platform_mesh.sqlite"),
            jwt_secret=os.getenv(
                "PLATFORM_MESH_JWT_SECRET", "platform-mesh-dev-jwt-secret-rotate-in-prod"
            ),
            jwt_ttl_seconds=int(os.getenv("PLATFORM_MESH_JWT_TTL_SECONDS", "3600")),
            request_timeout_seconds=float(os.getenv("PLATFORM_MESH_TIMEOUT_SECONDS", "15.0")),
            max_retries=int(os.getenv("PLATFORM_MESH_MAX_RETRIES", "1")),
            retry_backoff_seconds=float(os.getenv("PLATFORM_MESH_RETRY_BACKOFF_SECONDS", "0.05")),
            tenants=tenants,
        )
