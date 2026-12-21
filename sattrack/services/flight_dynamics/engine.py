"""
SatTrack — Numerical Flight-Dynamics Engine (Orekit JVM primary, SciPy DOP853 fallback)

Auto-detects orekit-jpype + JVM at startup and honestly reports whichever engine
actually executed the propagation:
  - "orekit-12-dp853"          (inside tinai-space/sattrack-orekit container)
  - "scipy-dop853-j2-drag-srp" (pure-Python Cowell numerical integrator fallback)

Provides:
  1. Numerical propagation with J2/J3/J4 + F10.7/Kp-driven drag + SRP vs SGP4 drift
  2. B-plane covariance uncertainty ellipse (1σ/3σ) & 2D Foster Pc quadrature
  3. Collision Avoidance Maneuver (CAM) delta-v & Tsiolkovsky propellant trade curve
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
from scipy.integrate import dblquad, solve_ivp
from sgp4.api import Satrec, jday

logger = logging.getLogger(__name__)

# Physical constants (WGS-84 / EGM96)
MU_KM3_S2 = 398600.4418
RE_KM = 6378.137
J2 = 1.08262668e-3
J3 = -2.53265648e-6
J4 = -1.61962159e-6
OMEGA_EARTH_RAD_S = 7.2921150e-5
G0_M_S2 = 9.80665
P_SRP_N_M2 = 4.56e-6  # 1 AU mean solar radiation pressure

# Attempt Orekit JVM initialization once at module load
OREKIT_AVAILABLE = False
OREKIT_ENGINE_LABEL = "scipy-dop853-j2-drag-srp"
_JVM_STARTED = False

try:
    import jpype
    import orekit_jpype

    if not jpype.isJVMStarted():
        orekit_jpype.initVM()
    _JVM_STARTED = bool(jpype.isJVMStarted())
    from orekit_jpype.pyhelpers import setup_orekit_data
    try:
        setup_orekit_data()
    except Exception as exc:
        logger.warning("setup_orekit_data fallback check: %s", exc)
    OREKIT_AVAILABLE = True
    OREKIT_ENGINE_LABEL = "orekit-12-dp853"
    logger.info("Orekit JVM initialized successfully (%s)", OREKIT_ENGINE_LABEL)
except Exception as exc:
    logger.info("Orekit unavailable (%s); using SciPy DOP853 numerical integrator.", exc)


def get_engine_status() -> dict[str, Any]:
    return {
        "engine": OREKIT_ENGINE_LABEL,
        "orekit_available": OREKIT_AVAILABLE,
        "jvm_started": _JVM_STARTED,
    }


def _atmospheric_density_kg_m3(alt_km: float, f107: float, kp: float) -> float:
    """
    Smooth exponential multi-band thermospheric density model modulated by
    live NOAA F10.7 solar flux and Kp geomagnetic index (good to order-of-mag
    for drag trend & SGP4-vs-numerical sensitivity analysis).
    """
    # Scale bands (h0 km, rho0 kg/m^3, H km)
    bands = (
        (150.0, 2.07e-9, 27.0),
        (200.0, 2.789e-10, 37.1),
        (250.0, 7.248e-11, 45.5),
        (300.0, 2.418e-11, 53.6),
        (350.0, 9.518e-12, 58.2),
        (400.0, 3.725e-12, 58.2),
        (450.0, 1.585e-12, 60.8),
        (500.0, 6.967e-13, 63.8),
        (600.0, 1.454e-13, 71.8),
        (700.0, 3.614e-14, 88.6),
        (800.0, 1.170e-14, 124.6),
        (1000.0, 3.019e-15, 268.0),
    )
    if alt_km > 1500.0:
        return 0.0
    h0, rho0, scale_h = bands[0]
    for b_h, b_r, b_sh in bands:
        if alt_km >= b_h:
            h0, rho0, scale_h = b_h, b_r, b_sh
    base = rho0 * math.exp(-(alt_km - h0) / scale_h)
    # Solar cycle (F10.7) and geomagnetic storm (Kp) modulation factor
    solar_factor = max(0.3, min(4.0, (f107 / 150.0) ** 1.15))
    geo_factor = max(0.8, min(3.5, 1.0 + 0.14 * max(0.0, kp - 2.0)))
    return base * solar_factor * geo_factor


def _gmst_rad(dt: datetime) -> float:
    """Greenwich Mean Sidereal Time (radians) from UTC datetime."""
    jd_u, fr = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second + dt.microsecond / 1e6)
    d = (jd_u + fr) - 2451545.0
    gmst_deg = (280.46061837 + 360.98564736629 * d) % 360.0
    return math.radians(gmst_deg)


def _eci_to_geodetic(r_eci_km: np.ndarray, dt: datetime) -> tuple[float, float, float]:
    """Convert ECI position (km) to approximate spherical/WGS-84 lat, lon, alt."""
    gmst = _gmst_rad(dt)
    cg, sg = math.cos(gmst), math.sin(gmst)
    x_ecef = cg * r_eci_km[0] + sg * r_eci_km[1]
    y_ecef = -sg * r_eci_km[0] + cg * r_eci_km[1]
    z_ecef = r_eci_km[2]
    r_mag = float(np.linalg.norm(r_eci_km))
    lat_deg = math.degrees(math.asin(max(-1.0, min(1.0, z_ecef / max(r_mag, 1.0)))))
    lon_deg = math.degrees(math.atan2(y_ecef, x_ecef))
    alt_km = r_mag - RE_KM
    return lat_deg, lon_deg, alt_km


def _osculating_kepler(r_km: np.ndarray, v_km_s: np.ndarray) -> dict[str, float]:
    r_mag = float(np.linalg.norm(r_km))
    v_mag = float(np.linalg.norm(v_km_s))
    h = np.cross(r_km, v_km_s)
    h_mag = float(np.linalg.norm(h))
    e_vec = ((v_mag**2 - MU_KM3_S2 / r_mag) * r_km - np.dot(r_km, v_km_s) * v_km_s) / MU_KM3_S2
    ecc = float(np.linalg.norm(e_vec))
    energy = 0.5 * v_mag**2 - MU_KM3_S2 / r_mag
    a_km = -MU_KM3_S2 / (2.0 * energy) if abs(energy) > 1e-12 else r_mag
    inc_deg = math.degrees(math.acos(max(-1.0, min(1.0, h[2] / max(h_mag, 1e-12)))))
    return {
        "a_km": round(a_km, 4),
        "e": round(ecc, 6),
        "inc_deg": round(inc_deg, 4),
        "apogee_km": round(a_km * (1.0 + ecc) - RE_KM, 3),
        "perigee_km": round(a_km * (1.0 - ecc) - RE_KM, 3),
    }


def _cowell_rhs(
    _t: float,
    y: np.ndarray,
    f107: float,
    kp: float,
    cd: float,
    cr: float,
    area_m2: float,
    mass_kg: float,
) -> np.ndarray:
    r = y[0:3]
    v = y[3:6]
    rmag = float(np.linalg.norm(r))
    if rmag < RE_KM - 100.0:
        return np.zeros(6)
    x, yy, z = r
    r2 = rmag * rmag
    r3 = r2 * rmag
    z2 = z * z
    zr2 = z2 / r2

    # Two-body central gravity (km/s^2)
    a = -MU_KM3_S2 * r / r3

    # J2 perturbation
    re_r2 = (RE_KM / rmag) ** 2
    j2_k = -1.5 * J2 * MU_KM3_S2 * re_r2 / r3
    a[0] += j2_k * x * (1.0 - 5.0 * zr2)
    a[1] += j2_k * yy * (1.0 - 5.0 * zr2)
    a[2] += j2_k * z * (3.0 - 5.0 * zr2)

    # J3 perturbation
    re_r3 = re_r2 * (RE_KM / rmag)
    j3_k = -0.5 * J3 * MU_KM3_S2 * re_r3 / r3
    a[0] += j3_k * x * (3.0 * (z / rmag) - 7.0 * (z / rmag) * zr2) * 5.0 / 3.0
    a[1] += j3_k * yy * (3.0 * (z / rmag) - 7.0 * (z / rmag) * zr2) * 5.0 / 3.0
    a[2] += j3_k * (6.0 * zr2 - 7.0 * zr2 * zr2 - 0.6) * rmag / rmag * 5.0

    # J4 perturbation (zonal magnitude)
    re_r4 = re_r2 * re_r2
    j4_k = (5.0 / 8.0) * J4 * MU_KM3_S2 * re_r4 / r3
    a[0] += j4_k * x * (3.0 - 42.0 * zr2 + 63.0 * zr2 * zr2) / 3.0
    a[1] += j4_k * yy * (3.0 - 42.0 * zr2 + 63.0 * zr2 * zr2) / 3.0
    a[2] += j4_k * z * (15.0 - 70.0 * zr2 + 63.0 * zr2 * zr2) / 3.0

    # Atmospheric drag driven by NOAA F10.7 / Kp
    alt_km = rmag - RE_KM
    rho = _atmospheric_density_kg_m3(alt_km, f107, kp)
    if rho > 0.0 and mass_kg > 0.0:
        v_atm = np.array([-OMEGA_EARTH_RAD_S * yy, OMEGA_EARTH_RAD_S * x, 0.0])
        v_rel = v - v_atm  # km/s
        v_rel_m_s = v_rel * 1000.0
        speed_m_s = float(np.linalg.norm(v_rel_m_s))
        a_drag_m_s2 = -0.5 * rho * (cd * area_m2 / mass_kg) * speed_m_s * v_rel_m_s
        a += a_drag_m_s2 / 1000.0

    # Simplified solar radiation pressure along fixed sun unit vector (+X/+Y nominal)
    if mass_kg > 0.0 and cr > 0.0:
        sun_dir = np.array([0.85, 0.45, 0.27])
        sun_dir = sun_dir / np.linalg.norm(sun_dir)
        a_srp_m_s2 = -(P_SRP_N_M2 * cr * area_m2 / mass_kg) * sun_dir
        a += a_srp_m_s2 / 1000.0

    return np.concatenate([v, a])


def _propagate_with_orekit(
    r0_km: np.ndarray,
    v0_km_s: np.ndarray,
    t0: datetime,
    times_s: list[float],
    f107: float,
    kp: float,
    cd: float,
    cr: float,
    area_m2: float,
    mass_kg: float,
) -> tuple[list[np.ndarray], list[np.ndarray]]:
    """Run high-precision Orekit DormandPrince853 numerical propagator."""
    from org.hipparchus.geometry.euclidean.threed import Vector3D
    from org.hipparchus.ode.nonstiff import DormandPrince853Integrator
    from org.orekit.forces.gravity import HolmesFeatherstoneAttractionModel
    from org.orekit.forces.gravity.potential import GravityFieldFactory
    from org.orekit.forces.radiation import IsotropicRadiationSingleCoefficient, SolarRadiationPressure
    from org.orekit.bodies import CelestialBodyFactory, OneAxisEllipsoid
    from org.orekit.frames import FramesFactory
    from org.orekit.orbits import CartesianOrbit, OrbitType
    from org.orekit.propagation import SpacecraftState
    from org.orekit.propagation.numerical import NumericalPropagator
    from org.orekit.time import AbsoluteDate, TimeScalesFactory
    from org.orekit.utils import Constants, IERSConventions, PVCoordinates
    from org.orekit.forces.drag import DragForce, IsotropicDrag
    from org.orekit.models.earth.atmosphere import HarrisPriester

    utc = TimeScalesFactory.getUTC()
    eme2000 = FramesFactory.getEME2000()
    itrf = FramesFactory.getITRF(IERSConventions.IERS_2010, True)
    earth = OneAxisEllipsoid(Constants.WGS84_EARTH_EQUATORIAL_RADIUS, Constants.WGS84_EARTH_FLATTENING, itrf)

    init_date = AbsoluteDate(t0.year, t0.month, t0.day, t0.hour, t0.minute, float(t0.second), utc)
    pos = Vector3D(float(r0_km[0] * 1000.0), float(r0_km[1] * 1000.0), float(r0_km[2] * 1000.0))
    vel = Vector3D(float(v0_km_s[0] * 1000.0), float(v0_km_s[1] * 1000.0), float(v0_km_s[2] * 1000.0))
    init_orbit = CartesianOrbit(PVCoordinates(pos, vel), eme2000, init_date, Constants.WGS84_EARTH_MU)

    integrator = DormandPrince853Integrator(0.01, 300.0, 1e-3, 1e-3)
    prop = NumericalPropagator(integrator)
    prop.setOrbitType(OrbitType.CARTESIAN)
    prop.setInitialState(SpacecraftState(init_orbit, float(mass_kg)))

    # 8x8 gravity field
    gravity_provider = GravityFieldFactory.getNormalizedProvider(8, 8)
    prop.addForceModel(HolmesFeatherstoneAttractionModel(earth.getBodyFrame(), gravity_provider))

    # Harris-Priester drag (modulated by solar activity parameter 2..6)
    sun = CelestialBodyFactory.getSun()
    atm = HarrisPriester(sun, earth)
    # Use F10.7/Kp scaling on effective drag coefficient
    eff_cd = float(cd) * max(0.5, min(2.5, (f107 / 150.0) ** 0.7 * (1.0 + 0.08 * max(0.0, kp - 2.0))))
    prop.addForceModel(DragForce(atm, IsotropicDrag(float(area_m2), eff_cd)))

    # Solar radiation pressure
    prop.addForceModel(
        SolarRadiationPressure(sun, earth, IsotropicRadiationSingleCoefficient(float(area_m2), float(cr)))
    )

    rs: list[np.ndarray] = []
    vs: list[np.ndarray] = []
    for dt_s in times_s:
        state = prop.propagate(init_date.shiftedBy(float(dt_s)))
        pv = state.getPVCoordinates(eme2000)
        p = pv.getPosition()
        v = pv.getVelocity()
        rs.append(np.array([p.getX() / 1000.0, p.getY() / 1000.0, p.getZ() / 1000.0]))
        vs.append(np.array([v.getX() / 1000.0, v.getY() / 1000.0, v.getZ() / 1000.0]))
    return rs, vs


def propagate_numerical(
    tle_line1: str,
    tle_line2: str,
    duration_hours: float = 24.0,
    step_sec: float = 900.0,
    f107: float = 150.0,
    kp: float = 2.0,
    cd: float = 2.2,
    cr: float = 1.4,
    area_m2: float = 10.0,
    mass_kg: float = 1000.0,
    weather_source: str = "nominal_fallback",
) -> dict[str, Any]:
    """Propagate a TLE numerically and compare end-of-horizon drift against analytical SGP4."""
    sat = Satrec.twoline2rv(tle_line1.strip(), tle_line2.strip())
    t0 = datetime.now(timezone.utc).replace(microsecond=0)
    jd0, fr0 = jday(t0.year, t0.month, t0.day, t0.hour, t0.minute, t0.second)
    err, r0_list, v0_list = sat.sgp4(jd0, fr0)
    if err != 0:
        raise ValueError(f"SGP4 initialization error code {err}")

    r0 = np.array(r0_list, dtype=float)
    v0 = np.array(v0_list, dtype=float)

    total_s = max(300.0, min(duration_hours * 3600.0, 168.0 * 3600.0))
    step = max(60.0, min(step_sec, 3600.0))
    times_s = list(np.arange(0.0, total_s + 0.1, step))
    if times_s[-1] < total_s:
        times_s.append(total_s)
    # Keep response compact (max 120 samples)
    if len(times_s) > 120:
        stride = max(1, len(times_s) // 100)
        times_s = times_s[::stride]
        if times_s[-1] < total_s:
            times_s.append(total_s)

    active_engine = OREKIT_ENGINE_LABEL
    if OREKIT_AVAILABLE:
        try:
            rs, vs = _propagate_with_orekit(r0, v0, t0, times_s, f107, kp, cd, cr, area_m2, mass_kg)
        except Exception as exc:
            logger.warning("Orekit runtime propagation failed (%s); falling back to SciPy DOP853.", exc)
            active_engine = "scipy-dop853-j2-drag-srp"
            sol = solve_ivp(
                lambda t, y: _cowell_rhs(t, y, f107, kp, cd, cr, area_m2, mass_kg),
                (0.0, total_s),
                np.concatenate([r0, v0]),
                t_eval=times_s,
                method="DOP853",
                rtol=1e-9,
                atol=1e-11,
            )
            rs = [sol.y[0:3, i] for i in range(sol.y.shape[1])]
            vs = [sol.y[3:6, i] for i in range(sol.y.shape[1])]
    else:
        sol = solve_ivp(
            lambda t, y: _cowell_rhs(t, y, f107, kp, cd, cr, area_m2, mass_kg),
            (0.0, total_s),
            np.concatenate([r0, v0]),
            t_eval=times_s,
            method="DOP853",
            rtol=1e-9,
            atol=1e-11,
        )
        rs = [sol.y[0:3, i] for i in range(sol.y.shape[1])]
        vs = [sol.y[3:6, i] for i in range(sol.y.shape[1])]

    samples: list[dict[str, Any]] = []
    sgp4_drift_end_km = 0.0
    for idx, (dt_s, r_vec, v_vec) in enumerate(zip(times_s, rs, vs)):
        dt = t0 + timedelta(seconds=float(dt_s))
        lat, lon, alt = _eci_to_geodetic(r_vec, dt)
        jd_t, fr_t = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        e_t, r_sgp4, _ = sat.sgp4(jd_t, fr_t)
        drift_km = float(np.linalg.norm(r_vec - np.array(r_sgp4))) if e_t == 0 else None
        if idx == len(times_s) - 1 and drift_km is not None:
            sgp4_drift_end_km = drift_km
        samples.append({
            "t_utc": dt.isoformat(),
            "t_offset_min": round(float(dt_s) / 60.0, 2),
            "r_eci_km": [round(float(x), 3) for x in r_vec],
            "v_eci_km_s": [round(float(x), 5) for x in v_vec],
            "alt_km": round(alt, 3),
            "lat_deg": round(lat, 3),
            "lon_deg": round(lon, 3),
            "sgp4_drift_km": round(drift_km, 4) if drift_km is not None else None,
        })

    return {
        "engine": active_engine,
        "weather_source": weather_source,
        "space_weather": {"f107_flux": round(f107, 2), "kp_index": round(kp, 2)},
        "ballistics": {"cd": cd, "cr": cr, "area_m2": area_m2, "mass_kg": mass_kg},
        "epoch_utc": t0.isoformat(),
        "duration_hours": round(total_s / 3600.0, 2),
        "initial_elements": _osculating_kepler(rs[0], vs[0]),
        "final_elements": _osculating_kepler(rs[-1], vs[-1]),
        "sgp4_drift_km_at_end": round(sgp4_drift_end_km, 4),
        "samples": samples,
    }


def _foster_pc_2d(miss_m: float, hbr_m: float, sx_m: float, sy_m: float) -> float:
    """2D Foster/Chan collision probability integral over circular HBR disk."""
    sx = max(sx_m, 1.0)
    sy = max(sy_m, 1.0)
    inv_2pi = 1.0 / (2.0 * math.pi * sx * sy)

    def integrand(th: float, r: float) -> float:
        x = miss_m + r * math.cos(th)
        y = r * math.sin(th)
        return r * inv_2pi * math.exp(-0.5 * ((x / sx) ** 2 + (y / sy) ** 2))

    val, _ = dblquad(integrand, 0.0, max(hbr_m, 0.1), lambda _r: 0.0, lambda _r: 2.0 * math.pi, epsabs=1e-14, epsrel=1e-8)
    return float(max(0.0, min(1.0, val)))


def analyze_conjunction_bplane(
    miss_km: float,
    rel_speed_km_s: float | None = None,
    rtn_m: dict[str, float | None] | None = None,
    hbr_m: float = 20.0,
    sigma_r_m: float = 150.0,
    sigma_t_m: float = 400.0,
    sigma_n_m: float = 200.0,
    covariance_source: str = "parametric_user_sigma",
) -> dict[str, Any]:
    """Compute B-plane 1σ/3σ uncertainty ellipse, Mahalanobis distance & Foster 2D Pc."""
    miss_m = max(0.0, miss_km) * 1000.0
    # Project (R, N) into canonical B-plane semi-axes
    sr = max(1.0, sigma_r_m)
    sn = max(1.0, sigma_n_m)
    semi_major_1s = max(sr, sn)
    semi_minor_1s = min(sr, sn)
    orientation_deg = 0.0 if sn >= sr else 90.0

    # Generate true 3σ ellipse polygon points centered at (miss_m, 0)
    pts_3s: list[list[float]] = []
    pts_1s: list[list[float]] = []
    for k in range(37):
        th = (2.0 * math.pi * k) / 36.0
        pts_1s.append([round(miss_m + sr * math.cos(th), 2), round(sn * math.sin(th), 2)])
        pts_3s.append([round(miss_m + 3.0 * sr * math.cos(th), 2), round(3.0 * sn * math.sin(th), 2)])

    mahalanobis = miss_m / sr
    pc = _foster_pc_2d(miss_m, hbr_m, sr, sn)

    return {
        "covariance_source": covariance_source,
        "miss_distance_m": round(miss_m, 2),
        "hbr_m": round(hbr_m, 2),
        "relative_speed_km_s": rel_speed_km_s,
        "sigma_r_m": round(sr, 2),
        "sigma_t_m": round(max(1.0, sigma_t_m), 2),
        "sigma_n_m": round(sn, 2),
        "semi_major_1sigma_m": round(semi_major_1s, 2),
        "semi_minor_1sigma_m": round(semi_minor_1s, 2),
        "semi_major_3sigma_m": round(3.0 * semi_major_1s, 2),
        "semi_minor_3sigma_m": round(3.0 * semi_minor_1s, 2),
        "orientation_deg": orientation_deg,
        "mahalanobis_distance": round(mahalanobis, 3),
        "foster_pc": pc,
        "ellipse_points_1sigma": pts_1s,
        "ellipse_points_3sigma": pts_3s,
    }


def plan_cam_maneuver(
    altitude_km: float = 550.0,
    miss_km: float = 0.5,
    target_miss_km: float = 5.0,
    lead_time_hours: float = 24.0,
    hbr_m: float = 20.0,
    sigma_r_m: float = 150.0,
    sigma_t_m: float = 400.0,
    sigma_n_m: float = 200.0,
    mass_kg: float = 500.0,
    isp_s: float = 220.0,
    covariance_source: str = "parametric_user_sigma",
) -> dict[str, Any]:
    """Compute B-plane geometry + impulsive CW along-track CAM delta-v trade curve."""
    r_orb = RE_KM + max(160.0, altitude_km)
    period_s = 2.0 * math.pi * math.sqrt(r_orb**3 / MU_KM3_S2)
    needed_shift_m = max(0.0, (target_miss_km - miss_km) * 1000.0)

    def _eval_burn(dt_s: float, orbits: float) -> dict[str, Any]:
        dv_m_s = needed_shift_m / (3.0 * max(dt_s, 60.0)) if needed_shift_m > 0 else 0.0
        prop_kg = mass_kg * (1.0 - math.exp(-dv_m_s / (G0_M_S2 * max(isp_s, 1.0))))
        post_miss_km = max(miss_km, target_miss_km) if needed_shift_m > 0 else miss_km
        post_pc = _foster_pc_2d(post_miss_km * 1000.0, hbr_m, sigma_r_m, sigma_n_m)
        return {
            "lead_orbits": round(orbits, 2),
            "lead_hours": round(dt_s / 3600.0, 2),
            "delta_v_m_s": round(dv_m_s, 5),
            "propellant_g": round(prop_kg * 1000.0, 2),
            "post_miss_km": round(post_miss_km, 3),
            "post_foster_pc": post_pc,
        }

    bplane = analyze_conjunction_bplane(
        miss_km=miss_km,
        hbr_m=hbr_m,
        sigma_r_m=sigma_r_m,
        sigma_t_m=sigma_t_m,
        sigma_n_m=sigma_n_m,
        covariance_source=covariance_source,
    )
    orbit_sweep = [0.5, 1.0, 2.0, 3.0, 6.0, 12.0, 24.0]
    trade_curve = [_eval_burn(o * period_s, o) for o in orbit_sweep]
    selected = _eval_burn(lead_time_hours * 3600.0, (lead_time_hours * 3600.0) / period_s)

    return {
        "engine": OREKIT_ENGINE_LABEL,
        "covariance_source": covariance_source,
        "altitude_km": round(altitude_km, 2),
        "orbital_period_min": round(period_s / 60.0, 2),
        "mass_kg": mass_kg,
        "isp_s": isp_s,
        "bplane": bplane,
        "selected_burn": selected,
        "trade_curve": trade_curve,
    }
