"""
SatTrack — Opt-In Wolfram Verification Adapter (Wolfram Cloud APIFunction + Wolfram|Alpha)

Security & Cost Controls:
  1. Strict Anonymization Firewall — numeric physics allowlist ONLY (strips all
     satellite_name, norad_id, org_id, site_name, notes, and tenant identifiers).
  2. Deterministic SHA-256 LRU Cache — 24h TTL, 1,024 entries (0 Wolfram credits on hits).
  3. Fail-Closed — returns status="not_configured" when neither Wolfram Cloud URL nor
     WOLFRAM_APP_ID (nor tenant BYOK) is configured; SymPy sovereign check always succeeds.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections import OrderedDict
from typing import Any

import httpx

from api.verify_sympy import RF_CHECK_SPECS, build_checks

_CACHE_TTL_S = 86_400.0
_CACHE_MAX = 1024
_CACHE: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()

# Strict numeric allowlists — NO identifying strings are ever permitted outbound
_RF_ALLOWED_NUMERIC = (
    "sat_lon_deg",
    "uplink_ghz",
    "downlink_ghz",
    "sat_eirp_dbw",
    "sat_gt_dbk",
    "ul_lat",
    "ul_lon",
    "ul_rain_rate_mmh",
    "dl_lat",
    "dl_lon",
    "dl_rain_rate_mmh",
    "ul_ant_m",
    "dl_ant_m",
    "hpa_w",
    "symbol_rate_ksps",
    "required_cn_db",
    "bits_per_sym",
    "target_avail_pct",
    "antenna_efficiency",
    "roll_off",
    "lnb_nf_db",
    "asi_db",
    "xpi_db",
    "im_db",
    "hpa_obo_db",
    "impl_loss_db",
)
_RF_ALLOWED_BOOL = ("live_ul_rain_override", "live_dl_rain_override")

_ORBIT_ALLOWED_NUMERIC = (
    "miss_distance_km",
    "relative_speed_km_s",
    "hbr_m",
    "sigma_x_m",
    "sigma_y_m",
    "altitude_km",
    "lead_time_hours",
    "target_miss_km",
)


def sanitize_rf_payload(physics: dict[str, Any]) -> dict[str, Any]:
    """Strip every non-physics/identifying field before external Wolfram egress."""
    clean: dict[str, Any] = {}
    for k in _RF_ALLOWED_NUMERIC:
        val = physics.get(k)
        if val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            clean[k] = float(val)
    for k in _RF_ALLOWED_BOOL:
        if k in physics:
            clean[k] = bool(physics[k])
    return clean


def sanitize_orbit_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip every non-physics/identifying field before external Wolfram egress."""
    clean: dict[str, Any] = {}
    for k in _ORBIT_ALLOWED_NUMERIC:
        val = payload.get(k)
        if val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            clean[k] = float(val)
    return clean


def _cache_key(mode: str, sanitized: dict[str, Any]) -> str:
    raw = json.dumps({"mode": mode, "p": sanitized}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> dict[str, Any] | None:
    item = _CACHE.get(key)
    if not item:
        return None
    ts, val = item
    if (time.monotonic() - ts) > _CACHE_TTL_S:
        _CACHE.pop(key, None)
        return None
    _CACHE.move_to_end(key)
    out = dict(val)
    out["cached"] = True
    return out


def _cache_set(key: str, value: dict[str, Any]) -> None:
    _CACHE[key] = (time.monotonic(), dict(value))
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)


def clear_wolfram_cache() -> None:
    _CACHE.clear()


def _not_configured(reason: str | None = None) -> dict[str, Any]:
    return {
        "engine": "wolfram",
        "mode": "not_configured",
        "status": "not_configured",
        "sovereign_egress": False,
        "anonymized_fields_only": True,
        "cached": False,
        "setup_hint": reason or "Configure WOLFRAM_CLOUD_URL or WOLFRAM_APP_ID (or tenant BYOK in Admin -> Integrations).",
    }


def _parse_first_float(text: str) -> float | None:
    import re

    m = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text or "")
    if not m:
        return None
    try:
        v = float(m.group(0))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


async def verify_rf_with_wolfram(
    physics: dict[str, Any],
    reference_values: dict[str, float],
    cloud_url_override: str | None = None,
    cloud_key_override: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Cross-verify anonymized RF physics via Wolfram Cloud APIFunction or Wolfram|Alpha."""
    sanitized = sanitize_rf_payload(physics)
    cloud_url = (cloud_url_override or os.getenv("WOLFRAM_CLOUD_URL", "")).strip()
    cloud_key = (cloud_key_override or os.getenv("WOLFRAM_CLOUD_KEY", "")).strip()
    app_id = os.getenv("WOLFRAM_APP_ID", "").strip()

    if cloud_url:
        mode = "cloud_api"
    elif app_id:
        mode = "wolfram_alpha"
    else:
        return _not_configured()

    ckey = _cache_key(f"rf:{mode}:{cloud_url or 'wa'}", sanitized)
    hit = _cache_get(ckey)
    if hit is not None:
        return hit

    headers = {"Content-Type": "application/json"}
    if cloud_key:
        headers["X-SatTrack-Key"] = cloud_key

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=12.0)
    try:
        if mode == "cloud_api":
            resp = await client.post(cloud_url, json=sanitized, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            wf_values = data.get("values") or {}
            checks, max_delta_db, status = build_checks(
                {k: float(v) for k, v in reference_values.items() if isinstance(v, (int, float))},
                {k: float(v) for k, v in wf_values.items() if isinstance(v, (int, float))},
                RF_CHECK_SPECS,
            )
            result = {
                "engine": data.get("engine", "wolfram-cloud-apifunction"),
                "mode": "cloud_api",
                "precision_digits": int(data.get("precision_digits", 50)),
                "status": status,
                "max_delta_db": max_delta_db,
                "sovereign_egress": False,
                "anonymized_fields_only": True,
                "cached": False,
                "values": wf_values,
                "checks": checks,
                "verification_digest": data.get("digest"),
            }
            _cache_set(ckey, result)
            return result

        # Priority 2: Wolfram|Alpha Short Answers cross-check on dimensionless FSPL
        ref_range_km = reference_values.get("dl_slant_range_km", 38500.0)
        dl_ghz = sanitized.get("downlink_ghz", 11.45)
        query = f"20 * log10(4 * pi * {ref_range_km:.6f} * 1000 * {dl_ghz:.6f} * 10^9 / 299792458)"
        resp = await client.get(
            "https://api.wolframalpha.com/v1/result",
            params={"appid": app_id, "i": query},
        )
        resp.raise_for_status()
        parsed_fspl = _parse_first_float(resp.text)
        ref_fspl = reference_values.get("dl_fspl_db", 0.0)
        if parsed_fspl is None:
            return {
                "engine": "wolfram-alpha",
                "mode": "wolfram_alpha",
                "status": "error",
                "sovereign_egress": False,
                "anonymized_fields_only": True,
                "cached": False,
                "error": f"Could not parse numeric response: {resp.text[:120]}",
            }
        delta = abs(parsed_fspl - ref_fspl)
        status = "PASS" if delta <= 0.05 else ("WARN" if delta <= 0.25 else "FAIL")
        result = {
            "engine": "wolfram-alpha",
            "mode": "wolfram_alpha",
            "status": status,
            "max_delta_db": round(delta, 8),
            "sovereign_egress": False,
            "anonymized_fields_only": True,
            "cached": False,
            "values": {"dl_fspl_db": parsed_fspl},
            "checks": [{
                "key": "dl_fspl_db",
                "metric": "Downlink FSPL (Wolfram|Alpha)",
                "unit": "dB",
                "client_value": round(ref_fspl, 6),
                "verified_value": round(parsed_fspl, 6),
                "delta": round(delta, 8),
                "tolerance": 0.05,
                "within_tolerance": status == "PASS",
            }],
        }
        _cache_set(ckey, result)
        return result
    except Exception as exc:
        return {
            "engine": "wolfram",
            "mode": mode,
            "status": "error",
            "sovereign_egress": False,
            "anonymized_fields_only": True,
            "cached": False,
            "error": str(exc)[:220],
        }
    finally:
        if own_client:
            await client.aclose()


async def verify_orbit_with_wolfram(
    payload: dict[str, Any],
    reference_values: dict[str, Any],
    cloud_url_override: str | None = None,
    cloud_key_override: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Cross-verify anonymized Orbit SSA & CAM physics via Wolfram Cloud APIFunction."""
    sanitized = sanitize_orbit_payload(payload)
    cloud_url = (cloud_url_override or os.getenv("WOLFRAM_ORBIT_CLOUD_URL", "")).strip()
    cloud_key = (cloud_key_override or os.getenv("WOLFRAM_CLOUD_KEY", "")).strip()

    if not cloud_url:
        return _not_configured("Configure WOLFRAM_ORBIT_CLOUD_URL (deploy wolfram/SatTrackOrbitVerify.wl) to enable Orbit Wolfram verification.")

    ckey = _cache_key(f"orbit:{cloud_url}", sanitized)
    hit = _cache_get(ckey)
    if hit is not None:
        return hit

    headers = {"Content-Type": "application/json"}
    if cloud_key:
        headers["X-SatTrack-Key"] = cloud_key

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0)
    try:
        resp = await client.post(cloud_url, json=sanitized, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        wf_vals = data.get("values") or {}
        ref_v = float(reference_values.get("circular_speed_km_s", 0.0))
        wf_v = wf_vals.get("circular_speed_km_s")
        ok = wf_v is not None and abs(float(wf_v) - ref_v) <= 0.005
        result = {
            "engine": data.get("engine", "wolfram-cloud-apifunction"),
            "mode": "cloud_api",
            "precision_digits": int(data.get("precision_digits", 50)),
            "status": "PASS" if ok else "WARN",
            "sovereign_egress": False,
            "anonymized_fields_only": True,
            "cached": False,
            "values": wf_vals,
            "verification_digest": data.get("digest"),
        }
        _cache_set(ckey, result)
        return result
    except Exception as exc:
        return {
            "engine": "wolfram",
            "mode": "cloud_api",
            "status": "error",
            "sovereign_egress": False,
            "anonymized_fields_only": True,
            "cached": False,
            "error": str(exc)[:220],
        }
    finally:
        if own_client:
            await client.aclose()
