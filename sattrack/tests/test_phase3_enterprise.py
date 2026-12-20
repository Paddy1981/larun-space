"""Phase 3 unit tests: capacity summary math, compliance templates, DMCA builder & RBAC guards."""
from __future__ import annotations

import os
import sys
from datetime import date

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.auth import TenantContext, require_role
from api.routes_phase3 import build_dmca_notice, compute_capacity_summary, get_compliance_template


def test_compute_capacity_summary() -> None:
    tps = [
        {"bandwidth_mhz": 36, "allocated_bw_mhz": 36},
        {"bandwidth_mhz": 36, "allocated_bw_mhz": 18},
        {"bandwidth_mhz": 28, "allocated_bw_mhz": 0},
    ]
    contracts = [
        {"id": "c1", "customer_name": "Alpha TV", "monthly_usd": 100000, "expiry_date": "2027-02-01", "status": "active"},
        {"id": "c2", "customer_name": "Beta Media", "monthly_usd": 50000, "expiry_date": "2028-06-01", "status": "active"},
        {"id": "c3", "customer_name": "Old Corp", "monthly_usd": 20000, "expiry_date": "2026-01-01", "status": "expired"},
    ]
    summary = compute_capacity_summary(tps, contracts, today=date(2026, 12, 20))
    assert summary["total_bw_mhz"] == 100.0
    assert summary["allocated_bw_mhz"] == 54.0
    assert summary["utilization_pct"] == 54.0
    assert summary["mrr_usd"] == 150000.0
    assert summary["arr_usd"] == 1800000.0
    assert len(summary["expiring_within_90d"]) == 1
    assert summary["expiring_within_90d"][0]["customer_name"] == "Alpha TV"


def test_get_compliance_template() -> None:
    iso = get_compliance_template("ISO 27001")
    iec = get_compliance_template("IEC 62443")
    assert len(iso) >= 4
    assert len(iec) >= 3
    with pytest.raises(ValueError):
        get_compliance_template("UNKNOWN-STD")


def test_build_dmca_notice() -> None:
    notice = build_dmca_notice(
        {
            "id": "case-42",
            "channel_name": "Sports HD 1",
            "source_url": "https://pirate.example/live.m3u8",
            "source_ip": "198.51.100.12",
            "asn": "AS64496",
            "geo_country": "EG",
            "phash_similarity": 0.94,
        },
        "Acme Broadcast",
    )
    assert "Acme Broadcast" in notice
    assert "Sports HD 1" in notice
    assert "https://pirate.example/live.m3u8" in notice
    assert "0.94" in notice


def test_phase3_rbac_matrix() -> None:
    def _ctx(role: str) -> TenantContext:
        return TenantContext(user_id="u", email="u@ex.com", org_id="o", role=role, plan_tier="enterprise", auth_method="jwt")

    cap_guard = require_role({"admin", "commercial"})
    guard_guard = require_role({"admin", "content_protection"})
    safe_guard = require_role({"admin", "compliance"})

    assert cap_guard(_ctx("commercial")).role == "commercial"
    with pytest.raises(HTTPException) as e1:
        guard_guard(_ctx("commercial"))
    assert e1.value.status_code == 403

    assert safe_guard(_ctx("compliance")).role == "compliance"
    with pytest.raises(HTTPException) as e2:
        cap_guard(_ctx("compliance"))
    assert e2.value.status_code == 403

    assert guard_guard(_ctx("content_protection")).role == "content_protection"
    with pytest.raises(HTTPException) as e3:
        safe_guard(_ctx("content_protection"))
    assert e3.value.status_code == 403
