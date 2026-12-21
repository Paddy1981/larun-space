"""Unit tests for Phase 1 — Sovereign SymPy/mpmath verifier & script exports."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.routes_verify import (
    LinkBudgetPhysicsInput,
    OrbitVerifyRequest,
    ScriptExportRequest,
    _wolfram_mode,
    export_verification_script,
)
from api.verify_scripts import (
    generate_matlab_link_script,
    generate_orbit_matlab_script,
    generate_orbit_wolfram_script,
    generate_wolfram_link_script,
)
from api.verify_sympy import foster_2d_pc_mpmath, verify_link_budget_sympy, verify_orbit_sympy

# Es'hail-2 Ku Doha -> Cairo golden physics
ESHAIL2_PHYSICS = {
    "sat_lon_deg": 25.9,
    "uplink_ghz": 14.25,
    "downlink_ghz": 11.45,
    "sat_eirp_dbw": 51.0,
    "sat_gt_dbk": 2.0,
    "ul_lat": 25.2854,
    "ul_lon": 51.531,
    "ul_rain_rate_mmh": 14.0,
    "dl_lat": 30.0444,
    "dl_lon": 31.2357,
    "dl_rain_rate_mmh": 8.0,
    "ul_ant_m": 3.6,
    "dl_ant_m": 0.9,
    "hpa_w": 200.0,
    "symbol_rate_ksps": 27500.0,
    "required_cn_db": 4.03,
    "bits_per_sym": 1.49,
    "target_avail_pct": 99.9,
    "antenna_efficiency": 0.6,
    "roll_off": 0.2,
    "asi_db": 22.0,
    "xpi_db": 25.0,
    "im_db": 24.0,
    "hpa_obo_db": 1.5,
    "impl_loss_db": 1.5,
    "live_ul_rain_override": False,
    "live_dl_rain_override": False,
}


def test_sympy_link_budget_self_consistency_and_precision():
    res = verify_link_budget_sympy(ESHAIL2_PHYSICS, None)
    assert res["engine"] == "sympy-mpmath"
    assert res["precision_digits"] == 50
    assert res["sovereign"] is True
    assert res["status"] == "PASS"
    assert len(res["verification_digest"]) == 64
    assert len(res["latex_steps"]) == 5

    # Feed exact verified values back as simulated client_result -> PASS with ~0 delta
    client_sim = dict(res["values"])
    res2 = verify_link_budget_sympy(ESHAIL2_PHYSICS, client_sim)
    assert res2["status"] == "PASS"
    assert res2["max_delta_db"] < 1e-5

    # Corrupt one value by 0.5 dB -> must FAIL
    bad = dict(res["values"])
    bad["margin_rain_db"] += 0.5
    res3 = verify_link_budget_sympy(ESHAIL2_PHYSICS, bad)
    assert res3["status"] == "FAIL"
    assert res3["max_delta_db"] >= 0.49


def test_sympy_live_rain_override_changes_loss():
    base = verify_link_budget_sympy(ESHAIL2_PHYSICS, None)
    live_phys = dict(ESHAIL2_PHYSICS, live_dl_rain_override=True, dl_rain_rate_mmh=50.0)
    live = verify_link_budget_sympy(live_phys, None)
    assert live["values"]["dl_rain_loss_db"] > base["values"]["dl_rain_loss_db"]
    assert live["values"]["dl_tsys_rain_k"] > base["values"]["dl_tsys_rain_k"]
    assert live["values"]["margin_rain_db"] < base["values"]["margin_rain_db"]


def test_orbit_rtn_foster_pc_and_cam():
    payload = {
        "miss_distance_km": 1.0,
        "rtn_m": {"r": 600.0, "t": 800.0, "n": 0.0},
        "hbr_m": 20.0,
        "sigma_x_m": 500.0,
        "sigma_y_m": 200.0,
        "covariance_source": "parametric_user_sigma",
        "altitude_km": 550.0,
        "lead_time_hours": 24.0,
        "target_miss_km": 5.0,
    }
    res = verify_orbit_sympy(payload)
    assert res["status"] == "PASS"
    assert abs(res["values"]["rtn_norm_km"] - 1.0) < 1e-6
    assert 7.5 < res["values"]["circular_speed_km_s"] < 7.7
    assert res["values"]["foster_pc"] > 0.0
    assert res["values"]["cam_delta_v_m_s"] > 0.0

    # Zero-miss centered Gaussian check: analytical Pc for isotropic sigma=R=20m is 1 - exp(-0.5)
    pc_iso = float(foster_2d_pc_mpmath(0, 20, 20, 20))
    assert abs(pc_iso - (1.0 - 2.718281828459045 ** -0.5)) < 1e-6


def test_script_generators_and_endpoints():
    rf_verified = verify_link_budget_sympy(ESHAIL2_PHYSICS, None)
    m_script = generate_matlab_link_script(ESHAIL2_PHYSICS, rf_verified)
    wl_script = generate_wolfram_link_script(ESHAIL2_PHYSICS, rf_verified)
    assert "assert(abs(margin_rain" in m_script
    assert "VERIFICATION PASS" in m_script
    assert "SetPrecision" in wl_script
    assert rf_verified["verification_digest"] in m_script

    orbit_payload = {"miss_distance_km": 0.5, "hbr_m": 20, "altitude_km": 550, "lead_time_hours": 12, "target_miss_km": 5}
    orb_verified = verify_orbit_sympy(orbit_payload)
    assert "integral2" in generate_orbit_matlab_script(orbit_payload, orb_verified)
    assert "NIntegrate" in generate_orbit_wolfram_script(orbit_payload, orb_verified)

    # Direct schema & route checks (avoids Windows sandbox socketpair hang in TestClient)
    assert _wolfram_mode() in ("not_configured", "cloud_api", "wolfram_alpha")
    parsed_phys = LinkBudgetPhysicsInput(**ESHAIL2_PHYSICS)
    assert parsed_phys.uplink_ghz == 14.25
    parsed_orb = OrbitVerifyRequest(**orbit_payload)
    assert parsed_orb.miss_distance_km == 0.5

    exp_m = export_verification_script(
        ScriptExportRequest(kind="link_budget", format="matlab", payload=ESHAIL2_PHYSICS)
    )
    assert exp_m["filename"] == "sattrack_verify_link_budget.m"
    assert "VERIFICATION PASS" in exp_m["content"]

    exp_wl = export_verification_script(
        ScriptExportRequest(kind="orbit", format="wolfram", payload=orbit_payload)
    )
    assert exp_wl["filename"] == "sattrack_verify_orbit.wl"
    assert "NIntegrate" in exp_wl["content"]
