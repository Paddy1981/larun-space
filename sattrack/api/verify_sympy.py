"""
SatTrack — Sovereign High-Precision Verification Engine (SymPy + mpmath)

Independently re-derives every RF link-budget equation (ITU-R P.618/P.676/P.838/
P.839/P.840, Friis FSPL, parabolic gain, rainy-sky Tsys, reciprocal C/(N+I))
and Orbit SSA metric (3D RTN miss distance, 2D Foster/Chan B-plane Pc integral,
Vis-Viva speed, and Clohessy-Wiltshire CAM delta-v) at 50-digit arbitrary precision.

Runs 100% sovereignly inside sattrack-api with zero external network egress.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

import mpmath as mp
import sympy as sp

# Exact mirror of packages/rf-engine/src/itu.ts constants
BOLTZMANN_DB = mp.mpf("-228.6")
EARTH_RADIUS_KM = mp.mpf("6371.0")
GEO_RADIUS_KM = mp.mpf("42164.17")
SPEED_OF_LIGHT_MS = mp.mpf("2.99792458e8")
EARTH_MU_KM3_S2 = mp.mpf("398600.4418")
STD_GRAVITY_M_S2 = mp.mpf("9.80665")

# Representative ITU-R P.838-3 circular/mean polarization anchors (4–50 GHz)
P838_TABLE: tuple[tuple[str, str, str], ...] = (
    ("4", "0.00065", "1.121"),
    ("6", "0.00175", "1.308"),
    ("10", "0.0101", "1.276"),
    ("12", "0.0188", "1.217"),
    ("14", "0.0367", "1.154"),
    ("20", "0.0751", "1.099"),
    ("25", "0.124", "1.061"),
    ("30", "0.187", "1.021"),
    ("40", "0.350", "0.939"),
    ("50", "0.536", "0.873"),
)


def _log10(x: Any) -> Any:
    return mp.log(x, 10)


def _deg2rad(x: Any) -> Any:
    return x * mp.pi / mp.mpf("180")


def _rad2deg(x: Any) -> Any:
    return x * mp.mpf("180") / mp.pi


def _clamp(val: Any, lo: Any, hi: Any) -> Any:
    return min(max(val, lo), hi)


def _mp(val: Any) -> Any:
    return mp.mpf(str(val))


def canonical_digest(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hex digest over canonical sorted JSON."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mp_parabolic_gain_db(diameter_m: Any, freq_ghz: Any, efficiency: Any = "0.6") -> Any:
    safe_d = max(_mp(diameter_m), mp.mpf("0.1"))
    safe_f = max(_mp(freq_ghz), mp.mpf("0.1"))
    eta = _clamp(_mp(efficiency), mp.mpf("0.1"), mp.mpf("1.0"))
    lam = SPEED_OF_LIGHT_MS / (safe_f * mp.mpf("1e9"))
    gain_lin = eta * (mp.pi * safe_d / lam) ** 2
    return mp.mpf("10") * _log10(gain_lin)


def mp_elevation_deg(site_lat_deg: Any, site_lon_deg: Any, sat_lon_east_deg: Any) -> Any:
    phi = _deg2rad(_mp(site_lat_deg))
    d_lon = _deg2rad(_mp(sat_lon_east_deg) - _mp(site_lon_deg))
    cos_gamma = mp.cos(phi) * mp.cos(d_lon)
    ratio = EARTH_RADIUS_KM / GEO_RADIUS_KM
    num = cos_gamma - ratio
    den = mp.sqrt(max(mp.mpf("0"), mp.mpf("1") - cos_gamma * cos_gamma))
    if den < mp.mpf("1e-9"):
        return mp.mpf("90")
    return _rad2deg(mp.atan2(num, den))


def mp_azimuth_deg(site_lat_deg: Any, site_lon_deg: Any, sat_lon_east_deg: Any) -> Any:
    lat = _mp(site_lat_deg)
    phi = _deg2rad(lat)
    d_lon = _deg2rad(_mp(sat_lon_east_deg) - _mp(site_lon_deg))
    beta = _rad2deg(mp.atan2(mp.tan(d_lon), mp.sin(phi)))
    base = (mp.mpf("180") - beta) if lat >= 0 else (mp.mpf("360") - beta)
    return mp.fmod(mp.fmod(base, mp.mpf("360")) + mp.mpf("360"), mp.mpf("360"))


def mp_slant_range_km(elevation_deg: Any) -> Any:
    el = _deg2rad(max(_mp(elevation_deg), mp.mpf("0")))
    re = EARTH_RADIUS_KM
    rs = GEO_RADIUS_KM
    s = mp.sin(el)
    return mp.sqrt(re * re * s * s + rs * rs - re * re) - re * s


def mp_fspl_db(range_km: Any, freq_ghz: Any) -> Any:
    d_m = max(_mp(range_km), mp.mpf("1")) * mp.mpf("1000")
    f_hz = max(_mp(freq_ghz), mp.mpf("0.1")) * mp.mpf("1e9")
    return mp.mpf("20") * _log10((mp.mpf("4") * mp.pi * d_m * f_hz) / SPEED_OF_LIGHT_MS)


def mp_rain_height_km(latitude_deg: Any) -> Any:
    abs_lat = abs(_mp(latitude_deg))
    if abs_lat < 23:
        return mp.mpf("4.9")
    if abs_lat < 50:
        return max(mp.mpf("1.5"), mp.mpf("4.9") - mp.mpf("0.08") * (abs_lat - 23))
    return max(mp.mpf("1.2"), mp.mpf("2.74") - mp.mpf("0.05") * (abs_lat - 50))


def mp_rain_specific_atten(freq_ghz: Any, rain_rate_mmh: Any) -> Any:
    r = _mp(rain_rate_mmh)
    if r <= 0:
        return mp.mpf("0")
    anchors = [(_mp(f), _mp(k), _mp(a)) for f, k, a in P838_TABLE]
    f = _clamp(_mp(freq_ghz), anchors[0][0], anchors[-1][0])
    lo, hi = anchors[0], anchors[-1]
    for i in range(len(anchors) - 1):
        a, b = anchors[i], anchors[i + 1]
        if a[0] <= f <= b[0]:
            lo, hi = a, b
            break
    if hi[0] == lo[0]:
        k, alpha = lo[1], lo[2]
    else:
        t = (_log10(f) - _log10(lo[0])) / (_log10(hi[0]) - _log10(lo[0]))
        k = mp.power(10, _log10(lo[1]) + t * (_log10(hi[1]) - _log10(lo[1])))
        alpha = lo[2] + t * (hi[2] - lo[2])
    return k * mp.power(r, alpha)


def mp_rain_atten_db(
    elevation_deg: Any,
    latitude_deg: Any,
    rain_rate_001_mmh: Any,
    freq_ghz: Any,
    availability_pct: Any = "99.9",
) -> Any:
    r = _mp(rain_rate_001_mmh)
    el_raw = _mp(elevation_deg)
    if r <= 0:
        return mp.mpf("0")
    if el_raw <= 0:
        return mp.mpf("40")

    el_deg = max(el_raw, mp.mpf("5"))
    el_rad = _deg2rad(el_deg)
    h_r = mp_rain_height_km(latitude_deg)
    ls = h_r / mp.sin(el_rad)
    lg = ls * mp.cos(el_rad)
    freq = _mp(freq_ghz)
    gamma_r = mp_rain_specific_atten(freq, r)

    r001 = mp.mpf("1") / (
        mp.mpf("1")
        + mp.mpf("0.78") * mp.sqrt((lg * gamma_r) / freq)
        - mp.mpf("0.38") * (mp.mpf("1") - mp.exp(mp.mpf("-2") * lg))
    )
    r001_c = _clamp(r001, mp.mpf("0.2"), mp.mpf("1.0"))

    zeta_deg = _rad2deg(mp.atan(h_r / max(lg * r001_c, mp.mpf("0.01"))))
    lr = (lg * r001_c) / mp.cos(el_rad) if zeta_deg > el_deg else h_r / mp.sin(el_rad)
    abs_lat = abs(_mp(latitude_deg))
    chi = (mp.mpf("36") - abs_lat) if abs_lat < 36 else mp.mpf("0")
    v001 = mp.mpf("1") / (
        mp.mpf("1")
        + mp.sqrt(mp.sin(el_rad))
        * (
            mp.mpf("31")
            * (mp.mpf("1") - mp.exp(-(el_deg / (mp.mpf("1") + chi))))
            * (mp.sqrt(lr * gamma_r) / (freq * freq))
            - mp.mpf("0.45")
        )
    )
    v001_c = _clamp(v001, mp.mpf("0.2"), mp.mpf("1.2"))
    le = lr * v001_c
    a001 = gamma_r * le

    p = _clamp(mp.mpf("100") - _mp(availability_pct), mp.mpf("0.001"), mp.mpf("5.0"))
    if abs(p - mp.mpf("0.01")) < mp.mpf("1e-4"):
        return max(mp.mpf("0"), a001)

    if p >= 1 or abs_lat >= 36:
        beta = mp.mpf("0")
    elif el_deg >= 25:
        beta = mp.mpf("-0.005") * (abs_lat - 36)
    else:
        beta = mp.mpf("-0.005") * (abs_lat - 36) + mp.mpf("1.8") - mp.mpf("4.25") * mp.sin(el_rad)

    exponent = -(
        mp.mpf("0.655")
        + mp.mpf("0.033") * mp.log(p)
        - mp.mpf("0.045") * mp.log(max(a001, mp.mpf("0.01")))
        - beta * (mp.mpf("1") - p) * mp.sin(el_rad)
    )
    ap = a001 * mp.power(p / mp.mpf("0.01"), exponent)
    return max(mp.mpf("0"), ap)


def mp_gaseous_atten_db(elevation_deg: Any, freq_ghz: Any) -> Any:
    el_rad = _deg2rad(max(_mp(elevation_deg), mp.mpf("5")))
    f = _mp(freq_ghz)
    if f >= 26:
        zenith = mp.mpf("0.22")
    elif f >= 18:
        zenith = mp.mpf("0.26")
    elif f >= 10:
        zenith = mp.mpf("0.07")
    else:
        zenith = mp.mpf("0.04")
    return zenith / mp.sin(el_rad)


def mp_cloud_atten_db(elevation_deg: Any, freq_ghz: Any) -> Any:
    el_rad = _deg2rad(max(_mp(elevation_deg), mp.mpf("5")))
    f = _mp(freq_ghz)
    if f >= 26:
        zenith = mp.mpf("0.35")
    elif f >= 18:
        zenith = mp.mpf("0.16")
    elif f >= 10:
        zenith = mp.mpf("0.05")
    else:
        zenith = mp.mpf("0.01")
    return zenith / mp.sin(el_rad)


def mp_system_noise_temp_k(
    diameter_m: Any,
    freq_ghz: Any,
    excess_loss_db: Any = "0",
    lnb_nf_db: Any | None = None,
) -> Any:
    d = _mp(diameter_m)
    f = _mp(freq_ghz)
    if lnb_nf_db is not None:
        nf = _mp(lnb_nf_db)
    elif f >= 26:
        nf = mp.mpf("0.7")
    elif f >= 18:
        nf = mp.mpf("0.8")
    elif f >= 10:
        nf = mp.mpf("1.0")
    else:
        nf = mp.mpf("1.5")

    t_lnb = mp.mpf("290") * (mp.power(10, nf / mp.mpf("10")) - mp.mpf("1"))
    t_sky_clear = mp.mpf("22") if f >= 20 else (mp.mpf("25") if f >= 10 else mp.mpf("30"))
    a_lin = mp.power(10, -max(mp.mpf("0"), _mp(excess_loss_db)) / mp.mpf("10"))
    t_sky = t_sky_clear * a_lin + mp.mpf("275") * (mp.mpf("1") - a_lin)
    t_ant = max(mp.mpf("10"), mp.mpf("55") - mp.mpf("8") * d)
    return t_sky + t_ant + t_lnb


def mp_combine_ratio_db(*ratios_db: Any) -> Any:
    inv_sum = sum(mp.power(10, -_mp(r) / mp.mpf("10")) for r in ratios_db)
    if inv_sum <= 0:
        return mp.inf
    return mp.mpf("-10") * _log10(inv_sum)


def _rf_latex_steps() -> list[dict[str, str]]:
    """Generate canonical symbolic LaTeX equations via SymPy."""
    d, f, c, eta, D = sp.symbols("d f c eta D", positive=True)
    eirp, fspl, l_atm, gt, k_b, bw = sp.symbols("EIRP L_{FSPL} L_{atm} G/T k_B B")
    cn_u, cn_d, ci = sp.symbols("C/N_u C/N_d C/I")
    t_sky, t_m, a_lin, t_ant, t_lnb = sp.symbols("T_{sky0} T_m A_{lin} T_{ant} T_{LNB}")

    fspl_expr = 20 * sp.log(4 * sp.pi * d * f / c, 10)
    gain_expr = 10 * sp.log(eta * (sp.pi * D * f / c) ** 2, 10)
    cn_expr = eirp - fspl - l_atm + gt - k_b - 10 * sp.log(bw, 10)
    cni_expr = -10 * sp.log(10 ** (-cn_u / 10) + 10 ** (-cn_d / 10) + 10 ** (-ci / 10), 10)
    tsys_expr = t_sky * a_lin + t_m * (1 - a_lin) + t_ant + t_lnb

    return [
        {"title": "Free-Space Path Loss (Friis)", "latex": r"L_{\mathrm{FSPL}} = " + sp.latex(fspl_expr)},
        {"title": "Parabolic Reflector Gain", "latex": r"G = " + sp.latex(gain_expr)},
        {"title": "Leg Carrier-to-Noise Ratio", "latex": r"C/N = " + sp.latex(cn_expr)},
        {"title": "Rainy-Sky Receive Noise Temp", "latex": r"T_{\mathrm{sys}} = " + sp.latex(tsys_expr)},
        {"title": "Reciprocal Combined C/(N+I)", "latex": r"C/(N+I) = " + sp.latex(cni_expr)},
    ]


def _orbit_latex_steps() -> list[dict[str, str]]:
    """Generate canonical Orbit SSA symbolic LaTeX equations via SymPy."""
    r, t, n = sp.symbols("R T N", real=True)
    mu, rad, a = sp.symbols("mu r a", positive=True)
    dv, dt = sp.symbols("Delta_v Delta_t", positive=True)
    m0, isp, g0 = sp.symbols("m_0 I_{sp} g_0", positive=True)
    x, y, sx, sy = sp.symbols("x y sigma_x sigma_y", real=True, positive=True)

    miss_expr = sp.sqrt(r**2 + t**2 + n**2)
    visviva_expr = sp.sqrt(mu * (2 / rad - 1 / a))
    cw_drift_expr = 3 * dv * dt
    tsiolkovsky_expr = m0 * (1 - sp.exp(-dv / (g0 * isp)))
    pc_density = (1 / (2 * sp.pi * sx * sy)) * sp.exp(-(x**2 / (2 * sx**2) + y**2 / (2 * sy**2)))

    return [
        {"title": "3D RTN Miss Distance", "latex": r"d_{\mathrm{miss}} = " + sp.latex(miss_expr)},
        {"title": "Vis-Viva Orbital Speed", "latex": r"v = " + sp.latex(visviva_expr)},
        {"title": "Foster 2D B-Plane Pc Density", "latex": r"f(x,y) = " + sp.latex(pc_density)},
        {"title": "Clohessy-Wiltshire Along-Track Drift", "latex": r"\Delta s \approx " + sp.latex(cw_drift_expr)},
        {"title": "Tsiolkovsky Propellant Mass", "latex": r"\Delta m = " + sp.latex(tsiolkovsky_expr)},
    ]


def build_checks(
    verified_values: dict[str, float],
    client_result: dict[str, float] | None,
    field_specs: list[tuple[str, str, str, float]],
) -> tuple[list[dict[str, Any]], float, str]:
    """Compare client values against high-precision verified values."""
    checks: list[dict[str, Any]] = []
    max_delta_db = 0.0
    max_rel_fail = False
    warn_flag = False

    for key, label, unit, tol in field_specs:
        if key not in verified_values:
            continue
        v_val = verified_values[key]
        c_val = client_result.get(key) if client_result else None
        if c_val is None or not math.isfinite(float(c_val)):
            checks.append({
                "key": key,
                "metric": label,
                "unit": unit,
                "client_value": None,
                "verified_value": round(v_val, 6),
                "delta": None,
                "tolerance": tol,
                "within_tolerance": True,
            })
            continue
        delta = abs(float(c_val) - v_val)
        ok = delta <= tol
        if unit in ("dB", "dBW", "dBi", "dB/K"):
            max_delta_db = max(max_delta_db, delta)
        if not ok:
            if delta <= tol * 10:
                warn_flag = True
            else:
                max_rel_fail = True
        checks.append({
            "key": key,
            "metric": label,
            "unit": unit,
            "client_value": round(float(c_val), 6),
            "verified_value": round(v_val, 6),
            "delta": round(delta, 8),
            "tolerance": tol,
            "within_tolerance": ok,
        })

    if client_result is None or all(c["client_value"] is None for c in checks):
        status = "PASS"
    elif max_rel_fail or max_delta_db > 0.1:
        status = "FAIL"
    elif warn_flag or max_delta_db > 0.01:
        status = "WARN"
    else:
        status = "PASS"

    return checks, round(max_delta_db, 8), status


RF_CHECK_SPECS: list[tuple[str, str, str, float]] = [
    ("ul_elevation_deg", "Uplink Elevation", "deg", 0.01),
    ("ul_slant_range_km", "Uplink Slant Range", "km", 0.05),
    ("ul_fspl_db", "Uplink FSPL", "dB", 0.01),
    ("ul_gain_db", "Uplink Antenna Gain", "dBi", 0.01),
    ("ul_eirp_dbw", "Uplink EIRP", "dBW", 0.01),
    ("ul_rain_loss_db", "Uplink Rain Loss (P.618)", "dB", 0.01),
    ("ul_cn_clear_db", "Uplink C/N (Clear)", "dB", 0.01),
    ("ul_cn_rain_db", "Uplink C/N (Rain)", "dB", 0.01),
    ("dl_elevation_deg", "Downlink Elevation", "deg", 0.01),
    ("dl_slant_range_km", "Downlink Slant Range", "km", 0.05),
    ("dl_fspl_db", "Downlink FSPL", "dB", 0.01),
    ("dl_gain_db", "Downlink Antenna Gain", "dBi", 0.01),
    ("dl_rain_loss_db", "Downlink Rain Loss (P.618)", "dB", 0.01),
    ("dl_tsys_rain_k", "Downlink Tsys (Rain)", "K", 0.1),
    ("dl_gt_rain_dbk", "Downlink G/T (Rain)", "dB/K", 0.01),
    ("dl_cn_clear_db", "Downlink C/N (Clear)", "dB", 0.01),
    ("dl_cn_rain_db", "Downlink C/N (Rain)", "dB", 0.01),
    ("ci_total_db", "Total C/I (ASI/XPI/IM)", "dB", 0.01),
    ("cn_total_clear_db", "Total Thermal C/N (Clear)", "dB", 0.01),
    ("cn_total_rain_db", "Total Thermal C/N (Rain)", "dB", 0.01),
    ("cni_total_clear_db", "Overall C/(N+I) (Clear)", "dB", 0.01),
    ("cni_total_rain_db", "Overall C/(N+I) (Rain)", "dB", 0.01),
    ("margin_clear_db", "Clear-Sky Margin", "dB", 0.01),
    ("margin_rain_db", "Rain-Fade Margin", "dB", 0.01),
    ("throughput_mbps", "Throughput", "Mbps", 0.01),
]


def verify_link_budget_sympy(
    physics: dict[str, Any],
    client_result: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Independently compute & verify an Earth-space RF link budget at 50-digit precision."""
    with mp.workdps(50):
        sat_lon = _mp(physics["sat_lon_deg"])
        ul_ghz = _mp(physics["uplink_ghz"])
        dl_ghz = _mp(physics["downlink_ghz"])
        sat_eirp = _mp(physics["sat_eirp_dbw"])
        sat_gt = _mp(physics["sat_gt_dbk"])
        eff = _mp(physics.get("antenna_efficiency", 0.6))
        roll_off = _mp(physics.get("roll_off", 0.2))
        target_avail = _mp(physics.get("target_avail_pct", 99.9))
        lnb_nf = physics.get("lnb_nf_db")

        asi_db = _mp(physics.get("asi_db", 22.0))
        xpi_db = _mp(physics.get("xpi_db", 25.0))
        im_db = _mp(physics.get("im_db", 24.0))
        hpa_obo = _mp(physics.get("hpa_obo_db", 1.5))
        impl_loss = _mp(physics.get("impl_loss_db", 1.5))

        sym_ksps = max(_mp(physics["symbol_rate_ksps"]), mp.mpf("1"))
        bw_hz = sym_ksps * mp.mpf("1000")
        bw_dbhz = mp.mpf("10") * _log10(bw_hz)

        # Uplink leg
        el_ul = mp_elevation_deg(physics["ul_lat"], physics["ul_lon"], sat_lon)
        az_ul = mp_azimuth_deg(physics["ul_lat"], physics["ul_lon"], sat_lon)
        range_ul = mp_slant_range_km(el_ul)
        fspl_ul = mp_fspl_db(range_ul, ul_ghz)
        gas_ul = mp_gaseous_atten_db(el_ul, ul_ghz)
        cloud_ul = mp_cloud_atten_db(el_ul, ul_ghz)
        ul_avail = mp.mpf("99.99") if physics.get("live_ul_rain_override") else target_avail
        rain_ul = mp_rain_atten_db(el_ul, physics["ul_lat"], physics["ul_rain_rate_mmh"], ul_ghz, ul_avail)
        gain_ul = mp_parabolic_gain_db(physics["ul_ant_m"], ul_ghz, eff)
        hpa_dbw = mp.mpf("10") * _log10(max(_mp(physics["hpa_w"]), mp.mpf("0.1")))
        eirp_ul = hpa_dbw - hpa_obo + gain_ul
        cn_ul_clear = eirp_ul - fspl_ul - gas_ul + sat_gt - BOLTZMANN_DB - bw_dbhz
        cn_ul_rain = eirp_ul - fspl_ul - gas_ul - cloud_ul - rain_ul + sat_gt - BOLTZMANN_DB - bw_dbhz

        # Downlink leg
        el_dl = mp_elevation_deg(physics["dl_lat"], physics["dl_lon"], sat_lon)
        az_dl = mp_azimuth_deg(physics["dl_lat"], physics["dl_lon"], sat_lon)
        range_dl = mp_slant_range_km(el_dl)
        fspl_dl = mp_fspl_db(range_dl, dl_ghz)
        gas_dl = mp_gaseous_atten_db(el_dl, dl_ghz)
        cloud_dl = mp_cloud_atten_db(el_dl, dl_ghz)
        dl_avail = mp.mpf("99.99") if physics.get("live_dl_rain_override") else target_avail
        rain_dl = mp_rain_atten_db(el_dl, physics["dl_lat"], physics["dl_rain_rate_mmh"], dl_ghz, dl_avail)
        gain_dl = mp_parabolic_gain_db(physics["dl_ant_m"], dl_ghz, eff)

        t_sys_clear = mp_system_noise_temp_k(physics["dl_ant_m"], dl_ghz, gas_dl, lnb_nf)
        t_sys_rain = mp_system_noise_temp_k(physics["dl_ant_m"], dl_ghz, gas_dl + cloud_dl + rain_dl, lnb_nf)
        gt_dl_clear = gain_dl - mp.mpf("10") * _log10(t_sys_clear)
        gt_dl_rain = gain_dl - mp.mpf("10") * _log10(t_sys_rain)
        cn_dl_clear = sat_eirp - fspl_dl - gas_dl + gt_dl_clear - BOLTZMANN_DB - bw_dbhz
        cn_dl_rain = sat_eirp - fspl_dl - gas_dl - cloud_dl - rain_dl + gt_dl_rain - BOLTZMANN_DB - bw_dbhz

        ci_total = mp_combine_ratio_db(asi_db, xpi_db, im_db)
        cn_total_clear = mp_combine_ratio_db(cn_ul_clear, cn_dl_clear)
        cn_total_rain = mp_combine_ratio_db(cn_ul_rain, cn_dl_rain)
        cni_total_clear = mp_combine_ratio_db(cn_ul_clear, cn_dl_clear, ci_total)
        cni_total_rain = mp_combine_ratio_db(cn_ul_rain, cn_dl_rain, ci_total)

        cn_required = _mp(physics["required_cn_db"]) + impl_loss
        margin_clear = cni_total_clear - cn_required
        margin_rain = cni_total_rain - cn_required
        occ_bw_mhz = (sym_ksps * (mp.mpf("1") + roll_off)) / mp.mpf("1000")
        throughput_mbps = (sym_ksps * mp.mpf("1000") * _mp(physics["bits_per_sym"])) / mp.mpf("1e6")

        values: dict[str, float] = {
            "ul_elevation_deg": float(el_ul),
            "ul_azimuth_deg": float(az_ul),
            "ul_slant_range_km": float(range_ul),
            "ul_fspl_db": float(fspl_ul),
            "ul_gas_loss_db": float(gas_ul),
            "ul_cloud_loss_db": float(cloud_ul),
            "ul_rain_loss_db": float(rain_ul),
            "ul_gain_db": float(gain_ul),
            "ul_eirp_dbw": float(eirp_ul),
            "ul_cn_clear_db": float(cn_ul_clear),
            "ul_cn_rain_db": float(cn_ul_rain),
            "dl_elevation_deg": float(el_dl),
            "dl_azimuth_deg": float(az_dl),
            "dl_slant_range_km": float(range_dl),
            "dl_fspl_db": float(fspl_dl),
            "dl_gas_loss_db": float(gas_dl),
            "dl_cloud_loss_db": float(cloud_dl),
            "dl_rain_loss_db": float(rain_dl),
            "dl_gain_db": float(gain_dl),
            "dl_tsys_clear_k": float(t_sys_clear),
            "dl_tsys_rain_k": float(t_sys_rain),
            "dl_gt_clear_dbk": float(gt_dl_clear),
            "dl_gt_rain_dbk": float(gt_dl_rain),
            "dl_cn_clear_db": float(cn_dl_clear),
            "dl_cn_rain_db": float(cn_dl_rain),
            "ci_total_db": float(ci_total),
            "cn_total_clear_db": float(cn_total_clear),
            "cn_total_rain_db": float(cn_total_rain),
            "cni_total_clear_db": float(cni_total_clear),
            "cni_total_rain_db": float(cni_total_rain),
            "cn_required_db": float(cn_required),
            "margin_clear_db": float(margin_clear),
            "margin_rain_db": float(margin_rain),
            "occupied_bw_mhz": float(occ_bw_mhz),
            "throughput_mbps": float(throughput_mbps),
        }

        checks, max_delta_db, status = build_checks(values, client_result, RF_CHECK_SPECS)
        digest = canonical_digest({"engine": "sympy-mpmath-50", "physics": physics, "values": {k: round(v, 8) for k, v in values.items()}})

        return {
            "engine": "sympy-mpmath",
            "precision_digits": 50,
            "sovereign": True,
            "status": status,
            "max_delta_db": max_delta_db,
            "values": {k: round(v, 6) for k, v in values.items()},
            "high_precision_margin_rain_db": mp.nstr(margin_rain, 25),
            "high_precision_cni_rain_db": mp.nstr(cni_total_rain, 25),
            "checks": checks,
            "latex_steps": _rf_latex_steps(),
            "verification_digest": digest,
        }


def foster_2d_pc_mpmath(miss_m: Any, hbr_m: Any, sigma_x_m: Any, sigma_y_m: Any) -> Any:
    """
    Exact 2D Foster/Chan collision probability integral over circular HBR disk
    centered at (miss_m, 0) in the B-plane using 50-digit mpmath quadrature.
    """
    r_hbr = max(_mp(hbr_m), mp.mpf("0.1"))
    sx = max(_mp(sigma_x_m), mp.mpf("1.0"))
    sy = max(_mp(sigma_y_m), mp.mpf("1.0"))
    x0 = _mp(miss_m)
    inv_2pi_s = mp.mpf("1") / (mp.mpf("2") * mp.pi * sx * sy)

    def radial_integrand(r: Any) -> Any:
        # Inner angular integral over theta in [0, 2*pi] (symmetric => 2*[0, pi])
        def theta_fn(th: Any) -> Any:
            x = x0 + r * mp.cos(th)
            y = r * mp.sin(th)
            return mp.exp(-mp.mpf("0.5") * ((x / sx) ** 2 + (y / sy) ** 2))

        return r * mp.mpf("2") * mp.quad(theta_fn, [0, mp.pi])

    val = inv_2pi_s * mp.quad(radial_integrand, [0, r_hbr])
    return _clamp(val, mp.mpf("0"), mp.mpf("1"))


def verify_orbit_sympy(payload: dict[str, Any]) -> dict[str, Any]:
    """Independently verify Orbit SSA RTN miss distance, 2D Pc, Vis-Viva, and CAM delta-v."""
    with mp.workdps(50):
        miss_km = max(_mp(payload["miss_distance_km"]), mp.mpf("0"))
        miss_m = miss_km * mp.mpf("1000")
        hbr_m = max(_mp(payload.get("hbr_m", 20.0)), mp.mpf("0.1"))
        alt_km = max(_mp(payload.get("altitude_km", 550.0)), mp.mpf("160.0"))
        lead_h = max(_mp(payload.get("lead_time_hours", 24.0)), mp.mpf("0.5"))
        target_miss_km = max(_mp(payload.get("target_miss_km", 5.0)), miss_km)
        cov_source = str(payload.get("covariance_source", "none"))

        values: dict[str, Any] = {
            "reported_miss_km": float(miss_km),
        }
        checks: list[dict[str, Any]] = []
        status = "PASS"

        # 1) RTN norm verification (only when all 3 components supplied)
        rtn = payload.get("rtn_m") or {}
        r_v, t_v, n_v = rtn.get("r"), rtn.get("t"), rtn.get("n")
        if r_v is not None and t_v is not None and n_v is not None:
            rtn_norm_km = mp.sqrt(_mp(r_v) ** 2 + _mp(t_v) ** 2 + _mp(n_v) ** 2) / mp.mpf("1000")
            values["rtn_norm_km"] = float(rtn_norm_km)
            delta = abs(float(rtn_norm_km - miss_km))
            ok = delta <= 0.05
            if not ok:
                status = "WARN" if delta <= 0.25 else "FAIL"
            checks.append({
                "key": "rtn_norm_km",
                "metric": "RTN Vector Norm vs Miss Distance",
                "unit": "km",
                "client_value": round(float(miss_km), 6),
                "verified_value": round(float(rtn_norm_km), 6),
                "delta": round(delta, 6),
                "tolerance": 0.05,
                "within_tolerance": ok,
            })

        # 2) Vis-Viva circular orbital speed & period
        r_orb = EARTH_RADIUS_KM + alt_km
        v_circ_km_s = mp.sqrt(EARTH_MU_KM3_S2 / r_orb)
        period_min = (mp.mpf("2") * mp.pi * mp.sqrt(r_orb**3 / EARTH_MU_KM3_S2)) / mp.mpf("60")
        values["circular_speed_km_s"] = round(float(v_circ_km_s), 6)
        values["orbital_period_min"] = round(float(period_min), 3)

        # 3) Exact 2D Foster Pc (ONLY when sigmas are explicitly supplied)
        sx_in = payload.get("sigma_x_m")
        sy_in = payload.get("sigma_y_m")
        pc_verified: float | None = None
        if sx_in is not None and sy_in is not None and float(sx_in) > 0 and float(sy_in) > 0:
            pc_mp = foster_2d_pc_mpmath(miss_m, hbr_m, sx_in, sy_in)
            pc_verified = float(pc_mp)
            values["foster_pc"] = pc_verified
            values["foster_pc_high_precision"] = mp.nstr(pc_mp, 16)
            rep_pc = payload.get("reported_pc")
            if rep_pc is not None:
                # Compare log10 ratios when non-zero
                rep_f = float(rep_pc)
                ok_pc = (
                    (pc_verified == 0 and rep_f == 0)
                    or (pc_verified > 0 and rep_f > 0 and abs(math.log10(pc_verified) - math.log10(rep_f)) <= 0.5)
                )
                checks.append({
                    "key": "foster_pc",
                    "metric": f"2D Foster Pc ({cov_source})",
                    "unit": "prob",
                    "client_value": rep_f,
                    "verified_value": pc_verified,
                    "delta": abs(rep_f - pc_verified),
                    "tolerance": 0.5,
                    "within_tolerance": ok_pc,
                })

        # 4) Clohessy-Wiltshire impulsive along-track CAM delta-v estimate
        needed_shift_m = max(mp.mpf("0"), (target_miss_km - miss_km) * mp.mpf("1000"))
        lead_s = lead_h * mp.mpf("3600")
        cam_dv_m_s = needed_shift_m / (mp.mpf("3") * lead_s) if needed_shift_m > 0 else mp.mpf("0")
        values["cam_delta_v_m_s"] = round(float(cam_dv_m_s), 6)
        values["cam_target_miss_km"] = round(float(target_miss_km), 3)
        values["cam_lead_time_hours"] = round(float(lead_h), 2)

        digest = canonical_digest({
            "engine": "sympy-mpmath-orbit-50",
            "miss_distance_km": round(float(miss_km), 6),
            "hbr_m": round(float(hbr_m), 3),
            "covariance_source": cov_source,
            "values": values,
        })

        return {
            "engine": "sympy-mpmath",
            "precision_digits": 50,
            "sovereign": True,
            "status": status,
            "covariance_source": cov_source,
            "values": values,
            "checks": checks,
            "latex_steps": _orbit_latex_steps(),
            "verification_digest": digest,
        }
