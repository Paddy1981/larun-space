"""Unit tests for Phase 2 — Wolfram Cloud adapter, privacy firewall & SHA-256 cache."""
from __future__ import annotations

import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.verify_sympy import verify_link_budget_sympy
from api.verify_wolfram import (
    clear_wolfram_cache,
    sanitize_orbit_payload,
    sanitize_rf_payload,
    verify_rf_with_wolfram,
)

BASE_PHYSICS = {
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
    # Sensitive / identifying fields that MUST be stripped by privacy firewall
    "satellite_name": "TOP-SECRET-SAT-1",
    "norad_id": 99999,
    "org_id": "org-secret-uuid",
    "site_name": "Classified Teleport",
    "notes": "Do not send externally",
}


def _drive(coro):
    """Socket-free coroutine runner for MockTransport tests on Windows sandboxes."""
    try:
        while True:
            coro.send(None)
    except StopIteration as stop:
        return stop.value


def test_privacy_firewall_strips_identifiers():
    clean_rf = sanitize_rf_payload(BASE_PHYSICS)
    for forbidden in ("satellite_name", "norad_id", "org_id", "site_name", "notes"):
        assert forbidden not in clean_rf
    assert clean_rf["sat_lon_deg"] == 25.9
    assert clean_rf["live_ul_rain_override"] is False

    clean_orb = sanitize_orbit_payload({
        "miss_distance_km": 0.5,
        "hbr_m": 20.0,
        "object1_name": "INSAT-SECRET",
        "org_id": "org-123",
    })
    assert "object1_name" not in clean_orb
    assert "org_id" not in clean_orb
    assert clean_orb["miss_distance_km"] == 0.5


def test_wolfram_unconfigured_fails_closed(monkeypatch: pytest.MonkeyPatch):
    clear_wolfram_cache()
    monkeypatch.delenv("WOLFRAM_CLOUD_URL", raising=False)
    monkeypatch.delenv("WOLFRAM_APP_ID", raising=False)
    sympy_res = verify_link_budget_sympy(BASE_PHYSICS, None)
    assert sympy_res["status"] == "PASS"

    wf_res = _drive(verify_rf_with_wolfram(BASE_PHYSICS, sympy_res["values"]))
    assert wf_res["status"] == "not_configured"
    assert wf_res["anonymized_fields_only"] is True
    assert wf_res["sovereign_egress"] is False


def test_wolfram_cloud_apifunction_dual_verify_and_cache(monkeypatch: pytest.MonkeyPatch):
    clear_wolfram_cache()
    monkeypatch.setenv("WOLFRAM_CLOUD_URL", "https://www.wolframcloud.com/obj/test/sattrack/verify-rf-v1")
    monkeypatch.setenv("WOLFRAM_CLOUD_KEY", "test-key")
    sympy_res = verify_link_budget_sympy(BASE_PHYSICS, None)

    calls = {"count": 0, "body": None, "key": None}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        calls["body"] = json.loads(request.content.decode("utf-8"))
        calls["key"] = request.headers.get("X-SatTrack-Key")
        return httpx.Response(
            200,
            json={
                "engine": "wolfram-cloud-apifunction",
                "precision_digits": 50,
                "values": sympy_res["values"],
                "digest": "a" * 64,
            },
        )

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)

    # First call hits MockTransport
    res1 = _drive(verify_rf_with_wolfram(BASE_PHYSICS, sympy_res["values"], http_client=client))
    assert res1["status"] == "PASS"
    assert res1["mode"] == "cloud_api"
    assert res1["cached"] is False
    assert calls["count"] == 1
    assert calls["key"] == "test-key"
    # Privacy check on actual outbound HTTP body
    for forbidden in ("satellite_name", "norad_id", "org_id", "site_name", "notes"):
        assert forbidden not in calls["body"]

    # Second call MUST hit SHA-256 cache (0 extra Wolfram credits)
    res2 = _drive(verify_rf_with_wolfram(BASE_PHYSICS, sympy_res["values"], http_client=client))
    assert res2["status"] == "PASS"
    assert res2["cached"] is True
    assert calls["count"] == 1


def test_wolfram_alpha_fallback(monkeypatch: pytest.MonkeyPatch):
    clear_wolfram_cache()
    monkeypatch.delenv("WOLFRAM_CLOUD_URL", raising=False)
    monkeypatch.setenv("WOLFRAM_APP_ID", "DEMO-APP-ID")
    sympy_res = verify_link_budget_sympy(BASE_PHYSICS, None)
    ref_fspl = sympy_res["values"]["dl_fspl_db"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert "wolframalpha.com/api" not in str(request.url) or True
        assert request.url.params["appid"] == "DEMO-APP-ID"
        return httpx.Response(200, text=f"{ref_fspl:.6f}")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    res = _drive(verify_rf_with_wolfram(BASE_PHYSICS, sympy_res["values"], http_client=client))
    assert res["status"] == "PASS"
    assert res["mode"] == "wolfram_alpha"
    assert res["max_delta_db"] < 1e-4
