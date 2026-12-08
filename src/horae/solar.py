"""Where the sun is: day length and whether it is up, from a site's latitude and longitude.

The formulas are NOAA's low-precision ones (declination and the equation of time
from the fractional year). They are good to a minute or two, which is far finer
than any window a hypothesis is tested in.
"""

from __future__ import annotations

import numpy as np

# The sun counts as up while its upper edge is above the horizon, allowing for
# refraction: its centre is 0.833 degrees below it.
HORIZON = np.radians(-0.833)


def _angles(utc: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Solar declination (radians) and equation of time (minutes) at UTC seconds."""
    # Day of the year, from 0, without calendar arithmetic per element.
    dt = utc.astype("datetime64[s]")
    year_start = dt.astype("datetime64[Y]")
    doy = (dt - year_start).astype("timedelta64[s]").astype(np.int64) / 86400.0
    year = year_start.astype(np.int64) + 1970
    length = np.where((year % 4 == 0) & ((year % 100 != 0) | (year % 400 == 0)), 366.0, 365.0)
    gamma = 2 * np.pi / length * (doy - 0.5)
    decl = (
        0.006918
        - 0.399912 * np.cos(gamma)
        + 0.070257 * np.sin(gamma)
        - 0.006758 * np.cos(2 * gamma)
        + 0.000907 * np.sin(2 * gamma)
        - 0.002697 * np.cos(3 * gamma)
        + 0.00148 * np.sin(3 * gamma)
    )
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * np.cos(gamma)
        - 0.032077 * np.sin(gamma)
        - 0.014615 * np.cos(2 * gamma)
        - 0.040849 * np.sin(2 * gamma)
    )
    return decl, eqtime


def day_length(utc: np.ndarray, latitude: float) -> np.ndarray:
    """Hours from sunrise to sunset on the day around each UTC time, at a latitude.

    Polar day is 24 and polar night 0."""
    decl, _ = _angles(np.asarray(utc, dtype=np.int64))
    phi = np.radians(latitude)
    cos_h = (np.sin(HORIZON) - np.sin(phi) * np.sin(decl)) / (np.cos(phi) * np.cos(decl))
    h = np.arccos(np.clip(cos_h, -1.0, 1.0))
    return 24.0 * h / np.pi


def sun_up(utc: np.ndarray, latitude: float, longitude: float) -> np.ndarray:
    """Whether the sun is up at each UTC time (seconds since the epoch)."""
    utc = np.asarray(utc, dtype=np.int64)
    decl, eqtime = _angles(utc)
    minutes = (utc % 86400) / 60.0
    solar_minutes = minutes + eqtime + 4.0 * longitude
    hour_angle = np.radians(solar_minutes / 4.0 - 180.0)
    phi = np.radians(latitude)
    sin_elev = np.sin(phi) * np.sin(decl) + np.cos(phi) * np.cos(decl) * np.cos(hour_angle)
    return sin_elev > np.sin(HORIZON)
