"""
SatTrack — Flight-Dynamics Proxy Router (/v1/flight-dynamics/*)

Proxies high-precision numerical propagation, B-plane covariance analysis, and
Collision Avoidance Maneuver (CAM) delta-v planning to the dedicated CPU-only
Orekit microservice (`sattrack-orekit` on tinai-node2).

Automatically enriches propagation requests with live NOAA Kp & F10.7 solar flux
from PostGIS `space_weather` (honestly labeled `noaa_live_db` vs `nominal_fallback`).
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/flight-dynamics", tags=["Flight Dynamics"])

# Default ISS TLE fallback only when user leaves both norad_id and TLE empty
_SAMPLE_ISS_TLE = (
    "1 25544U 98067A   25350.50000000  .00016717  00000-0  29805-3 0  9995",
    "2 25544  51.6416 247.4627 0006703 130.5360 325.0288 15.49815350487654",
)


class FdPropagateRequest(BaseModel):
    norad_id: int | None = None
    tle_line1: str | None = None
    tle_line2: str | None = None
    duration_hours: float = Field(24.0, ge=0.2, le=168.0)
    step_sec: float = Field(900.0, ge=60.0, le=3600.0)
    cd: float = Field(2.2, ge=0.1, le=5.0)
    cr: float = Field(1.4, ge=0.0, le=3.0)
    area_m2: float = Field(10.0, ge=0.01, le=1000.0)
    mass_kg: float = Field(1000.0, ge=0.5, le=100000.0)
    f107_override: float | None = Field(default=None, ge=50.0, le=400.0)
    kp_override: float | None = Field(default=None, ge=0.0, le=9.0)


class FdCamPlanRequest(BaseModel):
    altitude_km: float = Field(550.0, ge=160.0, le=50000.0)
    miss_distance_km: float = Field(0.5, ge=0.0)
    target_miss_km: float = Field(5.0, ge=0.0, le=100.0)
    lead_time_hours: float = Field(24.0, ge=0.5, le=240.0)
    hbr_m: float = Field(20.0, ge=0.1, le=1000.0)
    sigma_r_m: float = Field(150.0, gt=0.0)
    sigma_t_m: float = Field(400.0, gt=0.0)
    sigma_n_m: float = Field(200.0, gt=0.0)
    mass_kg: float = Field(500.0, ge=1.0, le=100000.0)
    isp_s: float = Field(220.0, ge=10.0, le=5000.0)
    covariance_source: str = "parametric_user_sigma"


def _fd_url() -> str:
    return os.getenv("FLIGHT_DYNAMICS_URL", "").strip().rstrip("/")


def _load_latest_space_weather() -> tuple[float, float, str]:
    """Fetch live NOAA F10.7 & Kp from PostGIS, or fall back honestly to nominal."""
    if not os.getenv("DATABASE_URL"):
        return 150.0, 2.0, "nominal_fallback"
    try:
        from db.client import get_client

        db = get_client()
        kp_res = db.table("space_weather").select("kp_index").order("recorded_at", desc=True).limit(1).execute()
        f107_res = db.table("space_weather").select("f107_flux").order("recorded_at", desc=True).limit(1).execute()
        kp = float(kp_res.data[0]["kp_index"]) if kp_res.data and kp_res.data[0].get("kp_index") is not None else 2.0
        f107 = float(f107_res.data[0]["f107_flux"]) if f107_res.data and f107_res.data[0].get("f107_flux") is not None else 150.0
        return f107, kp, "noaa_live_db"
    except Exception as exc:
        logger.warning("Space weather DB read failed (%s); using nominal.", exc)
        return 150.0, 2.0, "nominal_fallback"


def _lookup_tle(norad_id: int) -> tuple[str, str] | None:
    if not os.getenv("DATABASE_URL"):
        return None
    try:
        from db.client import get_client

        db = get_client()
        res = (
            db.table("tle_history")
            .select("tle_line1, tle_line2")
            .eq("norad_id", norad_id)
            .eq("is_current", True)
            .limit(1)
            .execute()
        )
        if res.data:
            return str(res.data[0]["tle_line1"]), str(res.data[0]["tle_line2"])
    except Exception as exc:
        logger.warning("TLE lookup for %d failed: %s", norad_id, exc)
    return None


def _import_local_engine():
    """Lazy-import local flight_dynamics/engine.py for dev/stateless fallback."""
    fd_dir = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "services", "flight_dynamics"))
    if fd_dir not in sys.path:
        sys.path.insert(0, fd_dir)
    import engine as local_fd  # type: ignore[import-not-found]

    return local_fd


@router.get("/status")
async def flight_dynamics_status() -> dict[str, Any]:
    url = _fd_url()
    if url:
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                resp = await client.get(f"{url}/health")
            if resp.is_success:
                return {"configured": True, "mode": "microservice", "url": url, **resp.json()}
            return {"configured": True, "mode": "microservice", "status": "degraded", "http_status": resp.status_code}
        except Exception as exc:
            return {"configured": True, "mode": "microservice", "status": "unreachable", "error": str(exc)[:180]}

    # Local in-process fallback when FLIGHT_DYNAMICS_URL is unset
    try:
        eng = _import_local_engine()
        return {"configured": True, "mode": "in_process_fallback", "status": "ok", **eng.get_engine_status()}
    except Exception:
        return {"configured": False, "mode": "unconfigured", "status": "not_configured", "engine": None}


@router.post("/propagate")
async def flight_dynamics_propagate(req: FdPropagateRequest) -> dict[str, Any]:
    tle1, tle2 = (req.tle_line1 or "").strip(), (req.tle_line2 or "").strip()
    tle_source = "user_tle"
    if (not tle1 or not tle2) and req.norad_id:
        found = _lookup_tle(req.norad_id)
        if not found:
            raise HTTPException(status_code=404, detail=f"No current TLE found for NORAD {req.norad_id}")
        tle1, tle2 = found
        tle_source = f"db_norad_{req.norad_id}"
    if not tle1 or not tle2:
        tle1, tle2 = _SAMPLE_ISS_TLE
        tle_source = "sample_iss_tle"

    f107, kp, weather_source = _load_latest_space_weather()
    if req.f107_override is not None:
        f107 = req.f107_override
        weather_source = "user_override"
    if req.kp_override is not None:
        kp = req.kp_override
        weather_source = "user_override"

    body = {
        "tle_line1": tle1,
        "tle_line2": tle2,
        "duration_hours": req.duration_hours,
        "step_sec": req.step_sec,
        "f107": f107,
        "kp": kp,
        "cd": req.cd,
        "cr": req.cr,
        "area_m2": req.area_m2,
        "mass_kg": req.mass_kg,
        "weather_source": weather_source,
    }

    url = _fd_url()
    if url:
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(f"{url}/v1/fd/propagate", json=body)
            if not resp.is_success:
                raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
            data = resp.json()
            data["tle_source"] = tle_source
            return data
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Orekit microservice call failed (%s); falling back to local SciPy DOP853.", exc)

    try:
        eng = _import_local_engine()
        data = eng.propagate_numerical(**body)
        data["tle_source"] = tle_source
        return data
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Numerical propagation failed: {exc}")


@router.post("/cam-plan")
async def flight_dynamics_cam_plan(req: FdCamPlanRequest) -> dict[str, Any]:
    body = req.model_dump()
    url = _fd_url()
    if url:
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(f"{url}/v1/fd/cam-plan", json=body)
            if not resp.is_success:
                raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
            return resp.json()
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Orekit CAM microservice call failed (%s); falling back locally.", exc)

    try:
        eng = _import_local_engine()
        return eng.plan_cam_maneuver(
            altitude_km=req.altitude_km,
            miss_km=req.miss_distance_km,
            target_miss_km=req.target_miss_km,
            lead_time_hours=req.lead_time_hours,
            hbr_m=req.hbr_m,
            sigma_r_m=req.sigma_r_m,
            sigma_t_m=req.sigma_t_m,
            sigma_n_m=req.sigma_n_m,
            mass_kg=req.mass_kg,
            isp_s=req.isp_s,
            covariance_source=req.covariance_source,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"CAM planning failed: {exc}")
