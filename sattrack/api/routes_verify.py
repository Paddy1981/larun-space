"""
SatTrack — Verification API Router (/v1/verify/*)

Unified pluggable verification gateway:
  - Engine 1: SymPy + mpmath (50-digit sovereign, always ON, $0/call, 0 egress)
  - Engine 2: Wolfram Cloud APIFunction / Wolfram|Alpha (opt-in, anonymized physics only)
  - Script Export: Runnable MATLAB (.m) & Wolfram Language (.wl) verification scripts
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from api.verify_scripts import (
    generate_matlab_link_script,
    generate_orbit_matlab_script,
    generate_orbit_wolfram_script,
    generate_wolfram_link_script,
)
from api.verify_sympy import verify_link_budget_sympy, verify_orbit_sympy

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/verify", tags=["Verification"])


class LinkBudgetPhysicsInput(BaseModel):
    sat_lon_deg: float = Field(..., ge=-180, le=360)
    uplink_ghz: float = Field(..., gt=0.1, le=100)
    downlink_ghz: float = Field(..., gt=0.1, le=100)
    sat_eirp_dbw: float
    sat_gt_dbk: float
    ul_lat: float = Field(..., ge=-90, le=90)
    ul_lon: float = Field(..., ge=-180, le=180)
    ul_rain_rate_mmh: float = Field(0.0, ge=0, le=300)
    dl_lat: float = Field(..., ge=-90, le=90)
    dl_lon: float = Field(..., ge=-180, le=180)
    dl_rain_rate_mmh: float = Field(0.0, ge=0, le=300)
    ul_ant_m: float = Field(..., ge=0.1, le=50)
    dl_ant_m: float = Field(..., ge=0.1, le=50)
    hpa_w: float = Field(..., ge=0.1, le=100000)
    symbol_rate_ksps: float = Field(..., ge=1, le=1_000_000)
    required_cn_db: float
    bits_per_sym: float = Field(..., gt=0, le=16)
    target_avail_pct: float = Field(99.9, ge=90, le=99.999)
    antenna_efficiency: float = Field(0.6, ge=0.1, le=1.0)
    roll_off: float = Field(0.2, ge=0.0, le=1.0)
    lnb_nf_db: float | None = Field(default=None, ge=0.1, le=15.0)
    asi_db: float = 22.0
    xpi_db: float = 25.0
    im_db: float = 24.0
    hpa_obo_db: float = 1.5
    impl_loss_db: float = 1.5
    live_ul_rain_override: bool = False
    live_dl_rain_override: bool = False


class LinkBudgetVerifyRequest(BaseModel):
    physics: LinkBudgetPhysicsInput
    client_result: dict[str, float] | None = None
    engines: list[Literal["sympy", "wolfram"]] = Field(default_factory=lambda: ["sympy"])


class OrbitVerifyRequest(BaseModel):
    miss_distance_km: float = Field(..., ge=0)
    relative_speed_km_s: float | None = Field(default=None, ge=0)
    rtn_m: dict[str, float | None] | None = None
    reported_pc: float | None = Field(default=None, ge=0, le=1)
    hbr_m: float = Field(20.0, ge=0.1, le=1000)
    sigma_x_m: float | None = Field(default=None, gt=0)
    sigma_y_m: float | None = Field(default=None, gt=0)
    covariance_source: Literal["supplied_cdm_covariance", "parametric_user_sigma", "none"] = "none"
    altitude_km: float = Field(550.0, ge=160, le=50000)
    lead_time_hours: float = Field(24.0, ge=0.5, le=240)
    target_miss_km: float = Field(5.0, ge=0, le=100)
    engines: list[Literal["sympy", "wolfram"]] = Field(default_factory=lambda: ["sympy"])


class ScriptExportRequest(BaseModel):
    kind: Literal["link_budget", "orbit"]
    format: Literal["matlab", "wolfram"]
    payload: dict[str, Any]


def _wolfram_mode() -> str:
    if os.getenv("WOLFRAM_CLOUD_URL", "").strip():
        return "cloud_api"
    if os.getenv("WOLFRAM_APP_ID", "").strip():
        return "wolfram_alpha"
    return "not_configured"


def _resolve_tenant_wolfram_config(request: Request) -> dict[str, str] | None:
    """Best-effort optional lookup of authenticated tenant BYOK wolfram_cloud config."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    try:
        from api.auth import get_tenant_context_from_token, tenant_tx  # type: ignore[attr-defined]
    except Exception:
        return None
    try:
        token = auth_header.split(" ", 1)[1].strip()
        ctx = get_tenant_context_from_token(token)
        with tenant_tx(ctx.org_id, ctx.role) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT base_url, vault_ref, enabled FROM public.org_integrations WHERE provider = 'wolfram_cloud'"
                )
                row = cur.fetchone()
        if row and row[2] and row[0]:
            return {"cloud_url": str(row[0]), "api_key": os.getenv("BFF_WOLFRAM_CLOUD_TOKEN", "")}
    except Exception:
        return None
    return None


@router.get("/engines")
async def get_verify_engines() -> dict[str, Any]:
    """Report live status of sovereign SymPy, opt-in Wolfram, and Orekit flight-dynamics engines."""
    wf_mode = _wolfram_mode()
    fd_url = os.getenv("FLIGHT_DYNAMICS_URL", "").strip()
    fd_status: dict[str, Any] = {
        "configured": bool(fd_url),
        "service_url_set": bool(fd_url),
        "status": "not_configured",
        "engine": None,
    }
    if fd_url:
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                resp = await client.get(f"{fd_url.rstrip('/')}/health")
            if resp.is_success:
                data = resp.json()
                fd_status.update({
                    "status": "online",
                    "engine": data.get("engine"),
                    "jvm_started": bool(data.get("jvm_started", False)),
                })
            else:
                fd_status["status"] = "degraded"
        except Exception:
            fd_status["status"] = "unreachable"

    return {
        "sympy": {
            "available": True,
            "precision_digits": 50,
            "sovereign": True,
            "cost_per_call_usd": 0.0,
        },
        "wolfram": {
            "configured": wf_mode != "not_configured",
            "mode": wf_mode,
            "anonymized_egress": True,
            "byok_supported": True,
        },
        "flight_dynamics": fd_status,
        "script_exports": ["matlab", "wolfram"],
    }


@router.post("/link-budget")
async def verify_link_budget(req: LinkBudgetVerifyRequest, request: Request) -> dict[str, Any]:
    """Verify an RF link budget using sovereign SymPy/mpmath (50-digit) + optional Wolfram."""
    physics = req.physics.model_dump()
    sympy_res = verify_link_budget_sympy(physics, req.client_result)
    engines_out: dict[str, Any] = {"sympy": sympy_res}

    if "wolfram" in req.engines:
        try:
            from api.verify_wolfram import verify_rf_with_wolfram
            tenant_cfg = _resolve_tenant_wolfram_config(request)
            wf_res = await verify_rf_with_wolfram(
                physics,
                sympy_res["values"],
                cloud_url_override=tenant_cfg["cloud_url"] if tenant_cfg else None,
                cloud_key_override=tenant_cfg["api_key"] if tenant_cfg else None,
            )
        except ImportError:
            wf_res = {
                "engine": "wolfram",
                "status": "not_configured",
                "sovereign_egress": False,
                "anonymized_fields_only": True,
                "setup_hint": "Wolfram adapter module not installed.",
            }
        engines_out["wolfram"] = wf_res

    wf_status = engines_out.get("wolfram", {}).get("status")
    dual_verified = sympy_res["status"] == "PASS" and wf_status == "PASS"

    return {
        "status": sympy_res["status"],
        "dual_verified": dual_verified,
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "verification_digest": sympy_res["verification_digest"],
        "max_delta_db": sympy_res["max_delta_db"],
        "engines": engines_out,
    }


@router.post("/orbit")
async def verify_orbit(req: OrbitVerifyRequest, request: Request) -> dict[str, Any]:
    """Verify Orbit SSA RTN distance, 2D Foster Pc integral, Vis-Viva, and CW CAM delta-v."""
    payload = req.model_dump()
    sympy_res = verify_orbit_sympy(payload)
    engines_out: dict[str, Any] = {"sympy": sympy_res}

    if "wolfram" in req.engines:
        try:
            from api.verify_wolfram import verify_orbit_with_wolfram
            tenant_cfg = _resolve_tenant_wolfram_config(request)
            wf_res = await verify_orbit_with_wolfram(
                payload,
                sympy_res["values"],
                cloud_url_override=tenant_cfg["cloud_url"] if tenant_cfg else None,
                cloud_key_override=tenant_cfg["api_key"] if tenant_cfg else None,
            )
        except ImportError:
            wf_res = {
                "engine": "wolfram",
                "status": "not_configured",
                "sovereign_egress": False,
                "anonymized_fields_only": True,
                "setup_hint": "Wolfram adapter module not installed.",
            }
        engines_out["wolfram"] = wf_res

    wf_status = engines_out.get("wolfram", {}).get("status")
    return {
        "status": sympy_res["status"],
        "dual_verified": sympy_res["status"] == "PASS" and wf_status == "PASS",
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "verification_digest": sympy_res["verification_digest"],
        "covariance_source": req.covariance_source,
        "engines": engines_out,
    }


@router.post("/export-script")
def export_verification_script(req: ScriptExportRequest) -> dict[str, str]:
    """Generate a self-contained runnable MATLAB (.m) or Wolfram Language (.wl) verification script."""
    if req.kind == "link_budget":
        try:
            physics = LinkBudgetPhysicsInput(**req.payload).model_dump()
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid link budget physics payload: {exc}")
        verified = verify_link_budget_sympy(physics, None)
        if req.format == "matlab":
            return {
                "filename": "sattrack_verify_link_budget.m",
                "mime": "text/x-matlab",
                "content": generate_matlab_link_script(physics, verified),
                "digest": verified["verification_digest"],
            }
        return {
            "filename": "sattrack_verify_link_budget.wl",
            "mime": "text/plain",
            "content": generate_wolfram_link_script(physics, verified),
            "digest": verified["verification_digest"],
        }

    # Orbit SSA script
    try:
        orbit_payload = OrbitVerifyRequest(**req.payload).model_dump()
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid orbit verification payload: {exc}")
    verified = verify_orbit_sympy(orbit_payload)
    if req.format == "matlab":
        return {
            "filename": "sattrack_verify_orbit.m",
            "mime": "text/x-matlab",
            "content": generate_orbit_matlab_script(orbit_payload, verified),
            "digest": verified["verification_digest"],
        }
    return {
        "filename": "sattrack_verify_orbit.wl",
        "mime": "text/plain",
        "content": generate_orbit_wolfram_script(orbit_payload, verified),
        "digest": verified["verification_digest"],
    }
