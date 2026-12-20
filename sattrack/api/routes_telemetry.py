"""
SatTrack — Plug-and-Play Customer Telemetry Ingest Routes

Supports:
  - Canonical JSON (single frame or list of frames)
  - CSV with flexible column headers
  - TLE / 3LE sets
  - CCSDS OEM ephemeris state vectors (ECEF / ITRF / ECI / J2000 / EME2000)

All endpoints enforce TenantContext and PostgreSQL RLS via tenant_tx().
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from api.auth import TenantContext, get_tenant_context, tenant_tx

router = APIRouter(prefix="/v1/telemetry", tags=["Customer Telemetry Ingest"])

# WGS-84 ellipsoid constants
_WGS84_A = 6378.137
_WGS84_F = 1.0 / 298.257223563
_WGS84_E2 = _WGS84_F * (2.0 - _WGS84_F)


# ── Pure Helpers (unit-tested, zero DB dependency) ────────────────────────────

def _parse_iso_utc(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO timestamp: {raw}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _gmst_radians(dt: datetime) -> float:
    """Greenwich Mean Sidereal Time (radians) from UTC datetime (IAU 1982 approx)."""
    dt_utc = dt.astimezone(timezone.utc)
    jd = dt_utc.timestamp() / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    gmst_deg = (
        280.46061837
        + 360.98564736629 * (jd - 2451545.0)
        + 0.000387933 * (t ** 2)
        - (t ** 3) / 38710000.0
    )
    gmst_deg = gmst_deg % 360.0
    return math.radians(gmst_deg)


def state_vector_to_geodetic(
    x_km: float,
    y_km: float,
    z_km: float,
    vx_km_s: float = 0.0,
    vy_km_s: float = 0.0,
    vz_km_s: float = 0.0,
    frame: str = "ECEF",
    iso_ts: str | None = None,
) -> dict[str, float]:
    """Convert ECEF (ITRF/ECEF) or ECI (EME2000/J2000/ICRF) state vector to WGS-84 geodetic."""
    norm_frame = (frame or "ECEF").strip().upper()
    if norm_frame in {"EME2000", "J2000", "ICRF", "ECI", "TEME", "GCRF"}:
        dt = _parse_iso_utc(iso_ts)
        theta = _gmst_radians(dt)
        cos_t = math.cos(theta)
        sin_t = math.sin(theta)
        ex = cos_t * x_km + sin_t * y_km
        ey = -sin_t * x_km + cos_t * y_km
        ez = z_km
    else:
        ex, ey, ez = x_km, y_km, z_km

    lon = math.atan2(ey, ex)
    p = math.hypot(ex, ey)
    if p < 1e-9:
        lat = math.copysign(math.pi / 2.0, ez)
        alt_km = abs(ez) - _WGS84_A * math.sqrt(1.0 - _WGS84_E2)
    else:
        lat = math.atan2(ez, p * (1.0 - _WGS84_E2))
        alt_km = 0.0
        for _ in range(6):
            sin_lat = math.sin(lat)
            n = _WGS84_A / math.sqrt(1.0 - _WGS84_E2 * sin_lat * sin_lat)
            alt_km = p / max(math.cos(lat), 1e-12) - n
            lat = math.atan2(ez, p * (1.0 - _WGS84_E2 * n / (n + alt_km)))

    vel_km_s = math.sqrt(vx_km_s ** 2 + vy_km_s ** 2 + vz_km_s ** 2)
    return {
        "lat": round(math.degrees(lat), 5),
        "lon": round(math.degrees(lon), 5),
        "alt_km": round(alt_km, 3),
        "vel_km_s": round(vel_km_s, 4),
    }


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _clean_sub(obj: Any) -> dict[str, Any] | None:
    if not isinstance(obj, dict):
        return None
    cleaned = {k: v for k, v in obj.items() if v is not None and v != ""}
    return cleaned or None


def _normalize_json_frame(item: dict[str, Any]) -> dict[str, Any]:
    sat_id = str(item.get("sat_id") or item.get("norad_id") or item.get("id") or "").strip()
    if not sat_id:
        raise ValueError("JSON telemetry frame missing required field 'sat_id'")
    name = str(item.get("name") or sat_id).strip()
    ts_raw = item.get("timestamp") or item.get("recorded_at") or item.get("epoch")
    dt = _parse_iso_utc(ts_raw)
    iso_ts = dt.isoformat().replace("+00:00", "Z")

    lat = _to_float(item.get("lat"))
    lon = _to_float(item.get("lon"))
    alt_km = _to_float(item.get("alt_km"))
    vel_km_s = _to_float(item.get("vel_km_s"))

    pos = item.get("position")
    if isinstance(pos, dict):
        lat = _to_float(pos.get("lat")) if pos.get("lat") is not None else lat
        lon = _to_float(pos.get("lon")) if pos.get("lon") is not None else lon
        alt_km = _to_float(pos.get("alt_km")) if pos.get("alt_km") is not None else alt_km
        vel_km_s = _to_float(pos.get("vel_km_s")) if pos.get("vel_km_s") is not None else vel_km_s

    sv = item.get("state_vector")
    if isinstance(sv, dict):
        x = _to_float(sv.get("x_km", sv.get("x")))
        y = _to_float(sv.get("y_km", sv.get("y")))
        z = _to_float(sv.get("z_km", sv.get("z")))
        vx = _to_float(sv.get("vx_km_s", sv.get("vx"))) or 0.0
        vy = _to_float(sv.get("vy_km_s", sv.get("vy"))) or 0.0
        vz = _to_float(sv.get("vz_km_s", sv.get("vz"))) or 0.0
        frame = str(sv.get("frame") or "ECEF")
        if x is not None and y is not None and z is not None:
            geo = state_vector_to_geodetic(x, y, z, vx, vy, vz, frame, iso_ts)
            lat = geo["lat"]
            lon = geo["lon"]
            alt_km = geo["alt_km"]
            if geo["vel_km_s"] > 0:
                vel_km_s = geo["vel_km_s"]

    tle_line1: str | None = None
    tle_line2: str | None = None
    tle = item.get("tle")
    if isinstance(tle, dict):
        tle_line1 = str(tle.get("line1") or "").strip() or None
        tle_line2 = str(tle.get("line2") or "").strip() or None
    else:
        tle_line1 = str(item.get("tle_line1") or "").strip() or None
        tle_line2 = str(item.get("tle_line2") or "").strip() or None

    if lat is None and lon is None and not (tle_line1 and tle_line2):
        raise ValueError(
            f"Telemetry frame for '{sat_id}' must include position (lat/lon/alt_km), state_vector, or tle"
        )

    return {
        "sat_id": sat_id,
        "name": name,
        "source_format": "json",
        "recorded_at": iso_ts,
        "lat": lat,
        "lon": lon,
        "alt_km": alt_km,
        "vel_km_s": vel_km_s,
        "tle_line1": tle_line1,
        "tle_line2": tle_line2,
        "mode": str(item.get("mode") or "NOMINAL").upper(),
        "adcs": _clean_sub(item.get("adcs")),
        "rf": _clean_sub(item.get("rf")),
        "eps": _clean_sub(item.get("eps")),
        "thermal": _clean_sub(item.get("thermal")),
        "propulsion": _clean_sub(item.get("propulsion")),
        "raw_payload": item,
    }


def _parse_json(raw_text: str) -> list[dict[str, Any]]:
    data = json.loads(raw_text)
    if isinstance(data, dict) and isinstance(data.get("frames"), list):
        items = data["frames"]
    elif isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = [data]
    else:
        raise ValueError("JSON telemetry must be an object or array of frames")
    if not items:
        raise ValueError("JSON telemetry contains no frames")
    return [_normalize_json_frame(it) for it in items if isinstance(it, dict)]


def _parse_csv(raw_text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(raw_text.strip()))
    if not reader.fieldnames:
        raise ValueError("CSV telemetry missing header row")
    frames: list[dict[str, Any]] = []
    for row in reader:
        norm = {k.strip().lower(): (v.strip() if v is not None else "") for k, v in row.items() if k}
        sat_id = norm.get("sat_id") or norm.get("norad_id") or norm.get("id") or ""
        if not sat_id:
            continue
        ts = _parse_iso_utc(norm.get("timestamp") or norm.get("recorded_at") or norm.get("epoch"))
        lat = _to_float(norm.get("lat") or norm.get("latitude"))
        lon = _to_float(norm.get("lon") or norm.get("longitude"))
        alt_km = _to_float(norm.get("alt_km") or norm.get("alt") or norm.get("altitude_km"))
        vel_km_s = _to_float(norm.get("vel_km_s") or norm.get("velocity_km_s"))
        if lat is None or lon is None:
            raise ValueError(f"CSV row for '{sat_id}' missing lat/lon values")

        adcs = _clean_sub({
            "roll_deg": _to_float(norm.get("roll_deg")),
            "pitch_deg": _to_float(norm.get("pitch_deg")),
            "yaw_deg": _to_float(norm.get("yaw_deg")),
            "pointing_err_deg": _to_float(norm.get("pointing_err_deg")),
        })
        rf = _clean_sub({
            "freq_mhz": _to_float(norm.get("freq_mhz")),
            "c_n_db": _to_float(norm.get("c_n_db")),
            "rssi_dbm": _to_float(norm.get("rssi_dbm")),
            "modcod": norm.get("modcod") or None,
        })
        eps = _clean_sub({
            "battery_soc_pct": _to_float(norm.get("battery_soc_pct")),
            "bus_v": _to_float(norm.get("bus_v")),
            "solar_w": _to_float(norm.get("solar_w")),
        })
        thermal = _clean_sub({
            "battery_c": _to_float(norm.get("battery_c")),
            "rf_pa_c": _to_float(norm.get("rf_pa_c")),
        })

        frames.append({
            "sat_id": sat_id,
            "name": norm.get("name") or sat_id,
            "source_format": "csv",
            "recorded_at": ts.isoformat().replace("+00:00", "Z"),
            "lat": lat,
            "lon": lon,
            "alt_km": alt_km,
            "vel_km_s": vel_km_s,
            "tle_line1": None,
            "tle_line2": None,
            "mode": (norm.get("mode") or "NOMINAL").upper(),
            "adcs": adcs,
            "rf": rf,
            "eps": eps,
            "thermal": thermal,
            "propulsion": None,
            "raw_payload": norm,
        })
    if not frames:
        raise ValueError("CSV telemetry contained no valid rows")
    return frames


def _parse_tle(raw_text: str) -> list[dict[str, Any]]:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    frames: list[dict[str, Any]] = []
    i = 0
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    while i < len(lines):
        if lines[i].startswith("1 ") and i + 1 < len(lines) and lines[i + 1].startswith("2 "):
            l1, l2 = lines[i], lines[i + 1]
            norad = l1[2:7].strip()
            name = f"NORAD-{norad}"
            i += 2
        elif (
            i + 2 < len(lines)
            and not lines[i].startswith("1 ")
            and lines[i + 1].startswith("1 ")
            and lines[i + 2].startswith("2 ")
        ):
            name = lines[i].removeprefix("0 ").strip()
            l1, l2 = lines[i + 1], lines[i + 2]
            norad = l1[2:7].strip()
            i += 3
        else:
            i += 1
            continue

        frames.append({
            "sat_id": f"TLE-{norad}",
            "name": name or f"NORAD-{norad}",
            "source_format": "tle",
            "recorded_at": now_iso,
            "lat": None,
            "lon": None,
            "alt_km": None,
            "vel_km_s": None,
            "tle_line1": l1,
            "tle_line2": l2,
            "mode": "NOMINAL",
            "adcs": None,
            "rf": None,
            "eps": None,
            "thermal": None,
            "propulsion": None,
            "raw_payload": {"name": name, "line1": l1, "line2": l2},
        })
    if not frames:
        raise ValueError("No valid TLE / 3LE pairs found")
    return frames


def _parse_oem(raw_text: str) -> list[dict[str, Any]]:
    obj_name = "OEM-OBJECT"
    obj_id = "OEM-SAT"
    ref_frame = "EME2000"
    frames: list[dict[str, Any]] = []
    vec_re = re.compile(
        r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)\s+"
        r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
        r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
        r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)"
        r"(?:\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
        r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+"
        r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?))?"
    )
    for raw_ln in raw_text.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("COMMENT"):
            continue
        upper = ln.upper()
        if upper.startswith("OBJECT_NAME"):
            obj_name = ln.split("=", 1)[1].strip() if "=" in ln else obj_name
            continue
        if upper.startswith("OBJECT_ID"):
            obj_id = ln.split("=", 1)[1].strip() if "=" in ln else obj_id
            continue
        if upper.startswith("REF_FRAME"):
            ref_frame = ln.split("=", 1)[1].strip().upper() if "=" in ln else ref_frame
            continue
        m = vec_re.match(ln)
        if m:
            iso_ts = _parse_iso_utc(m.group(1)).isoformat().replace("+00:00", "Z")
            x, y, z = float(m.group(2)), float(m.group(3)), float(m.group(4))
            vx = float(m.group(5)) if m.group(5) is not None else 0.0
            vy = float(m.group(6)) if m.group(6) is not None else 0.0
            vz = float(m.group(7)) if m.group(7) is not None else 0.0
            geo = state_vector_to_geodetic(x, y, z, vx, vy, vz, ref_frame, iso_ts)
            frames.append({
                "sat_id": obj_id or obj_name,
                "name": obj_name,
                "source_format": "oem",
                "recorded_at": iso_ts,
                "lat": geo["lat"],
                "lon": geo["lon"],
                "alt_km": geo["alt_km"],
                "vel_km_s": geo["vel_km_s"] if geo["vel_km_s"] > 0 else None,
                "tle_line1": None,
                "tle_line2": None,
                "mode": "NOMINAL",
                "adcs": None,
                "rf": None,
                "eps": None,
                "thermal": None,
                "propulsion": None,
                "raw_payload": {"frame": ref_frame, "x_km": x, "y_km": y, "z_km": z, "vx": vx, "vy": vy, "vz": vz},
            })
    if not frames:
        raise ValueError("No valid CCSDS OEM state vectors found")
    return frames


def parse_telemetry_payload(raw_text: str, fmt: str = "auto") -> list[dict[str, Any]]:
    """Auto-detect or parse JSON, CSV, TLE/3LE, or CCSDS OEM telemetry text."""
    trimmed = (raw_text or "").strip()
    if not trimmed:
        raise ValueError("Telemetry payload is empty")

    target = (fmt or "auto").strip().lower()
    if target == "auto":
        if trimmed.startswith("{") or trimmed.startswith("["):
            target = "json"
        elif "CCSDS_OEM_VERS" in trimmed.upper() or "META_START" in trimmed.upper():
            target = "oem"
        elif re.search(r"^1 \d{5}[A-Z ]", trimmed, flags=re.MULTILINE):
            target = "tle"
        else:
            target = "csv"

    if target == "json":
        return _parse_json(trimmed)
    if target == "csv":
        return _parse_csv(trimmed)
    if target == "tle":
        return _parse_tle(trimmed)
    if target == "oem":
        return _parse_oem(trimmed)
    raise ValueError(f"Unsupported telemetry format: {fmt}")


# ── Pydantic Models ───────────────────────────────────────────────────────────

class TelemetryIngestRequest(BaseModel):
    raw: str | None = None
    format: Literal["auto", "json", "csv", "tle", "oem"] = "auto"
    frames: list[dict[str, Any]] | None = None
    sat_id: str | None = None
    name: str | None = None
    timestamp: str | None = None
    mode: str | None = None
    position: dict[str, Any] | None = None
    state_vector: dict[str, Any] | None = None
    tle: dict[str, Any] | None = None
    adcs: dict[str, Any] | None = None
    rf: dict[str, Any] | None = None
    eps: dict[str, Any] | None = None
    thermal: dict[str, Any] | None = None
    propulsion: dict[str, Any] | None = None


def _row_to_frame(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "sat_id": row[1],
        "name": row[2],
        "source_format": row[3],
        "timestamp": row[4].isoformat() if hasattr(row[4], "isoformat") else row[4],
        "lat": row[5],
        "lon": row[6],
        "alt_km": row[7],
        "vel_km_s": row[8],
        "tle_line1": row[9],
        "tle_line2": row[10],
        "mode": row[11],
        "adcs": row[12],
        "rf": row[13],
        "eps": row[14],
        "thermal": row[15],
        "propulsion": row[16],
    }


# ── Tenant-Isolated Routes ────────────────────────────────────────────────────

@router.post("/ingest", status_code=201)
def ingest_telemetry(
    payload: TelemetryIngestRequest,
    ctx: TenantContext = Depends(get_tenant_context),
) -> dict[str, Any]:
    try:
        if payload.raw is not None:
            parsed = parse_telemetry_payload(payload.raw, payload.format)
        elif payload.frames is not None:
            parsed = [_normalize_json_frame(f) for f in payload.frames]
        elif payload.sat_id:
            single = payload.model_dump(exclude={"raw", "format", "frames"}, exclude_none=True)
            parsed = [_normalize_json_frame(single)]
        else:
            raise ValueError("Provide either 'raw', 'frames', or a single frame with 'sat_id'")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if len(parsed) > 500:
        raise HTTPException(status_code=413, detail="Maximum 500 telemetry frames per request")

    inserted: list[dict[str, Any]] = []
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            for f in parsed:
                cur.execute(
                    """
                    INSERT INTO public.custom_telemetry_frames (
                      org_id, sat_id, name, source_format, recorded_at,
                      lat, lon, alt_km, vel_km_s, tle_line1, tle_line2,
                      mode, adcs, rf, eps, thermal, propulsion, raw_payload
                    )
                    VALUES (
                      %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s,
                      %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb
                    )
                    RETURNING id, sat_id, name, source_format, recorded_at,
                              lat, lon, alt_km, vel_km_s, tle_line1, tle_line2,
                              mode, adcs, rf, eps, thermal, propulsion
                    """,
                    (
                        ctx.org_id,
                        f["sat_id"],
                        f["name"],
                        f["source_format"],
                        f["recorded_at"],
                        f["lat"],
                        f["lon"],
                        f["alt_km"],
                        f["vel_km_s"],
                        f["tle_line1"],
                        f["tle_line2"],
                        f["mode"],
                        json.dumps(f["adcs"]) if f["adcs"] is not None else None,
                        json.dumps(f["rf"]) if f["rf"] is not None else None,
                        json.dumps(f["eps"]) if f["eps"] is not None else None,
                        json.dumps(f["thermal"]) if f["thermal"] is not None else None,
                        json.dumps(f["propulsion"]) if f["propulsion"] is not None else None,
                        json.dumps(f["raw_payload"]) if f["raw_payload"] is not None else None,
                    ),
                )
                inserted.append(_row_to_frame(cur.fetchone()))

    satellites = sorted({f["sat_id"] for f in inserted})
    return {
        "ingested": len(inserted),
        "satellites": satellites,
        "frames": inserted,
    }


@router.get("/satellites")
def list_custom_satellites(
    ctx: TenantContext = Depends(get_tenant_context),
) -> dict[str, Any]:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (sat_id)
                  id, sat_id, name, source_format, recorded_at,
                  lat, lon, alt_km, vel_km_s, tle_line1, tle_line2,
                  mode, adcs, rf, eps, thermal, propulsion
                FROM public.custom_telemetry_frames
                ORDER BY sat_id, recorded_at DESC
                """
            )
            rows = cur.fetchall()
    data = [_row_to_frame(r) for r in rows]
    data.sort(key=lambda x: x["timestamp"] or "", reverse=True)
    return {"data": data}


@router.get("/satellites/{sat_id}/history")
def get_custom_satellite_history(
    sat_id: str,
    limit: int = Query(default=120, ge=1, le=500),
    ctx: TenantContext = Depends(get_tenant_context),
) -> dict[str, Any]:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, sat_id, name, source_format, recorded_at,
                       lat, lon, alt_km, vel_km_s, tle_line1, tle_line2,
                       mode, adcs, rf, eps, thermal, propulsion
                FROM (
                  SELECT * FROM public.custom_telemetry_frames
                  WHERE sat_id = %s
                  ORDER BY recorded_at DESC
                  LIMIT %s
                ) sub
                ORDER BY recorded_at ASC
                """,
                (sat_id, limit),
            )
            rows = cur.fetchall()
    return {"sat_id": sat_id, "data": [_row_to_frame(r) for r in rows]}


@router.delete("/satellites/{sat_id}")
def delete_custom_satellite(
    sat_id: str,
    ctx: TenantContext = Depends(get_tenant_context),
) -> dict[str, Any]:
    with tenant_tx(ctx.org_id, ctx.role) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM public.custom_telemetry_frames WHERE sat_id = %s",
                (sat_id,),
            )
            deleted = cur.rowcount
    return {"sat_id": sat_id, "deleted": deleted}
