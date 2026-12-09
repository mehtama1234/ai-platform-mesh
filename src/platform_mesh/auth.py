"""Multi-tenant API-key + HMAC-SHA256 JWT authenticator and sliding-window rate limiter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException

from platform_mesh.config import TenantPolicy


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


@dataclass(frozen=True)
class AuthContext:
    """Verified tenant identity attached to every mesh request."""

    tenant_id: str
    display_name: str
    tier: str
    auth_method: str  # "api_key" | "jwt"
    subject: str
    allowed_workflows: tuple[str, ...]
    rate_limit_rpm: int


class SlidingWindowRateLimiter:
    """Per-tenant 60-second sliding-window rate limiter."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self._window = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check_and_record(self, tenant_id: str, limit_rpm: int, now: float | None = None) -> tuple[bool, int]:
        ts = time.monotonic() if now is None else now
        cutoff = ts - self._window
        with self._lock:
            q = self._hits[tenant_id]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit_rpm:
                return False, 0
            q.append(ts)
            remaining = max(0, limit_rpm - len(q))
            return True, remaining


class TenantAuthenticator:
    """Verifies X-API-Key or Authorization: Bearer <HS256 JWT> and enforces tenant rate limits."""

    def __init__(
        self,
        tenants: dict[str, TenantPolicy],
        jwt_secret: str,
        jwt_ttl_seconds: int = 3600,
    ) -> None:
        self._tenants = dict(tenants)
        self._api_key_index = {t.api_key: t for t in tenants.values()}
        self._jwt_secret = jwt_secret.encode("utf-8")
        self._jwt_ttl_seconds = jwt_ttl_seconds
        self._rate_limiter = SlidingWindowRateLimiter(window_seconds=60.0)

    def issue_jwt(
        self,
        api_key: str,
        subject: str | None = None,
        ttl_seconds: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
        policy = self._api_key_index.get(api_key)
        if policy is None:
            raise HTTPException(status_code=401, detail="Invalid API key.")

        now = int(time.time())
        exp = now + (ttl_seconds or self._jwt_ttl_seconds)
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "iss": "ai-platform-mesh",
            "sub": subject or f"svc:{policy.tenant_id}",
            "tenant_id": policy.tenant_id,
            "tier": policy.tier,
            "workflows": list(policy.allowed_workflows),
            "iat": now,
            "exp": exp,
        }
        signing_input = f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode())}.{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode())}"
        sig = hmac.new(self._jwt_secret, signing_input.encode("ascii"), hashlib.sha256).digest()
        token = f"{signing_input}.{_b64url_encode(sig)}"
        return token, payload

    def verify_jwt(self, token: str) -> AuthContext:
        parts = token.strip().split(".")
        if len(parts) != 3:
            raise HTTPException(status_code=401, detail="Malformed JWT.")
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(self._jwt_secret, signing_input, hashlib.sha256).digest()
        try:
            provided_sig = _b64url_decode(sig_b64)
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=401, detail="Invalid JWT encoding.") from exc

        if not hmac.compare_digest(expected_sig, provided_sig):
            raise HTTPException(status_code=401, detail="Invalid JWT signature.")

        if int(payload.get("exp", 0)) < int(time.time()):
            raise HTTPException(status_code=401, detail="JWT expired.")

        tenant_id = str(payload.get("tenant_id", ""))
        policy = self._tenants.get(tenant_id)
        if policy is None:
            raise HTTPException(status_code=403, detail=f"Unknown tenant '{tenant_id}'.")

        return AuthContext(
            tenant_id=policy.tenant_id,
            display_name=policy.display_name,
            tier=policy.tier,
            auth_method="jwt",
            subject=str(payload.get("sub", policy.tenant_id)),
            allowed_workflows=policy.allowed_workflows,
            rate_limit_rpm=policy.rate_limit_rpm,
        )

    def authenticate(
        self,
        *,
        x_api_key: str | None = None,
        authorization: str | None = None,
        workflow: str | None = None,
        enforce_rate_limit: bool = True,
    ) -> tuple[AuthContext, int]:
        ctx: AuthContext | None = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
            ctx = self.verify_jwt(token)
        elif x_api_key:
            policy = self._api_key_index.get(x_api_key.strip())
            if policy is None:
                raise HTTPException(status_code=401, detail="Invalid X-API-Key.")
            ctx = AuthContext(
                tenant_id=policy.tenant_id,
                display_name=policy.display_name,
                tier=policy.tier,
                auth_method="api_key",
                subject=f"key:{policy.tenant_id}",
                allowed_workflows=policy.allowed_workflows,
                rate_limit_rpm=policy.rate_limit_rpm,
            )
        else:
            raise HTTPException(
                status_code=401,
                detail="Missing credentials. Provide X-API-Key or Authorization: Bearer <jwt>.",
            )

        if workflow and workflow not in ctx.allowed_workflows:
            raise HTTPException(
                status_code=403,
                detail=f"Tenant '{ctx.tenant_id}' is not authorized for workflow '{workflow}'.",
            )

        remaining = ctx.rate_limit_rpm
        if enforce_rate_limit:
            allowed, remaining = self._rate_limiter.check_and_record(
                ctx.tenant_id, ctx.rate_limit_rpm
            )
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail=f"Rate limit exceeded for tenant '{ctx.tenant_id}' ({ctx.rate_limit_rpm} req/min).",
                )
        return ctx, remaining
