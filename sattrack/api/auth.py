"""
SatTrack — Authentication & Multi-Tenant Authorization Helpers

Supports:
  1. tinai-auth HS256 JWT (TINAI_AUTH_JWT_SECRET, claims: sub, email, role, tenant_id, mfa_verified)
  2. Legacy Supabase HS256 JWT fallback (SUPABASE_JWT_SECRET, audience="authenticated")
  3. Scoped Organization API keys (X-API-Key header, SHA-256 hashed in org_api_keys)

FastAPI dependencies:
  - get_current_user()      → dict | raises HTTP 401
  - get_optional_user()     → dict | None
  - get_tenant_context()    → TenantContext | raises HTTP 401 (fail-closed)
  - require_role(roles)     → dependency raising HTTP 403 if role not permitted
"""
from __future__ import annotations

import hashlib
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

import jwt as pyjwt
from fastapi import APIRouter, Depends, Header, HTTPException

from db import client as db_client

logger = logging.getLogger(__name__)
router = APIRouter()

VALID_ROLES = {
    "admin",
    "management",
    "fleet_ops",
    "content_protection",
    "commercial",
    "compliance",
}


@dataclass(frozen=True)
class TenantContext:
    user_id: str | None
    email: str | None
    org_id: str
    role: str
    plan_tier: str
    auth_method: str  # "jwt" | "api_key"
    mfa_verified: bool = False


def hash_api_key(raw_key: str) -> str:
    """Deterministic SHA-256 hex hash for storing/looking up API keys."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _normalize_role(raw_role: str | None) -> str:
    if raw_role in VALID_ROLES:
        return str(raw_role)
    return "management"


def _verify_token(authorization: str | None) -> dict:
    """Decode and verify a Bearer JWT (tinai-auth first, Supabase fallback)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")

    token = authorization.removeprefix("Bearer ").strip()
    tinai_secret = os.environ.get("TINAI_AUTH_JWT_SECRET", "")
    supabase_secret = os.environ.get("SUPABASE_JWT_SECRET", "")

    if not tinai_secret and not supabase_secret:
        logger.error("Neither TINAI_AUTH_JWT_SECRET nor SUPABASE_JWT_SECRET is set")
        raise HTTPException(status_code=500, detail="Auth configuration error")

    if tinai_secret:
        try:
            claims = pyjwt.decode(
                token,
                tinai_secret,
                algorithms=["HS256"],
                options={"verify_aud": False},
            )
            claims["_issuer"] = "tinai-auth"
            return claims
        except pyjwt.PyJWTError as exc:
            logger.debug("tinai-auth JWT decode failed: %s", exc)
            if not supabase_secret:
                raise HTTPException(status_code=401, detail="Invalid or expired token")

    try:
        claims = pyjwt.decode(
            token,
            supabase_secret,
            algorithms=["HS256"],
            audience="authenticated",
        )
        claims["_issuer"] = "supabase"
        return claims
    except pyjwt.PyJWTError as exc:
        logger.debug("Supabase JWT decode failed: %s", exc)
        raise HTTPException(status_code=401, detail="Invalid or expired token")


@contextmanager
def tenant_tx(org_id: str, role: str, is_billing: bool = False):
    """Open a DB transaction with RLS transaction-local settings enforced."""
    with db_client._conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL app.current_org_id = %s", (str(org_id),))
            cur.execute("SET LOCAL app.current_user_role = %s", (str(role),))
            if is_billing:
                cur.execute("SET LOCAL app.is_billing_worker = 'true'")
        yield conn


def verify_api_key(x_api_key: str) -> TenantContext:
    """Validate an X-API-Key header against SHA-256 hashes in org_api_keys."""
    key_hash = hash_api_key(x_api_key.strip())
    with db_client._conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT k.id, k.org_id, o.plan_tier
                FROM public.org_api_keys k
                JOIN public.organizations o ON o.id = k.org_id
                WHERE k.key_hash = %s AND k.revoked_at IS NULL
                """,
                (key_hash,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Invalid or revoked API key")
            key_id, org_id, plan_tier = row
            cur.execute(
                "UPDATE public.org_api_keys SET last_used_at = NOW() WHERE id = %s",
                (key_id,),
            )
    return TenantContext(
        user_id=None,
        email=None,
        org_id=str(org_id),
        role="management",
        plan_tier=str(plan_tier),
        auth_method="api_key",
    )


def _resolve_org_from_claims(claims: dict) -> TenantContext:
    """Map JWT claims to a TenantContext, resolving organization slug/UUID."""
    sub = claims.get("sub")
    tenant_ref = claims.get("tenant_id") or claims.get("org_id")
    if not sub or not tenant_ref:
        raise HTTPException(status_code=401, detail="Token missing required tenant claims")

    role = _normalize_role(claims.get("role"))
    plan_tier = "free"
    org_id = str(tenant_ref)

    try:
        with db_client._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, plan_tier FROM public.organizations
                    WHERE id::text = %s OR slug = %s
                    LIMIT 1
                    """,
                    (str(tenant_ref), str(tenant_ref)),
                )
                row = cur.fetchone()
                if row:
                    org_id, plan_tier = str(row[0]), str(row[1])
    except Exception as exc:
        logger.debug("org lookup skipped: %s", exc)

    return TenantContext(
        user_id=str(sub),
        email=claims.get("email"),
        org_id=org_id,
        role=role,
        plan_tier=plan_tier,
        auth_method="jwt",
        mfa_verified=bool(claims.get("mfa_verified", False)),
    )


def get_current_user(authorization: str | None = Header(default=None)) -> dict:
    """FastAPI dependency — requires a valid JWT, else HTTP 401."""
    return _verify_token(authorization)


def get_optional_user(authorization: str | None = Header(default=None)) -> dict | None:
    """FastAPI dependency — returns None instead of raising 401 (public endpoints)."""
    if not authorization:
        return None
    try:
        return _verify_token(authorization)
    except HTTPException:
        return None


def get_tenant_context(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> TenantContext:
    """Fail-closed multi-tenant dependency accepting Bearer JWT or X-API-Key."""
    if x_api_key:
        return verify_api_key(x_api_key)
    claims = _verify_token(authorization)
    return _resolve_org_from_claims(claims)


def require_role(allowed_roles: set[str]) -> Callable[[TenantContext], TenantContext]:
    """Dependency factory enforcing RBAC roles on mutating/admin routes."""
    def _guard(ctx: TenantContext = Depends(get_tenant_context)) -> TenantContext:
        if ctx.role not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Role '{ctx.role}' is not permitted for this action",
            )
        return ctx
    return _guard


# ── /v1/auth/me ───────────────────────────────────────────────────────────────

@router.get("/v1/auth/me", tags=["Auth"])
def get_me(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    """Return the authenticated caller's tenant context."""
    return {
        "sub": ctx.user_id,
        "email": ctx.email,
        "org_id": ctx.org_id,
        "role": ctx.role,
        "plan_tier": ctx.plan_tier,
        "auth_method": ctx.auth_method,
        "mfa_verified": ctx.mfa_verified,
    }
