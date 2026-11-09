"""
Solar geometry for the 3D viewer's sun-path overlay.

Wraps `sun_position()` from ../solweiglib.py (a sibling of this repo under
enjoygames/src/) rather than re-implementing solar geometry here. That
function is an implementation of the NREL Solar Position Algorithm (Reda &
Andreas 2003); its own docstring notes it was checked against the NOAA solar
calculator (https://gml.noaa.gov/grad/solcalc/azel.html) and matches to
within about 0.0003°, so reusing it satisfies "NOAA algorithm" without
duplicating ~2000 lines of astronomical code that's easy to get subtly wrong.

azimuth is compass convention: 0=N, 90=E, 180=S, 270=W, matching NOAA.
altitude is degrees above the horizon (negative = below).
"""

from __future__ import annotations

import datetime
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config

_SOLWEIGLIB_DIR = str(config.BASE_DIR.parent)   # enjoygames/src/, sibling of lidar-studio/
if _SOLWEIGLIB_DIR not in sys.path:
    sys.path.insert(0, _SOLWEIGLIB_DIR)

import solweiglib  # noqa: E402  (sys.path must be patched first)

# Standard atmospheric-refraction sunrise/sunset threshold (apparent altitude,
# accounts for the sun's radius + refraction — the same definition NOAA uses).
HORIZON_DEG = -0.833

# USGS 3DEP / NAIP are CONUS(+AK/HI)-only, so a longitude-bucketed lookup into
# the standard US IANA zones is enough — and unlike a fixed lon/15 offset,
# ZoneInfo carries real DST transition dates, so "local clock time" (e.g.
# Philadelphia switching between EST and EDT) comes out correct automatically.
_US_TZ_BUCKETS = [
    (-87.0, "America/New_York"),
    (-102.0, "America/Chicago"),
    (-115.0, "America/Denver"),
    (-125.0, "America/Los_Angeles"),
    (-180.0, "America/Anchorage"),
]


def _tz_name_for_lon(lon: float) -> str:
    for min_lon, name in _US_TZ_BUCKETS:
        if lon > min_lon:
            return name
    return "Pacific/Honolulu"


def _location(lat: float, lon: float, elevation_m: float = 0.0) -> dict:
    return {"latitude": lat, "longitude": lon, "altitude": elevation_m}


def sun_position(dt_utc: datetime.datetime, lat: float, lon: float,
                  elevation_m: float = 0.0) -> tuple[float, float]:
    """(azimuth_deg, altitude_deg) for one UTC instant."""
    sun = solweiglib.sun_position(dt_utc, _location(lat, lon, elevation_m))
    return float(sun["azimuth"]), float(90.0 - sun["zenith"])


def utc_offset_hours(lon: float, date: datetime.date) -> float:
    """Actual local-clock UTC offset for this date, DST included.

    Computed at local noon on `date` (safely away from the 2am DST
    transition hour) so each date gets the correct EST/EDT (etc.) offset —
    unlike a single fixed lon/15 approximation, this makes e.g. Philadelphia
    read UTC-5 in January and UTC-4 in July, matching real wall-clock time.
    """
    tz = ZoneInfo(_tz_name_for_lon(lon))
    dt = datetime.datetime(date.year, date.month, date.day, 12, 0, tzinfo=tz)
    return dt.utcoffset().total_seconds() / 3600.0


def _interp_crossing(points: list[dict], rising: bool) -> float | None:
    """Local hour (decimal) where the path crosses HORIZON_DEG, or None."""
    for a, b in zip(points, points[1:]):
        da, db = a["altitude"] - HORIZON_DEG, b["altitude"] - HORIZON_DEG
        if rising and da < 0 <= db:
            frac = -da / (db - da)
        elif not rising and da >= 0 > db:
            frac = da / (da - db)
        else:
            continue
        return round(a["hour"] + frac * (b["hour"] - a["hour"]), 3)
    return None


def day_path(lat: float, lon: float, date: datetime.date, tz_offset: float | None,
             elevation_m: float = 0.0, step_minutes: float = 10.0) -> dict:
    """The sun's azimuth/altitude path across one local day.

    `tz_offset`: explicit UTC-offset override, or None to auto-detect the
    correct local-clock offset for *this specific date* (DST included) from
    longitude — so a summer date and a winter date for the same site each
    get their own correct offset rather than sharing one fixed value.

    `points` only includes samples above HORIZON_DEG (the visible arc);
    `sunrise`/`sunset` are the interpolated local-hour horizon crossings.
    """
    resolved_offset = tz_offset if tz_offset is not None else utc_offset_hours(lon, date)

    all_points = []
    n_steps = int(24 * 60 / step_minutes) + 1
    for i in range(n_steps):
        minutes = i * step_minutes
        local_dt = (datetime.datetime(date.year, date.month, date.day)
                    + datetime.timedelta(minutes=minutes))
        dt_utc = local_dt - datetime.timedelta(hours=resolved_offset)
        az, alt = sun_position(dt_utc, lat, lon, elevation_m)
        all_points.append({"hour": round(minutes / 60.0, 4),
                           "azimuth": round(az, 3), "altitude": round(alt, 3)})

    sunrise = _interp_crossing(all_points, rising=True)
    sunset = _interp_crossing(all_points, rising=False)
    visible = [p for p in all_points if p["altitude"] >= HORIZON_DEG]

    return {"date": date.isoformat(), "points": visible,
            "sunrise": sunrise, "sunset": sunset, "tz_offset": resolved_offset}


def reference_dates(year: int) -> dict:
    """Fixed calendar-date approximations (+/- a day) for the year's
    solstices/equinoxes — precise enough for a visual sun-path diagram."""
    return {
        "summer_solstice": datetime.date(year, 6, 21),
        "winter_solstice": datetime.date(year, 12, 21),
        "spring_equinox":  datetime.date(year, 3, 20),
        "fall_equinox":    datetime.date(year, 9, 22),
    }


def sun_diagram(lat: float, lon: float, elevation_m: float = 0.0,
                 date: datetime.date | None = None,
                 tz_offset: float | None = None,
                 step_minutes: float = 10.0) -> dict:
    """Everything the viewer needs for the sun-path overlay in one call:
    the year's reference arcs (solstices/equinox), the selected day's arc
    with sunrise/sunset, and the current instantaneous position (only when
    the selected day is today and the sun is up).

    When `tz_offset` is omitted, each date (selected day, each reference
    arc, "now") resolves its own correct local-clock offset — e.g. a winter
    solstice arc gets EST while a summer solstice arc for the same site gets
    EDT, rather than one offset being wrong for whichever isn't "now"'s season.
    """
    today = datetime.date.today()
    selected_date = date or today
    year = selected_date.year

    reference_arcs = {
        key: day_path(lat, lon, d, tz_offset, elevation_m, step_minutes)
        for key, d in reference_dates(year).items()
    }
    selected_day = day_path(lat, lon, selected_date, tz_offset, elevation_m, step_minutes)

    current = None
    if selected_date == today:
        now_utc = datetime.datetime.utcnow()
        az, alt = sun_position(now_utc, lat, lon, elevation_m)
        if alt >= HORIZON_DEG:
            current = {"azimuth": round(az, 3), "altitude": round(alt, 3),
                       "datetime_utc": now_utc.isoformat() + "Z"}

    return {
        "lat": lat, "lon": lon, "elevation_m": elevation_m,
        "tz_offset": selected_day["tz_offset"], "year": year,
        "reference_arcs": reference_arcs,
        "selected_day": selected_day,
        "current": current,
    }
