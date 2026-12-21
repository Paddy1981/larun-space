"""
SatTrack — Phase 3 Enterprise Operator Routes:
  - Live Executive Dashboard SQL rollups
  - Server-side Integration BFF (ServiceNow, DataMiner, KESTRA — Vault-backed, fail-closed HTTP 412)
  - Guard (channel watchlists, piracy cases, DMCA notice builder)
  - Cap (transponders, contracts, live capacity/MRR summary)
  - Safe (compliance controls, framework templates, authenticated attribution)
  - SAML 2.0 SSO provider registry
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import TenantContext, get_tenant_context, require_role, tenant_tx
from api.routes_phase2 import validate_webhook_url

router = APIRouter(prefix="/v1", tags=["Phase 3 — Enterprise Operator"])


# ── Pure Helpers (unit-tested) ────────────────────────────────────────────────

COMPLIANCE_TEMPLATES: dict[str, list[dict[str, str]]] = {
    "ISO 27001": [
        {"control_code": "A.5.1", "title": "Policies for information security"},
        {"control_code": "A.5.15", "title": "Access control & RBAC review"},
        {"control_code": "A.8.24", "title": "Use of cryptography & Vault key management"},
        {"control_code": "A.5.24", "title": "Information security incident management"},
        {"control_code": "A.5.30", "title": "ICT readiness for business continuity"},
    ],
    "IEC 62443": [
        {"control_code": "SR 1.1", "title": "Human user identification & MFA on TT&C"},
        {"control_code": "SR 2.1", "title": "Authorization enforcement on ground segment OT"},
        {"control_code": "SR 5.1", "title": "Network segmentation (NMS VLAN isolation)"},
        {"control_code": "SR 6.1", "title": "Audit log accessibility & immutability"},
    ],
    "ISO 22301": [
        {"control_code": "8.2.2", "title": "Business impact analysis (RTO/RPO targets)"},
        {"control_code": "8.4", "title": "Business continuity & teleport failover plan"},
        {"control_code": "8.5", "title": "DR exercise & semi-annual testing program"},
    ],
    "WTA Tier 4": [
        {"control_code": "WTA-1", "title": "Redundant power & UPS load testing"},
        {"control_code": "WTA-2", "title": "RF uplink interference monitoring"},
        {"control_code": "WTA-3", "title": "Physical teleport entry & CCTV controls"},
    ],
    "IEC 61508": [
        {"control_code": "SIL-1", "title": "HPA RF safety interlock SIL assessment"},
        {"control_code": "SIL-2", "title": "Fire suppression release logic verification"},
    ],
}


def get_compliance_template(framework: str) -> list[dict[str, str]]:
    """Return starter compliance controls for a supported framework."""
    if framework not in COMPLIANCE_TEMPLATES:
        raise ValueError(f"Unsupported framework '{framework}'. Supported: {', '.join(COMPLIANCE_TEMPLATES.keys())}")
    return [dict(item) for item in COMPLIANCE_TEMPLATES[framework]]


def compute_capacity_summary(
    transponders: list[dict[str, Any]],
    contracts: list[dict[str, Any]],
    today: date | None = None,
) -> dict[str, Any]:
    """Compute live bandwidth utilization, MRR/ARR, and 90-day expiring contracts."""
    ref_day = today or date.today()
    cutoff = ref_day + timedelta(days=90)

    total_bw = sum(float(tp.get("bandwidth_mhz") or 0) for tp in transponders)
    allocated_bw = sum(float(tp.get("allocated_bw_mhz") or 0) for tp in transponders)
    util_pct = round((allocated_bw / total_bw) * 100.0, 2) if total_bw > 0 else 0.0

    mrr = 0.0
    expiring_90d: list[dict[str, Any]] = []
    for c in contracts:
        if c.get("status") != "active":
            continue
        mrr += float(c.get("monthly_usd") or 0)
        exp_raw = c.get("expiry_date")
        if exp_raw:
            exp_date = exp_raw if isinstance(exp_raw, date) else date.fromisoformat(str(exp_raw)[:10])
            if ref_day <= exp_date <= cutoff:
                expiring_90d.append(
                    {
                        "id": str(c.get("id", "")),
                        "customer_name": c.get("customer_name"),
                        "expiry_date": exp_date.isoformat(),
                        "monthly_usd": float(c.get("monthly_usd") or 0),
                    }
                )

    return {
        "total_bw_mhz": round(total_bw, 2),
        "allocated_bw_mhz": round(allocated_bw, 2),
        "utilization_pct": util_pct,
        "transponder_count": len(transponders),
        "active_contracts": sum(1 for c in contracts if c.get("status") == "active"),
        "mrr_usd": round(mrr, 2),
        "arr_usd": round(mrr * 12.0, 2),
        "expiring_within_90d": expiring_90d,
    }


def build_dmca_notice(case: dict[str, Any], org_name: str) -> str:
    """Build a structured DMCA / copyright infringement takedown notice."""
    return "\n".join(
        [
            "DMCA TAKEDOWN NOTICE",
            f"Rights Holder / Operator: {org_name}",
            f"Protected Channel: {case.get('channel_name', 'Unknown')}",
            f"Infringing Source URL: {case.get('source_url') or 'N/A'}",
            f"Source IP / ASN: {case.get('source_ip') or 'N/A'} / {case.get('asn') or 'N/A'}",
            f"Geo Country: {case.get('geo_country') or 'N/A'}",
            f"Perceptual Hash Similarity: {case.get('phash_similarity') if case.get('phash_similarity') is not None else 'N/A'}",
            f"Case Reference: {case.get('id', 'N/A')}",
            "",
            "We have a good-faith belief that the unauthorized redistribution described above",
            "is not authorized by the copyright owner, its agent, or the law. Please remove or",
            "disable access expeditiously and confirm takedown.",
        ]
    )


# ── Schemas ───────────────────────────────────────────────────────────────────

class IntegrationConfigUpsert(BaseModel):
    base_url: str
    vault_ref: str = Field(min_length=3, max_length=255)
    enabled: bool = True


class BffDispatchRequest(BaseModel):
    payload: dict[str, Any]


class WatchlistCreate(BaseModel):
    channel_name: str = Field(min_length=1, max_length=160)
    broadcaster: str | None = None
    reference_stream_url: str | None = None


class PiracyCaseCreate(BaseModel):
    channel_name: str = Field(min_length=1, max_length=160)
    source_type: str = Field(default="iptv", max_length=40)
    source_url: str | None = None
    source_ip: str | None = None
    asn: str | None = None
    geo_country: str | None = Field(default=None, max_length=4)
    confidence_score: float | None = Field(default=None, ge=0, le=1)
    phash_similarity: float | None = Field(default=None, ge=0, le=1)
    severity: str = Field(default="medium", pattern="^(critical|high|medium|low)$")


class PiracyCasePatch(BaseModel):
    status: str = Field(pattern="^(detected|verified|notice_sent|takedown_confirmed|false_positive|escalated)$")


class TransponderCreate(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    band: str = Field(pattern="^(c|ku|ka)$")
    center_freq_mhz: float = Field(gt=0)
    bandwidth_mhz: float = Field(gt=0)
    polarization: str = Field(default="H", pattern="^(H|V|LHCP|RHCP)$")
    allocated_bw_mhz: float = Field(default=0, ge=0)
    allocated_power_pct: float = Field(default=0, ge=0, le=100)


class ContractCreate(BaseModel):
    customer_name: str = Field(min_length=1, max_length=160)
    band: str = Field(pattern="^(c|ku|ka)$")
    bandwidth_mhz: float = Field(gt=0)
    monthly_usd: float = Field(ge=0)
    transponder_id: str | None = None
    start_date: str | None = None
    expiry_date: str | None = None
    status: str = Field(default="active", pattern="^(active|pending_renewal|expired|terminated)$")


class ComplianceControlCreate(BaseModel):
    framework: str = Field(min_length=1, max_length=80)
    control_code: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=240)
    owner_email: str | None = None
    due_date: str | None = None
    status: str = Field(
        default="not_started",
        pattern="^(not_started|in_progress|implemented|verified|non_compliant)$",
    )
    evidence_object_key: str | None = None
    notes: str | None = None


class ComplianceControlPatch(BaseModel):
    status: str | None = Field(
        default=None,
        pattern="^(not_started|in_progress|implemented|verified|non_compliant)$",
    )
    owner_email: str | None = None
    evidence_object_key: str | None = None
    notes: str | None = None


class ComplianceSeedRequest(BaseModel):
    framework: str


class SsoProviderCreate(BaseModel):
    domain: str = Field(min_length=3, max_length=120)
    provider_label: str = Field(min_length=1, max_length=80)
    idp_metadata_url: str
    entity_id: str | None = None


# ── Live Executive Dashboard ──────────────────────────────────────────────────

@router.get("/org/dashboard/summary")
def dashboard_summary(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            def _count(sql: str) -> int:
                cur.execute(sql)
                return int(cur.fetchone()[0])

            sat_count = _count("SELECT COUNT(*) FROM public.org_satellites")
            open_cdms = _count("SELECT COUNT(*) FROM public.org_cdm_events WHERE triage_status <> 'resolved'")
            open_alerts = _count("SELECT COUNT(*) FROM public.alert_events WHERE status = 'open'")
            open_piracy = _count(
                "SELECT COUNT(*) FROM public.org_piracy_cases WHERE status IN ('detected','verified','escalated')"
            )
            cur.execute("SELECT COALESCE(SUM(monthly_usd), 0) FROM public.org_contracts WHERE status = 'active'")
            mrr_usd = float(cur.fetchone()[0] or 0)

            cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE status IN ('implemented','verified')) FROM public.org_compliance_controls")
            total_ctrl, done_ctrl = cur.fetchone()
            compliance_pct = round((done_ctrl / total_ctrl) * 100.0, 1) if total_ctrl else 0.0

    return {
        "satellites_count": sat_count,
        "open_cdm_events": open_cdms,
        "open_alerts": open_alerts,
        "open_piracy_cases": open_piracy,
        "mrr_usd": round(mrr_usd, 2),
        "arr_usd": round(mrr_usd * 12.0, 2),
        "compliance_pct": compliance_pct,
        "compliance_controls_total": int(total_ctrl or 0),
    }


# ── Server-Side Integration BFF (Fail-Closed HTTP 412 when unconfigured) ──────

@router.put("/org/integrations/{provider}")
def upsert_integration_config(
    provider: str,
    payload: IntegrationConfigUpsert,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    allowed = ("dataminer", "servicenow", "kestra", "webhook", "slack", "teams", "matlab_mps", "wolfram_cloud")
    if provider not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{provider}'")
    try:
        safe_url = validate_webhook_url(payload.base_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_integrations (org_id, provider, base_url, vault_ref, enabled)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (org_id, provider) DO UPDATE
                  SET base_url = EXCLUDED.base_url,
                      vault_ref = EXCLUDED.vault_ref,
                      enabled = EXCLUDED.enabled
                RETURNING provider, base_url, vault_ref, enabled
                """,
                (ctx.org_id, provider, safe_url, payload.vault_ref, payload.enabled),
            )
            row = cur.fetchone()
    return {"provider": row[0], "base_url": row[1], "vault_ref": row[2], "enabled": bool(row[3])}


async def _dispatch_bff(provider: str, path_suffix: str, body: dict[str, Any], ctx: TenantContext) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT base_url, vault_ref, enabled FROM public.org_integrations WHERE provider = %s",
                (provider,),
            )
            row = cur.fetchone()
    if not row or not row[2] or not row[0]:
        raise HTTPException(
            status_code=412,
            detail=f"{provider} integration is not configured. Configure it in Admin → Integrations.",
        )

    base_url = validate_webhook_url(row[0]).rstrip("/")
    token_env = f"BFF_{provider.upper()}_TOKEN"
    bearer = os.environ.get(token_env, "")
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"

    target = f"{base_url}{path_suffix}"
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.post(target, json=body, headers=headers)

    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.org_integrations SET last_health = %s, last_checked = NOW() WHERE provider = %s",
                ("connected" if resp.is_success else "degraded", provider),
            )
            cur.execute(
                """
                INSERT INTO public.audit_logs (org_id, user_id, user_email, action, module, detail)
                VALUES (%s, %s, %s, %s, 'bff', %s::jsonb)
                """,
                (ctx.org_id, ctx.user_id, ctx.email, f"bff_{provider}_dispatch", json.dumps({"status": resp.status_code})),
            )
    return {"provider": provider, "delivered": resp.is_success, "status_code": resp.status_code}


@router.post("/integrations/bff/servicenow/incident")
async def bff_servicenow_incident(
    req: BffDispatchRequest,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops", "content_protection"})),
) -> dict:
    return await _dispatch_bff("servicenow", "/api/now/table/incident", req.payload, ctx)


@router.post("/integrations/bff/dataminer/alarm")
async def bff_dataminer_alarm(
    req: BffDispatchRequest,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    return await _dispatch_bff("dataminer", "/alarms", req.payload, ctx)


@router.post("/integrations/bff/kestra/trigger")
async def bff_kestra_trigger(
    req: BffDispatchRequest,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops", "content_protection"})),
) -> dict:
    return await _dispatch_bff("kestra", "/executions", req.payload, ctx)


@router.post("/integrations/bff/matlab-mps/evaluate")
async def bff_matlab_mps_evaluate(
    req: BffDispatchRequest,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops", "management"})),
) -> dict:
    return await _dispatch_bff("matlab_mps", "/sattrack/evaluate", req.payload, ctx)


# ── Guard Module ──────────────────────────────────────────────────────────────

@router.get("/org/guard/watchlists")
def list_watchlists(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, channel_name, broadcaster, reference_stream_url, enabled FROM public.org_guard_watchlists ORDER BY channel_name")
            rows = cur.fetchall()
    return {
        "data": [
            {"id": str(r[0]), "channel_name": r[1], "broadcaster": r[2], "reference_stream_url": r[3], "enabled": bool(r[4])}
            for r in rows
        ]
    }


@router.post("/org/guard/watchlists", status_code=201)
def create_watchlist(
    payload: WatchlistCreate,
    ctx: TenantContext = Depends(require_role({"admin", "content_protection"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_guard_watchlists (org_id, channel_name, broadcaster, reference_stream_url)
                VALUES (%s, %s, %s, %s)
                RETURNING id, channel_name, broadcaster, enabled
                """,
                (ctx.org_id, payload.channel_name, payload.broadcaster, payload.reference_stream_url),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "channel_name": r[1], "broadcaster": r[2], "enabled": bool(r[3])}


@router.delete("/org/guard/watchlists/{item_id}")
def delete_watchlist(
    item_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "content_protection"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_guard_watchlists WHERE id = %s RETURNING id", (item_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Watchlist item not found")
    return {"deleted": True, "id": item_id}


@router.get("/org/guard/cases")
def list_piracy_cases(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, channel_name, source_type, source_url, source_ip, asn,
                       geo_country, confidence_score, phash_similarity, evidence_object_key,
                       severity, status, dmca_sent_at, resolved_at, created_at
                FROM public.org_piracy_cases ORDER BY created_at DESC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "channel_name": r[1],
                "source_type": r[2],
                "source_url": r[3],
                "source_ip": r[4],
                "asn": r[5],
                "geo_country": r[6],
                "confidence_score": r[7],
                "phash_similarity": r[8],
                "evidence_object_key": r[9],
                "severity": r[10],
                "status": r[11],
                "dmca_sent_at": r[12].isoformat() if r[12] else None,
                "resolved_at": r[13].isoformat() if r[13] else None,
                "created_at": r[14].isoformat() if r[14] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/guard/cases", status_code=201)
def create_piracy_case(
    payload: PiracyCaseCreate,
    ctx: TenantContext = Depends(require_role({"admin", "content_protection"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_piracy_cases
                  (org_id, channel_name, source_type, source_url, source_ip, asn,
                   geo_country, confidence_score, phash_similarity, severity)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, channel_name, severity, status
                """,
                (
                    ctx.org_id,
                    payload.channel_name,
                    payload.source_type,
                    payload.source_url,
                    payload.source_ip,
                    payload.asn,
                    payload.geo_country,
                    payload.confidence_score,
                    payload.phash_similarity,
                    payload.severity,
                ),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "channel_name": r[1], "severity": r[2], "status": r[3]}


@router.patch("/org/guard/cases/{case_id}")
def patch_piracy_case(
    case_id: str,
    payload: PiracyCasePatch,
    ctx: TenantContext = Depends(require_role({"admin", "content_protection"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.org_piracy_cases
                SET status = %s,
                    dmca_sent_at = CASE WHEN %s = 'notice_sent' THEN COALESCE(dmca_sent_at, NOW()) ELSE dmca_sent_at END,
                    resolved_at  = CASE WHEN %s = 'takedown_confirmed' THEN COALESCE(resolved_at, NOW()) ELSE resolved_at END
                WHERE id = %s
                RETURNING id, status, dmca_sent_at, resolved_at
                """,
                (payload.status, payload.status, payload.status, case_id),
            )
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Piracy case not found")
    return {
        "id": str(r[0]),
        "status": r[1],
        "dmca_sent_at": r[2].isoformat() if r[2] else None,
        "resolved_at": r[3].isoformat() if r[3] else None,
    }


# ── Cap Module ────────────────────────────────────────────────────────────────

@router.get("/org/cap/transponders")
def list_transponders(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, code, band, center_freq_mhz, bandwidth_mhz, polarization,
                       allocated_bw_mhz, allocated_power_pct
                FROM public.org_transponders ORDER BY code
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "code": r[1],
                "band": r[2],
                "center_freq_mhz": r[3],
                "bandwidth_mhz": r[4],
                "polarization": r[5],
                "allocated_bw_mhz": r[6],
                "allocated_power_pct": r[7],
            }
            for r in rows
        ]
    }


@router.post("/org/cap/transponders", status_code=201)
def create_transponder(
    payload: TransponderCreate,
    ctx: TenantContext = Depends(require_role({"admin", "commercial"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_transponders
                  (org_id, code, band, center_freq_mhz, bandwidth_mhz, polarization, allocated_bw_mhz, allocated_power_pct)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, code, band, bandwidth_mhz, allocated_bw_mhz
                """,
                (
                    ctx.org_id,
                    payload.code,
                    payload.band,
                    payload.center_freq_mhz,
                    payload.bandwidth_mhz,
                    payload.polarization,
                    payload.allocated_bw_mhz,
                    payload.allocated_power_pct,
                ),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "code": r[1], "band": r[2], "bandwidth_mhz": r[3], "allocated_bw_mhz": r[4]}


@router.delete("/org/cap/transponders/{tp_id}")
def delete_transponder(
    tp_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "commercial"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_transponders WHERE id = %s RETURNING id", (tp_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Transponder not found")
    return {"deleted": True, "id": tp_id}


@router.get("/org/cap/contracts")
def list_contracts(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, customer_name, band, bandwidth_mhz, monthly_usd, start_date, expiry_date, status
                FROM public.org_contracts ORDER BY expiry_date ASC NULLS LAST
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "customer_name": r[1],
                "band": r[2],
                "bandwidth_mhz": r[3],
                "monthly_usd": float(r[4]),
                "start_date": r[5].isoformat() if r[5] else None,
                "expiry_date": r[6].isoformat() if r[6] else None,
                "status": r[7],
            }
            for r in rows
        ]
    }


@router.post("/org/cap/contracts", status_code=201)
def create_contract(
    payload: ContractCreate,
    ctx: TenantContext = Depends(require_role({"admin", "commercial"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_contracts
                  (org_id, transponder_id, customer_name, band, bandwidth_mhz, monthly_usd, start_date, expiry_date, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, customer_name, monthly_usd, status
                """,
                (
                    ctx.org_id,
                    payload.transponder_id,
                    payload.customer_name,
                    payload.band,
                    payload.bandwidth_mhz,
                    payload.monthly_usd,
                    payload.start_date,
                    payload.expiry_date,
                    payload.status,
                ),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "customer_name": r[1], "monthly_usd": float(r[2]), "status": r[3]}


@router.delete("/org/cap/contracts/{contract_id}")
def delete_contract(
    contract_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "commercial"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_contracts WHERE id = %s RETURNING id", (contract_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Contract not found")
    return {"deleted": True, "id": contract_id}


@router.get("/org/cap/summary")
def cap_summary(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    tps = list_transponders(ctx)["data"]
    contracts = list_contracts(ctx)["data"]
    return compute_capacity_summary(tps, contracts)


# ── Safe Module ───────────────────────────────────────────────────────────────

@router.get("/org/safe/controls")
def list_compliance_controls(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, framework, control_code, title, owner_email, due_date,
                       status, evidence_object_key, notes, updated_by, updated_at
                FROM public.org_compliance_controls ORDER BY framework, control_code
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "framework": r[1],
                "control_code": r[2],
                "title": r[3],
                "owner_email": r[4],
                "due_date": r[5].isoformat() if r[5] else None,
                "status": r[6],
                "evidence_object_key": r[7],
                "notes": r[8],
                "updated_by": r[9],
                "updated_at": r[10].isoformat() if r[10] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/safe/controls", status_code=201)
def create_compliance_control(
    payload: ComplianceControlCreate,
    ctx: TenantContext = Depends(require_role({"admin", "compliance"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_compliance_controls
                  (org_id, framework, control_code, title, owner_email, due_date, status, evidence_object_key, notes, updated_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, framework, control_code, title, status, updated_by
                """,
                (
                    ctx.org_id,
                    payload.framework,
                    payload.control_code,
                    payload.title,
                    payload.owner_email,
                    payload.due_date,
                    payload.status,
                    payload.evidence_object_key,
                    payload.notes,
                    ctx.email or ctx.user_id,
                ),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "framework": r[1], "control_code": r[2], "title": r[3], "status": r[4], "updated_by": r[5]}


@router.patch("/org/safe/controls/{control_id}")
def patch_compliance_control(
    control_id: str,
    payload: ComplianceControlPatch,
    ctx: TenantContext = Depends(require_role({"admin", "compliance"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.org_compliance_controls
                SET status = COALESCE(%s, status),
                    owner_email = COALESCE(%s, owner_email),
                    evidence_object_key = COALESCE(%s, evidence_object_key),
                    notes = COALESCE(%s, notes),
                    updated_by = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id, status, updated_by, updated_at
                """,
                (
                    payload.status,
                    payload.owner_email,
                    payload.evidence_object_key,
                    payload.notes,
                    ctx.email or ctx.user_id,
                    control_id,
                ),
            )
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Control not found")
    return {"id": str(r[0]), "status": r[1], "updated_by": r[2], "updated_at": r[3].isoformat() if r[3] else None}


@router.delete("/org/safe/controls/{control_id}")
def delete_compliance_control(
    control_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "compliance"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_compliance_controls WHERE id = %s RETURNING id", (control_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Control not found")
    return {"deleted": True, "id": control_id}


@router.post("/org/safe/seed-template")
def seed_compliance_template(
    payload: ComplianceSeedRequest,
    ctx: TenantContext = Depends(require_role({"admin", "compliance"})),
) -> dict:
    try:
        items = get_compliance_template(payload.framework)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    inserted = 0
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            for item in items:
                cur.execute(
                    """
                    INSERT INTO public.org_compliance_controls (org_id, framework, control_code, title, updated_by)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (org_id, framework, control_code) DO NOTHING
                    """,
                    (ctx.org_id, payload.framework, item["control_code"], item["title"], ctx.email or ctx.user_id),
                )
                inserted += cur.rowcount
    return {"framework": payload.framework, "inserted": inserted}


# ── SAML 2.0 SSO Providers ────────────────────────────────────────────────────

@router.get("/org/sso-providers")
def list_sso_providers(ctx: TenantContext = Depends(require_role({"admin"}))) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, domain, provider_label, idp_metadata_url, entity_id, enabled, created_at FROM public.org_sso_providers ORDER BY created_at DESC"
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "domain": r[1],
                "provider_label": r[2],
                "idp_metadata_url": r[3],
                "entity_id": r[4],
                "enabled": bool(r[5]),
                "created_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/sso-providers", status_code=201)
def create_sso_provider(
    payload: SsoProviderCreate,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    try:
        safe_meta_url = validate_webhook_url(payload.idp_metadata_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_sso_providers (org_id, domain, provider_label, idp_metadata_url, entity_id)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, domain, provider_label, idp_metadata_url, enabled
                """,
                (ctx.org_id, payload.domain.strip().lower(), payload.provider_label, safe_meta_url, payload.entity_id),
            )
            r = cur.fetchone()
    return {"id": str(r[0]), "domain": r[1], "provider_label": r[2], "idp_metadata_url": r[3], "enabled": bool(r[4])}


@router.delete("/org/sso-providers/{provider_id}")
def delete_sso_provider(
    provider_id: str,
    ctx: TenantContext = Depends(require_role({"admin"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_sso_providers WHERE id = %s RETURNING id", (provider_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="SSO provider not found")
    return {"deleted": True, "id": provider_id}
