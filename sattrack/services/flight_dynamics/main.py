"""SatTrack — Standalone CPU-only Orekit Numerical Flight-Dynamics Microservice."""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from engine import (
    analyze_conjunction_bplane,
    get_engine_status,
    plan_cam_maneuver,
    propagate_numerical,
)

app = FastAPI(title="SatTrack Flight Dynamics (Orekit)", version="1.0.0")


class PropagateRequest(BaseModel):
    tle_line1: str
    tle_line2: str
    duration_hours: float = Field(24.0, ge=0.2, le=168.0)
    step_sec: float = Field(900.0, ge=60.0, le=3600.0)
    f107: float = Field(150.0, ge=50.0, le=400.0)
    kp: float = Field(2.0, ge=0.0, le=9.0)
    cd: float = Field(2.2, ge=0.1, le=5.0)
    cr: float = Field(1.4, ge=0.0, le=3.0)
    area_m2: float = Field(10.0, ge=0.01, le=1000.0)
    mass_kg: float = Field(1000.0, ge=0.5, le=100000.0)
    weather_source: str = "nominal_fallback"


class BPlaneRequest(BaseModel):
    miss_distance_km: float = Field(..., ge=0.0)
    relative_speed_km_s: float | None = Field(default=None, ge=0.0)
    rtn_m: dict[str, float | None] | None = None
    hbr_m: float = Field(20.0, ge=0.1, le=1000.0)
    sigma_r_m: float = Field(150.0, gt=0.0)
    sigma_t_m: float = Field(400.0, gt=0.0)
    sigma_n_m: float = Field(200.0, gt=0.0)
    covariance_source: str = "parametric_user_sigma"


class CamPlanRequest(BaseModel):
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


@app.get("/health")
def health() -> dict:
    return {"status": "ok", **get_engine_status()}


@app.post("/v1/fd/propagate")
def fd_propagate(req: PropagateRequest) -> dict:
    try:
        return propagate_numerical(**req.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/v1/fd/conjunction-bplane")
def fd_bplane(req: BPlaneRequest) -> dict:
    return analyze_conjunction_bplane(
        miss_km=req.miss_distance_km,
        rel_speed_km_s=req.relative_speed_km_s,
        rtn_m=req.rtn_m,
        hbr_m=req.hbr_m,
        sigma_r_m=req.sigma_r_m,
        sigma_t_m=req.sigma_t_m,
        sigma_n_m=req.sigma_n_m,
        covariance_source=req.covariance_source,
    )


@app.post("/v1/fd/cam-plan")
def fd_cam_plan(req: CamPlanRequest) -> dict:
    return plan_cam_maneuver(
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
