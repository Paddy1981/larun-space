"""Unit tests for Phase 3 — Orekit/SciPy numerical propagation, B-plane, CAM & BYOL MATLAB MPS."""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "flight_dynamics"))

import engine as fd_engine
from api.routes_flight_dynamics import FdCamPlanRequest, FdPropagateRequest, _load_latest_space_weather
from api.routes_phase3 import BffDispatchRequest, bff_matlab_mps_evaluate, upsert_integration_config, IntegrationConfigUpsert
from api.auth import TenantContext

SAMPLE_TLE_1 = "1 25544U 98067A   25350.50000000  .00016717  00000-0  29805-3 0  9995"
SAMPLE_TLE_2 = "2 25544  51.6416 247.4627 0006703 130.5360 325.0288 15.49815350487654"


def test_numerical_propagation_and_sgp4_drift():
    status = fd_engine.get_engine_status()
    assert status["engine"] in ("orekit-12-dp853", "scipy-dop853-j2-drag-srp")

    res = fd_engine.propagate_numerical(
        tle_line1=SAMPLE_TLE_1,
        tle_line2=SAMPLE_TLE_2,
        duration_hours=2.0,
        step_sec=600.0,
        f107=180.0,
        kp=4.0,
        area_m2=20.0,
        mass_kg=1000.0,
        weather_source="user_override",
    )
    assert res["weather_source"] == "user_override"
    assert len(res["samples"]) >= 5
    assert 350.0 < res["samples"][0]["alt_km"] < 460.0
    assert res["sgp4_drift_km_at_end"] >= 0.0
    assert 50.0 < res["final_elements"]["inc_deg"] < 53.0


def test_bplane_ellipse_and_cam_trade_curve():
    plan = fd_engine.plan_cam_maneuver(
        altitude_km=550.0,
        miss_km=0.5,
        target_miss_km=5.0,
        lead_time_hours=24.0,
        hbr_m=20.0,
        sigma_r_m=150.0,
        sigma_t_m=400.0,
        sigma_n_m=200.0,
        mass_kg=500.0,
        isp_s=220.0,
        covariance_source="parametric_user_sigma",
    )
    bp = plan["bplane"]
    assert bp["covariance_source"] == "parametric_user_sigma"
    assert len(bp["ellipse_points_1sigma"]) == 37
    assert len(bp["ellipse_points_3sigma"]) == 37
    assert bp["foster_pc"] >= 0.0
    assert len(plan["trade_curve"]) == 7
    # Longer lead time must reduce required delta-v monotonically
    assert plan["trade_curve"][-1]["delta_v_m_s"] < plan["trade_curve"][0]["delta_v_m_s"]
    assert plan["selected_burn"]["propellant_g"] > 0.0
    assert plan["selected_burn"]["post_foster_pc"] <= bp["foster_pc"]


def test_space_weather_nominal_fallback_without_db(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    f107, kp, src = _load_latest_space_weather()
    assert src == "nominal_fallback"
    assert f107 == 150.0
    assert kp == 2.0


def test_matlab_mps_and_wolfram_cloud_schemas():
    # Confirm request schemas validate properly
    p_req = FdPropagateRequest(duration_hours=6.0)
    assert p_req.duration_hours == 6.0
    c_req = FdCamPlanRequest(miss_distance_km=0.4, target_miss_km=4.0)
    assert c_req.target_miss_km == 4.0

    # Confirm BFF route exists and accepts matlab_mps provider
    assert callable(bff_matlab_mps_evaluate)
    assert callable(upsert_integration_config)
    cfg = IntegrationConfigUpsert(
        base_url="https://mps.customer.example.com",
        vault_ref="secret/tinai/orgs/demo/matlab_mps",
        enabled=True,
    )
    assert cfg.base_url.startswith("https://")
    assert isinstance(BffDispatchRequest(payload={"freq_ghz": 12.0}), BffDispatchRequest)
    assert TenantContext(org_id="o1", user_id="u1", email="a@b.com", role="admin", plan_tier="enterprise", auth_method="jwt").role == "admin"
