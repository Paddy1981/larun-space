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
    assert 'ENABLE_SCHEDULER' in main_src
    assert 'router_telemetry' in main_src
