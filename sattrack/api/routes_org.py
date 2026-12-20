"""
SatTrack — Multi-Tenant Organization CRUD, Asset Management, API Keys & Integration Health

All routes are strictly scoped to the caller's TenantContext and execute inside
tenant_tx() so PostgreSQL Row-Level Security (RLS) is enforced on every query.
"""
from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import (
    TenantContext,
    VALID_ROLES,
    get_tenant_context,
    hash_api_key,
    require_role,
    tenant_tx,
)

router = APIRouter(prefix="/v1", tags=["Organization"])


# ── Schemas ───────────────────────────────────────────────────────────────────

class OrgUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    primary_color: str | None = Field(default=None, max_length=24)
    logo_object_key: str | None = Field(default=None, max_length=255)


class SatelliteCreate(BaseModel):
    norad_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=120)
    orbital_slot_deg_east: float | None = Field(default=None, ge=-180, le=180)
    bus: str | None = None
    band_specs: dict[str, Any] = Field(default_factory=dict)


class TeleportCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    country: str | None = Field(default=None, max_length=4)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    itu_rain_zone: str | None = None
    rain_rate_001_mmh: float = Field(default=15.0, ge=0, le=300)
    antenna_presets: list[dict[str, Any]] = Field(default_factory=list)


class LinkBudgetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    inputs: dict[str, Any]
    outputs: dict[str, Any]


class MemberRoleUpdate(BaseModel):
    role: str


class InvitationCreate(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: str = Field(default="management")


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["read"])


# ── Organization Profile ──────────────────────────────────────────────────────

@router.get("/org")
def get_org(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, slug, name, logo_object_key, primary_color, data_region,
                       plan_tier, enabled_modules, created_at
                FROM public.organizations
                WHERE id = %s
                """,
                (ctx.org_id,),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {
        "id": str(row[0]),
        "slug": row[1],
        "name": row[2],
        "logo_object_key": row[3],
        "primary_color": row[4],
        "data_region": row[5],
        "plan_tier": str(row[6]),
        "enabled_modules": list(row[7] or []),
        "created_at": row[8].isoformat() if row[8] else None,
        "current_role": ctx.role,
    }


@router.patch("/org")
def update_org(
    payload: OrgUpdate,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    set_clause = ", ".join(f"{col} = %s" for col in updates.keys())
    params = list(updates.values()) + [ctx.org_id]
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE public.organizations SET {set_clause} WHERE id = %s RETURNING id, name, primary_color, logo_object_key",
                params,
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Organization not found")
    return {
        "id": str(row[0]),
        "name": row[1],
        "primary_color": row[2],
        "logo_object_key": row[3],
    }


# ── Tenant Satellites ─────────────────────────────────────────────────────────

@router.get("/org/satellites")
def list_org_satellites(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, norad_id, name, orbital_slot_deg_east, bus, band_specs, created_at
                FROM public.org_satellites ORDER BY name ASC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "norad_id": r[1],
                "name": r[2],
                "orbital_slot_deg_east": r[3],
                "bus": r[4],
                "band_specs": r[5],
                "created_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/satellites", status_code=201)
def create_org_satellite(
    payload: SatelliteCreate,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_satellites (org_id, norad_id, name, orbital_slot_deg_east, bus, band_specs)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, norad_id, name, orbital_slot_deg_east, bus
                """,
                (ctx.org_id, payload.norad_id, payload.name, payload.orbital_slot_deg_east, payload.bus, payload.band_specs),
            )
            row = cur.fetchone()
    return {"id": str(row[0]), "norad_id": row[1], "name": row[2], "orbital_slot_deg_east": row[3], "bus": row[4]}


@router.delete("/org/satellites/{sat_id}")
def delete_org_satellite(
    sat_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_satellites WHERE id = %s RETURNING id", (sat_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Satellite not found")
    return {"deleted": True, "id": sat_id}


# ── Tenant Teleports ──────────────────────────────────────────────────────────

@router.get("/org/teleports")
def list_org_teleports(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, country, ST_Y(location::geometry), ST_X(location::geometry),
                       itu_rain_zone, rain_rate_001_mmh, antenna_presets, created_at
                FROM public.org_teleports ORDER BY name ASC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "name": r[1],
                "country": r[2],
                "lat": r[3],
                "lon": r[4],
                "itu_rain_zone": r[5],
                "rain_rate_001_mmh": r[6],
                "antenna_presets": r[7],
                "created_at": r[8].isoformat() if r[8] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/teleports", status_code=201)
def create_org_teleport(
    payload: TeleportCreate,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_teleports
                  (org_id, name, country, location, itu_rain_zone, rain_rate_001_mmh, antenna_presets)
                VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, %s)
                RETURNING id, name, country
                """,
                (
                    ctx.org_id,
                    payload.name,
                    payload.country,
                    payload.lon,
                    payload.lat,
                    payload.itu_rain_zone,
                    payload.rain_rate_001_mmh,
                    payload.antenna_presets,
                ),
            )
            row = cur.fetchone()
    return {"id": str(row[0]), "name": row[1], "country": row[2], "lat": payload.lat, "lon": payload.lon}


@router.delete("/org/teleports/{teleport_id}")
def delete_org_teleport(
    teleport_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_teleports WHERE id = %s RETURNING id", (teleport_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Teleport not found")
    return {"deleted": True, "id": teleport_id}


# ── Saved Link Budgets ────────────────────────────────────────────────────────

@router.get("/org/link-budgets")
def list_link_budgets(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, version, inputs, outputs, share_token, created_at, updated_at
                FROM public.link_budgets ORDER BY updated_at DESC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "name": r[1],
                "version": r[2],
                "inputs": r[3],
                "outputs": r[4],
                "share_token": r[5],
                "created_at": r[6].isoformat() if r[6] else None,
                "updated_at": r[7].isoformat() if r[7] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/link-budgets", status_code=201)
def create_link_budget(
    payload: LinkBudgetCreate,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops", "commercial"})),
) -> dict:
    share_token = secrets.token_urlsafe(16)
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.link_budgets (org_id, name, version, inputs, outputs, share_token, created_by)
                VALUES (%s, %s, 1, %s, %s, %s, %s)
                RETURNING id, name, version, share_token, created_at
                """,
                (ctx.org_id, payload.name, payload.inputs, payload.outputs, share_token, ctx.user_id),
            )
            row = cur.fetchone()
    return {
        "id": str(row[0]),
        "name": row[1],
        "version": row[2],
        "share_token": row[3],
        "created_at": row[4].isoformat() if row[4] else None,
    }


@router.delete("/org/link-budgets/{budget_id}")
def delete_link_budget(
    budget_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops", "commercial"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.link_budgets WHERE id = %s RETURNING id", (budget_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Link budget not found")
    return {"deleted": True, "id": budget_id}


# ── Members & Invitations ─────────────────────────────────────────────────────

@router.get("/org/members")
def list_org_members(ctx: TenantContext = Depends(require_role({"admin"}))) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, user_id, email, role, status, created_at
                FROM public.org_members ORDER BY created_at ASC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "user_id": str(r[1]),
                "email": r[2],
                "role": str(r[3]),
                "status": r[4],
                "created_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ]
    }


@router.patch("/org/members/{member_id}")
def update_org_member(
    member_id: str,
    payload: MemberRoleUpdate,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    if payload.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{payload.role}'")
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.org_members SET role = %s WHERE id = %s RETURNING id, email, role",
                (payload.role, member_id),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Member not found")
    return {"id": str(row[0]), "email": row[1], "role": str(row[2])}


@router.delete("/org/members/{member_id}")
def delete_org_member(
    member_id: str,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_members WHERE id = %s RETURNING id", (member_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Member not found")
    return {"deleted": True, "id": member_id}


@router.get("/org/invitations")
def list_invitations(ctx: TenantContext = Depends(require_role({"admin"}))) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, email, role, expires_at, accepted_at, created_at
                FROM public.org_invitations ORDER BY created_at DESC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "email": r[1],
                "role": str(r[2]),
                "expires_at": r[3].isoformat() if r[3] else None,
                "accepted_at": r[4].isoformat() if r[4] else None,
                "created_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/invitations", status_code=201)
def create_invitation(
    payload: InvitationCreate,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    if payload.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{payload.role}'")
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_api_key(raw_token)
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_invitations (org_id, email, role, token_hash, expires_at, created_by)
                VALUES (%s, %s, %s, %s, NOW() + INTERVAL '7 days', %s)
                RETURNING id, email, role, expires_at
                """,
                (ctx.org_id, payload.email.strip().lower(), payload.role, token_hash, ctx.user_id),
            )
            row = cur.fetchone()
    return {
        "id": str(row[0]),
        "email": row[1],
        "role": str(row[2]),
        "expires_at": row[3].isoformat() if row[3] else None,
        "invite_token": raw_token,
    }


# ── API Keys ──────────────────────────────────────────────────────────────────

@router.get("/org/api-keys")
def list_api_keys(ctx: TenantContext = Depends(require_role({"admin"}))) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, key_prefix, scopes, last_used_at, revoked_at, created_at
                FROM public.org_api_keys ORDER BY created_at DESC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "name": r[1],
                "key_prefix": r[2],
                "scopes": list(r[3] or []),
                "last_used_at": r[4].isoformat() if r[4] else None,
                "revoked_at": r[5].isoformat() if r[5] else None,
                "created_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/api-keys", status_code=201)
def create_api_key(
    payload: ApiKeyCreate,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    raw_key = f"stk_live_{secrets.token_urlsafe(24)}"
    key_prefix = raw_key[:16]
    key_hash = hash_api_key(raw_key)
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_api_keys (org_id, name, key_prefix, key_hash, scopes, created_by)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, name, key_prefix, scopes, created_at
                """,
                (ctx.org_id, payload.name, key_prefix, key_hash, payload.scopes, ctx.user_id),
            )
            row = cur.fetchone()
    return {
        "id": str(row[0]),
        "name": row[1],
        "key_prefix": row[2],
        "scopes": list(row[3] or []),
        "api_key": raw_key,  # Returned ONCE at creation time
        "created_at": row[4].isoformat() if row[4] else None,
    }


@router.delete("/org/api-keys/{key_id}")
def revoke_api_key(
    key_id: str,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.org_api_keys SET revoked_at = NOW() WHERE id = %s AND revoked_at IS NULL RETURNING id",
                (key_id,),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Active API key not found")
    return {"revoked": True, "id": key_id}


# ── Honest Integration Health ─────────────────────────────────────────────────

@router.get("/integrations/health")
def integrations_health(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    providers = ("dataminer", "servicenow", "kestra", "webhook", "slack", "teams")
    configured: dict[str, dict[str, Any]] = {}
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT provider, enabled, last_health, last_checked
                FROM public.org_integrations
                """
            )
            for provider, enabled, last_health, last_checked in cur.fetchall():
                configured[provider] = {
                    "enabled": bool(enabled),
                    "status": (last_health or "degraded") if enabled else "not_configured",
                    "last_checked": last_checked.isoformat() if last_checked else None,
                }
    return {
        "integrations": [
            {
                "provider": p,
                "status": configured.get(p, {}).get("status", "not_configured"),
                "enabled": configured.get(p, {}).get("enabled", False),
                "last_checked": configured.get(p, {}).get("last_checked"),
            }
            for p in providers
        ]
    }
