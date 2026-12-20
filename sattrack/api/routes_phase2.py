"""
SatTrack — Phase 2 Routes: PostGIS Footprints, CCSDS CDM Triage & SSRF-Safe Alert Webhooks

All endpoints enforce TenantContext and PostgreSQL RLS via tenant_tx().
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import TenantContext, get_tenant_context, require_role, tenant_tx

router = APIRouter(prefix="/v1", tags=["Phase 2 — SSA & Footprints"])


# ── Pure Helpers (unit-tested) ────────────────────────────────────────────────

def _classify_cdm_severity(miss_km: float, pc: float | None) -> str:
    if (pc is not None and pc >= 1e-4) or miss_km < 1.0:
        return "critical"
    if (pc is not None and pc >= 1e-5) or miss_km < 5.0:
        return "warning"
    return "info"


def _parse_num_unit(raw: str | None, convert_m_to_km: bool = False) -> float | None:
    if not raw:
        return None
    m = re.match(r"^\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)(?:\s*\[([^\]]+)\])?", raw)
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "").strip().lower()
    if convert_m_to_km and unit == "m":
        return val / 1000.0
    if unit == "m/s":
        return val / 1000.0
    return val


def _xml_tag(text: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}(?:\s+[^>]*)?>([^<]+)</{tag}>", text, flags=re.IGNORECASE)
    return m.group(1).strip() if m else None


def _xml_unit(text: str, tag: str) -> str:
    m = re.search(rf'<{tag}[^>]*units=["\']([^"\']+)["\'][^>]*>', text, flags=re.IGNORECASE)
    return m.group(1).strip().lower() if m else ""


def parse_cdm_payload(raw_text: str) -> dict[str, Any]:
    """Parse a CCSDS 508.0 Conjunction Data Message (KVN or XML)."""
    trimmed = (raw_text or "").strip()
    if not trimmed:
        raise ValueError("CDM payload is empty")

    if trimmed.startswith("<"):
        tca = _xml_tag(trimmed, "TCA") or ""
        miss_raw = _xml_tag(trimmed, "MISS_DISTANCE")
        miss_val = float(miss_raw) if miss_raw is not None else None
        if miss_val is not None and _xml_unit(trimmed, "MISS_DISTANCE") == "m":
            miss_val /= 1000.0
        if not tca or miss_val is None:
            raise ValueError("Invalid CCSDS XML CDM: missing TCA or MISS_DISTANCE")

        speed_raw = _xml_tag(trimmed, "RELATIVE_SPEED")
        speed_val = float(speed_raw) if speed_raw is not None else None
        if speed_val is not None and _xml_unit(trimmed, "RELATIVE_SPEED") == "m/s":
            speed_val /= 1000.0

        pc_raw = _xml_tag(trimmed, "COLLISION_PROBABILITY")
        pc = float(pc_raw) if pc_raw is not None else None
        segments = re.split(r"<segment>", trimmed, flags=re.IGNORECASE)
        seg1 = segments[1] if len(segments) > 1 else trimmed
        seg2 = segments[2] if len(segments) > 2 else ""

        def _opt_int(val: str | None) -> int | None:
            if not val:
                return None
            digits = re.sub(r"\D", "", val)
            return int(digits) if digits else None

        def _opt_float(val: str | None) -> float | None:
            return float(val) if val is not None else None

        return {
            "raw_format": "xml",
            "message_id": _xml_tag(trimmed, "MESSAGE_ID") or "CDM-XML",
            "tca_time": tca,
            "object1_name": _xml_tag(seg1, "OBJECT_NAME") or "OBJECT1",
            "object1_norad": _opt_int(_xml_tag(seg1, "OBJECT_DESIGNATOR")),
            "object2_name": (_xml_tag(seg2, "OBJECT_NAME") if seg2 else None) or "OBJECT2",
            "object2_norad": _opt_int(_xml_tag(seg2, "OBJECT_DESIGNATOR")) if seg2 else None,
            "miss_distance_km": miss_val,
            "relative_speed_km_s": speed_val,
            "collision_probability": pc,
            "rtn_m": {
                "r": _opt_float(_xml_tag(trimmed, "RELATIVE_POSITION_R")),
                "t": _opt_float(_xml_tag(trimmed, "RELATIVE_POSITION_T")),
                "n": _opt_float(_xml_tag(trimmed, "RELATIVE_POSITION_N")),
            },
            "severity": _classify_cdm_severity(miss_val, pc),
        }

    # KVN format
    message_id = "CDM-UNKNOWN"
    tca = ""
    miss_km: float | None = None
    rel_speed_km_s: float | None = None
    pc: float | None = None
    r_m = t_m = n_m = None
    current_obj = 0
    obj1_name, obj2_name = "OBJECT1", "OBJECT2"
    obj1_norad = obj2_norad = None

    for raw_line in trimmed.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("COMMENT") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip().upper()
        val = val.strip()
        if key == "MESSAGE_ID":
            message_id = val
        elif key == "TCA":
            tca = val
        elif key == "MISS_DISTANCE":
            miss_km = _parse_num_unit(val, convert_m_to_km=True)
        elif key == "RELATIVE_SPEED":
            rel_speed_km_s = _parse_num_unit(val)
        elif key == "COLLISION_PROBABILITY":
            pc = _parse_num_unit(val)
        elif key == "RELATIVE_POSITION_R":
            r_m = _parse_num_unit(val)
        elif key == "RELATIVE_POSITION_T":
            t_m = _parse_num_unit(val)
        elif key == "RELATIVE_POSITION_N":
            n_m = _parse_num_unit(val)
        elif key == "OBJECT":
            current_obj = 1 if "1" in val else (2 if "2" in val else current_obj)
        elif key == "OBJECT_NAME":
            if current_obj == 1:
                obj1_name = val
            elif current_obj == 2:
                obj2_name = val
        elif key == "OBJECT_DESIGNATOR":
            digits = re.sub(r"\D", "", val)
            norad = int(digits) if digits else None
            if current_obj == 1:
                obj1_norad = norad
            elif current_obj == 2:
                obj2_norad = norad

    if not tca or miss_km is None:
        raise ValueError("Invalid CCSDS KVN CDM: missing TCA or MISS_DISTANCE")

    return {
        "raw_format": "kvn",
        "message_id": message_id,
        "tca_time": tca,
        "object1_name": obj1_name,
        "object1_norad": obj1_norad,
        "object2_name": obj2_name,
        "object2_norad": obj2_norad,
        "miss_distance_km": miss_km,
        "relative_speed_km_s": rel_speed_km_s,
        "collision_probability": pc,
        "rtn_m": {"r": r_m, "t": t_m, "n": n_m},
        "severity": _classify_cdm_severity(miss_km, pc),
    }


def evaluate_conjunction_alert(miss_km: float, pc: float | None, threshold: dict[str, Any]) -> bool:
    """Return True if a conjunction event breaches configured miss-distance or Pc thresholds."""
    max_miss = threshold.get("max_miss_km")
    if max_miss is not None and miss_km <= float(max_miss):
        return True
    min_pc = threshold.get("min_pc")
    if min_pc is not None and pc is not None and pc >= float(min_pc):
        return True
    return False


def validate_webhook_url(url: str) -> str:
    """SSRF-safe validation: require HTTPS and block loopback, private, and link-local hosts."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Webhook URL must use https:// with a valid hostname")
    host = parsed.hostname.lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("Loopback and local hostnames are blocked")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return url.strip()
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
        raise ValueError("Private, loopback, and link-local IP addresses are blocked")
    return url.strip()


# ── Schemas ───────────────────────────────────────────────────────────────────

class FootprintUpload(BaseModel):
    beam_name: str = Field(min_length=1, max_length=120)
    band: str = Field(pattern="^(c|ku|ka)$")
    metric: str = Field(default="EIRP", pattern="^(EIRP|GT)$")
    source_format: str = Field(default="geojson", pattern="^(gxt|geojson)$")
    contour_level_db: float
    geometry: dict[str, Any]
    satellite_id: str | None = None


class CdmUpload(BaseModel):
    raw_text: str = Field(min_length=10, max_length=250_000)


class CdmTriageUpdate(BaseModel):
    triage_status: str = Field(pattern="^(open|monitoring|maneuver_planned|resolved)$")
    notes: str | None = Field(default=None, max_length=2000)


class AlertRuleCreate(BaseModel):
    kind: str = Field(pattern="^(conjunction|sun_outage|rain_fade|station_keeping)$")
    threshold: dict[str, Any]
    channels: list[str] = Field(default_factory=lambda: ["email"])
    enabled: bool = True


class WebhookTestRequest(BaseModel):
    url: str


# ── Footprints (PostGIS) ──────────────────────────────────────────────────────

@router.get("/org/footprints")
def list_footprints(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, beam_name, band, metric, source_format, contour_level_db,
                       ST_AsGeoJSON(geom), created_at
                FROM public.org_footprints
                ORDER BY created_at DESC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "beam_name": r[1],
                "band": r[2],
                "metric": r[3],
                "source_format": r[4],
                "contour_level_db": r[5],
                "geometry": json.loads(r[6]) if r[6] else None,
                "created_at": r[7].isoformat() if r[7] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/footprints", status_code=201)
def create_footprint(
    payload: FootprintUpload,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    geom_json = json.dumps(payload.geometry)
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_footprints
                  (org_id, satellite_id, beam_name, band, metric, source_format, contour_level_db, geom)
                VALUES (%s, %s, %s, %s, %s, %s, %s, ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)))
                RETURNING id, beam_name, band, metric, contour_level_db
                """,
                (
                    ctx.org_id,
                    payload.satellite_id,
                    payload.beam_name,
                    payload.band,
                    payload.metric,
                    payload.source_format,
                    payload.contour_level_db,
                    geom_json,
                ),
            )
            row = cur.fetchone()
    return {
        "id": str(row[0]),
        "beam_name": row[1],
        "band": row[2],
        "metric": row[3],
        "contour_level_db": row[4],
    }


@router.delete("/org/footprints/{footprint_id}")
def delete_footprint(
    footprint_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.org_footprints WHERE id = %s RETURNING id", (footprint_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Footprint not found")
    return {"deleted": True, "id": footprint_id}


# ── CCSDS CDM Conjunction Events ──────────────────────────────────────────────

@router.get("/org/cdm-events")
def list_cdm_events(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, message_id, tca_time, object1_norad, object1_name,
                       object2_norad, object2_name, miss_distance_km,
                       relative_speed_km_s, collision_probability, rtn_m,
                       severity, triage_status, notes, raw_format, created_at
                FROM public.org_cdm_events
                ORDER BY tca_time ASC
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "message_id": r[1],
                "tca_time": r[2].isoformat() if r[2] else None,
                "object1_norad": r[3],
                "object1_name": r[4],
                "object2_norad": r[5],
                "object2_name": r[6],
                "miss_distance_km": r[7],
                "relative_speed_km_s": r[8],
                "collision_probability": r[9],
                "rtn_m": r[10],
                "severity": r[11],
                "triage_status": r[12],
                "notes": r[13],
                "raw_format": r[14],
                "created_at": r[15].isoformat() if r[15] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/cdm-events", status_code=201)
def upload_cdm_event(
    payload: CdmUpload,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    try:
        parsed = parse_cdm_payload(payload.raw_text)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.org_cdm_events
                  (org_id, message_id, tca_time, object1_norad, object1_name,
                   object2_norad, object2_name, miss_distance_km, relative_speed_km_s,
                   collision_probability, rtn_m, severity, raw_format)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                RETURNING id, triage_status
                """,
                (
                    ctx.org_id,
                    parsed["message_id"],
                    parsed["tca_time"],
                    parsed["object1_norad"],
                    parsed["object1_name"],
                    parsed["object2_norad"],
                    parsed["object2_name"],
                    parsed["miss_distance_km"],
                    parsed["relative_speed_km_s"],
                    parsed["collision_probability"],
                    json.dumps(parsed["rtn_m"]),
                    parsed["severity"],
                    parsed["raw_format"],
                ),
            )
            row = cur.fetchone()
    return {**parsed, "id": str(row[0]), "triage_status": row[1]}


@router.patch("/org/cdm-events/{event_id}")
def update_cdm_triage(
    event_id: str,
    payload: CdmTriageUpdate,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.org_cdm_events
                SET triage_status = %s, notes = COALESCE(%s, notes)
                WHERE id = %s
                RETURNING id, triage_status, notes
                """,
                (payload.triage_status, payload.notes, event_id),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="CDM event not found")
    return {"id": str(row[0]), "triage_status": row[1], "notes": row[2]}


# ── Alert Rules & SSRF-Safe Webhook Test ──────────────────────────────────────

@router.get("/org/alert-rules")
def list_alert_rules(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, kind, threshold, channels, enabled, created_at FROM public.alert_rules ORDER BY created_at DESC"
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "kind": r[1],
                "threshold": r[2],
                "channels": list(r[3] or []),
                "enabled": bool(r[4]),
                "created_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/alert-rules", status_code=201)
def create_alert_rule(
    payload: AlertRuleCreate,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.alert_rules (org_id, kind, threshold, channels, enabled)
                VALUES (%s, %s, %s::jsonb, %s, %s)
                RETURNING id, kind, threshold, channels, enabled
                """,
                (ctx.org_id, payload.kind, json.dumps(payload.threshold), payload.channels, payload.enabled),
            )
            row = cur.fetchone()
    return {
        "id": str(row[0]),
        "kind": row[1],
        "threshold": row[2],
        "channels": list(row[3] or []),
        "enabled": bool(row[4]),
    }


@router.delete("/org/alert-rules/{rule_id}")
def delete_alert_rule(
    rule_id: str,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.alert_rules WHERE id = %s RETURNING id", (rule_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Alert rule not found")
    return {"deleted": True, "id": rule_id}


@router.get("/org/alert-events")
def list_alert_events(ctx: TenantContext = Depends(get_tenant_context)) -> dict:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, rule_id, severity, title, payload, status, created_at
                FROM public.alert_events ORDER BY created_at DESC LIMIT 100
                """
            )
            rows = cur.fetchall()
    return {
        "data": [
            {
                "id": str(r[0]),
                "rule_id": str(r[1]) if r[1] else None,
                "severity": r[2],
                "title": r[3],
                "payload": r[4],
                "status": r[5],
                "created_at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    }


@router.post("/org/alert-rules/test")
async def test_webhook(
    payload: WebhookTestRequest,
    ctx: TenantContext = Depends(require_role({"admin", "fleet_ops"})),
) -> dict:
    try:
        safe_url = validate_webhook_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    signing_secret = os.environ.get("WEBHOOK_SIGNING_SECRET", "")
    body_bytes = json.dumps({"event": "sattrack.alert.test", "org_id": ctx.org_id}).encode("utf-8")
    sig = hmac.new(signing_secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()

    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.post(
            safe_url,
            content=body_bytes,
            headers={
                "Content-Type": "application/json",
                "X-SatTrack-Signature": f"sha256={sig}",
            },
        )
    return {"delivered": resp.is_success, "status_code": resp.status_code}
