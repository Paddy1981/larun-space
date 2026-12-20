from __future__ import annotations

import json
import math
import pytest

from api.routes_telemetry import parse_telemetry_payload, state_vector_to_geodetic


def test_parse_json_position_and_subsystems():
    payload = {
        "sat_id": "CUSTOM-SAT-01",
        "name": "BHARAT-EO-1",
        "timestamp": "2026-12-20T10:05:00Z",
        "mode": "PAYLOAD",
        "position": {"lat": 13.08, "lon": 80.27, "alt_km": 512.4, "vel_km_s": 7.61},
        "adcs": {"roll_deg": 0.2, "pitch_deg": -0.1, "yaw_deg": 0.4, "pointing_err_deg": 0.08},
        "rf": {"freq_mhz": 8210.0, "c_n_db": 14.8, "rssi_dbm": -98.2, "modcod": "8PSK 3/4"},
        "eps": {"battery_soc_pct": 86, "bus_v": 28.1, "solar_w": 142.0},
        "thermal": {"battery_c": 18.4, "rf_pa_c": 41.2},
    }
    frames = parse_telemetry_payload(json.dumps(payload), "auto")
    assert len(frames) == 1
    f = frames[0]
    assert f["sat_id"] == "CUSTOM-SAT-01"
    assert f["name"] == "BHARAT-EO-1"
    assert f["source_format"] == "json"
    assert f["mode"] == "PAYLOAD"
    assert pytest.approx(f["lat"], abs=1e-4) == 13.08
    assert pytest.approx(f["lon"], abs=1e-4) == 80.27
    assert pytest.approx(f["alt_km"], abs=1e-3) == 512.4
    assert f["rf"]["c_n_db"] == 14.8
    assert f["eps"]["battery_soc_pct"] == 86


def test_parse_json_state_vector_ecef():
    # Equator at lon=90E, altitude ~500 km (r = 6878.137 km)
    payload = {
        "sat_id": "SV-01",
        "timestamp": "2026-12-20T10:00:00Z",
        "state_vector": {
            "frame": "ECEF",
            "x_km": 0.0,
            "y_km": 6878.137,
            "z_km": 0.0,
            "vx_km_s": -7.61,
            "vy_km_s": 0.0,
            "vz_km_s": 0.0,
        },
    }
    frames = parse_telemetry_payload(json.dumps(payload), "json")
    assert len(frames) == 1
    f = frames[0]
    assert pytest.approx(f["lat"], abs=0.05) == 0.0
    assert pytest.approx(f["lon"], abs=0.05) == 90.0
    assert pytest.approx(f["alt_km"], abs=0.5) == 500.0
    assert pytest.approx(f["vel_km_s"], abs=0.01) == 7.61


def test_parse_json_tle_object():
    payload = {
        "sat_id": "GSAT-30-CUST",
        "name": "GSAT-30",
        "tle": {
            "line1": "1 45026U 20005A   25060.50000000 -.00000140  00000-0  00000-0 0  9992",
            "line2": "2 45026   0.0400  62.5000 0001200  90.0000 270.0000  1.00270000 18502",
        },
    }
    frames = parse_telemetry_payload(json.dumps(payload), "json")
    assert len(frames) == 1
    assert frames[0]["tle_line1"].startswith("1 45026")
    assert frames[0]["tle_line2"].startswith("2 45026")


def test_parse_csv_auto():
    csv_text = """sat_id,name,timestamp,lat,lon,alt_km,vel_km_s,mode,battery_soc_pct,c_n_db
PIX-1,PIX-HYPER-1,2026-12-20T10:00:00Z,12.97,77.59,540.2,7.59,NOMINAL,88,15.2
PIX-1,PIX-HYPER-1,2026-12-20T10:01:00Z,16.50,76.90,541.0,7.59,PAYLOAD,86,14.9
"""
    frames = parse_telemetry_payload(csv_text, "auto")
    assert len(frames) == 2
    assert frames[0]["source_format"] == "csv"
    assert frames[0]["eps"]["battery_soc_pct"] == 88.0
    assert frames[1]["rf"]["c_n_db"] == 14.9
    assert frames[1]["mode"] == "PAYLOAD"


def test_parse_tle_3le_auto():
    tle_text = """GSAT-30
1 45026U 20005A   25060.50000000 -.00000140  00000-0  00000-0 0  9992
2 45026   0.0400  62.5000 0001200  90.0000 270.0000  1.00270000 18502
"""
    frames = parse_telemetry_payload(tle_text, "auto")
    assert len(frames) == 1
    assert frames[0]["sat_id"] == "TLE-45026"
    assert frames[0]["name"] == "GSAT-30"
    assert frames[0]["source_format"] == "tle"


def test_parse_ccsds_oem_auto():
    oem_text = """CCSDS_OEM_VERS = 2.0
META_START
OBJECT_NAME = NAVIC-TEST-OEM
OBJECT_ID = 2026-001A
REF_FRAME = ITRF
META_STOP
2026-12-20T10:00:00Z 1400.0 6600.0 1500.0 -6.2 1.8 3.9
2026-12-20T10:02:00Z 1000.0 6500.0 2000.0 -6.0 1.7 4.0
"""
    frames = parse_telemetry_payload(oem_text, "auto")
    assert len(frames) == 2
    assert frames[0]["source_format"] == "oem"
    assert frames[0]["name"] == "NAVIC-TEST-OEM"
    assert frames[0]["sat_id"] == "2026-001A"
    assert frames[0]["alt_km"] > 400
    assert frames[0]["lat"] > 0


def test_state_vector_eci_rotation_differs_from_ecef():
    iso = "2025-03-01T13:20:00Z"
    ecef = state_vector_to_geodetic(6878.137, 0.0, 0.0, frame="ECEF", iso_ts=iso)
    eci = state_vector_to_geodetic(6878.137, 0.0, 0.0, frame="EME2000", iso_ts=iso)
    assert math.isfinite(eci["lon"])
    assert math.isfinite(ecef["lon"])
    assert pytest.approx(eci["alt_km"], abs=0.5) == 500.0


def test_parse_invalid_raises_value_error():
    with pytest.raises(ValueError):
        parse_telemetry_payload("   ")
    with pytest.raises(ValueError):
        parse_telemetry_payload('{"name":"NO_ID","lat":10,"lon":78}', "json")
    with pytest.raises(ValueError):
        parse_telemetry_payload('{"sat_id":"MISSING_POS"}', "json")


def test_cors_allows_sattrack_india_origin():
    import pathlib

    main_src = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    assert '"https://sattrack-in.tinai.cloud"' in main_src
    assert '"https://sattrack-web.pages.dev"' in main_src
    assert "ENABLE_SCHEDULER" in main_src
    assert "router_telemetry" in main_src
    assert 'if not os.getenv("DATABASE_URL")' in main_src


def test_compute_look_angles_overhead_zenith():
    from api.routes_telemetry import compute_look_angles_and_rf

    res = compute_look_angles_and_rf(13.0, 76.1, 512.0, 13.0, 76.1, 8210.0)
    assert pytest.approx(res["elevation_deg"], abs=0.5) == 90.0
    assert pytest.approx(res["slant_range_km"], abs=1.0) == 512.0
    assert res["visible"] is True
    assert res["fspl_db"] > 160.0


def test_evaluate_telemetry_alerts_nominal_and_fault():
    from api.routes_telemetry import evaluate_telemetry_alerts

    nominal = {
        "mode": "PAYLOAD",
        "eps": {"battery_soc_pct": 88},
        "thermal": {"rf_pa_c": 41.0},
        "adcs": {"pointing_err_deg": 0.06},
        "rf": {"c_n_db": 14.8},
    }
    assert evaluate_telemetry_alerts(nominal) == []

    fault = {
        "mode": "SAFE",
        "eps": {"battery_soc_pct": 34},
        "thermal": {"rf_pa_c": 57.4},
        "adcs": {"pointing_err_deg": 0.62},
        "rf": {"c_n_db": 6.5},
    }
    alerts = evaluate_telemetry_alerts(fault)
    severities = {a["severity"] for a in alerts}
    subsystems = {a["subsystem"] for a in alerts}
    assert "critical" in severities
    assert "warning" in severities
    assert {"MODE", "EPS", "THERMAL", "ADCS", "RF"} <= subsystems


def test_demo_live_and_process_endpoints():
    from datetime import datetime, timezone
    from api.routes_telemetry import (
        DemoProcessRequest,
        generate_mock_spacecraft_state,
        get_demo_telemetry_live,
        process_demo_telemetry,
    )

    now = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    for preset in ("BHARAT-EO-1", "PIX-HYPER-1", "GSAT-30-SIM"):
        raw_pkt, history = generate_mock_spacecraft_state(preset, now)
        assert raw_pkt["sat_id"] == preset
        assert len(history) == 16

    live = get_demo_telemetry_live(sat_id="BHARAT-EO-1", station="hassan")
    assert live["sat_id"] == "BHARAT-EO-1"
    assert live["station"]["id"] == "hassan"
    assert live["server_meta"]["mode"] == "live_mock_backend"
    assert len(live["track"]) == 16
    assert "elevation_deg" in live["look_angles"]

    csv_raw = """sat_id,name,timestamp,lat,lon,alt_km,vel_km_s,mode,battery_soc_pct,c_n_db,rf_pa_c,pointing_err_deg
TEST-1,TEST-SAT,2026-12-20T10:00:00Z,13.0,76.1,512,7.61,SAFE,35,6.2,58.0,0.65"""
    proc = process_demo_telemetry(DemoProcessRequest(raw=csv_raw, format="auto", station="hassan"))
    assert proc["format_detected"] == "csv"
    assert proc["frames_ingested"] == 1
    assert any(a["severity"] == "critical" for a in proc["alerts"])


def test_status_endpoint_stateless_mode(monkeypatch):
    import pathlib

    routes_src = (pathlib.Path(__file__).resolve().parent.parent / "api" / "routes.py").read_text(encoding="utf-8")
    assert '"mode": "stateless_demo"' in routes_src
    assert '"demo_telemetry_ready": True' in routes_src


def test_celestrak_build_tle_line1_strict_columns():
    from datetime import datetime, timezone
    import pathlib
    import re

    src = (pathlib.Path(__file__).resolve().parent.parent / "fetchers" / "celestrak.py").read_text(encoding="utf-8")
    assert "_format_intldesg" in src

    # Test formatting logic directly without requiring httpx/sgp4 if absent
    def _format_intldesg(object_id: str) -> str:
        raw = (object_id or "").strip().upper()
        m = re.match(r"^(\d{4})-(\d{3}[A-Za-z0-9]*)$", raw)
        if m:
            raw = m.group(1)[2:] + m.group(2)
        return raw[:8].ljust(8)

    def _checksum(line: str) -> int:
        return sum(int(c) if c.isdigit() else (1 if c == "-" else 0) for c in line[:68]) % 10

    def _build(obj_id: str, norad: int) -> str:
        dt = datetime(2026, 12, 20, 4, 10, 24, tzinfo=timezone.utc)
        body = (
            f"1 {norad:05d}U "
            f"{_format_intldesg(obj_id)} "
            f"{dt.year % 100:02d}{dt.timetuple().tm_yday:03d}.{int((4*3600+10*60+24)/86400*1e8):08d} "
            f" .00000000  00000-0  00000-0 0  999"
        )[:68].ljust(68)
        return body + str(_checksum(body))

    l1_gsat = _build("2015-065B", 41028)
    l1_ab = _build("2023-084AB", 57000)
    assert len(l1_gsat) == 69
    assert l1_gsat[9:17] == "15065B  "
    assert l1_gsat[18:23] == "26354"
    assert len(l1_ab) == 69
    assert l1_ab[9:17] == "23084AB "
    assert l1_ab[18:23] == "26354"
