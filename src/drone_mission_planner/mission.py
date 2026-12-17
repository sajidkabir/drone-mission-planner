"""Mission data model: waypoints, legs, and JSON round-tripping.

A Mission is an ordered list of Waypoints flown at a cruise airspeed,
with optional per-leg airspeeds and an optional steady wind. The
first waypoint is normally the launch point and the last one the recovery
point, but the model does not force that: legs are simply computed between
consecutive waypoints.

A mission file is JSON with this shape (the "aircraft" and "geofence"
sections are read by the CLI and the report builder, not by this module):

    {
      "name": "Dhaka north survey",
      "cruise_speed_mps": 10.0,
      "wind": {"speed_mps": 5.0, "direction_from_deg": 270},
      "aircraft": {"mass_kg": 3.0, "battery_wh": 400.0},
      "geofence": [[23.80, 90.40], [23.80, 90.475], ...],
      "waypoints": [
        {"lat": 23.8103, "lon": 90.4125, "altitude_m": 50, "action": "none"},
        {"lat": 23.83, "lon": 90.43, "altitude_m": 60, "action": "photo",
         "speed_mps": 8.0}
      ]
    }

Waypoint actions are "none" (pass through), "photo" (trigger a camera at
the point, no dwell time), and "loiter" (hold position for loiter_s
seconds, which costs hover energy).

Speed convention: ``speed_mps`` on a waypoint is the commanded airspeed
for the leg that ends at that waypoint. Waypoints without it use the
mission cruise speed. Wind uses the meteorological convention:
``direction_from_deg`` is where the wind comes FROM, so 270 means a
westerly blowing toward the east.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from .geo import haversine_m, initial_bearing_deg

ACTIONS = ("none", "photo", "loiter")


@dataclass
class Wind:
    """Steady wind. Direction is where it comes FROM, degrees true."""

    speed_mps: float = 0.0
    direction_from_deg: float = 0.0

    def __post_init__(self) -> None:
        if self.speed_mps < 0:
            raise ValueError("wind speed cannot be negative")
        self.direction_from_deg %= 360.0

    def to_dict(self) -> dict:
        return {
            "speed_mps": self.speed_mps,
            "direction_from_deg": self.direction_from_deg,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Wind":
        return cls(
            speed_mps=float(data.get("speed_mps", 0.0)),
            direction_from_deg=float(
                data.get("direction_from_deg", data.get("from_deg", 0.0))
            ),
        )


def wind_ground_speed(
    course_deg: float, airspeed_mps: float, wind: Wind | None
) -> tuple[float, float]:
    """Return (ground_speed_mps, heading_deg) to hold the given course.

    The aircraft crabs into the crosswind component, so only the
    along-track part of its airspeed plus the along-track wind component
    moves it over the ground. Raises ValueError when the crosswind is
    stronger than the airspeed (the track cannot be held) or when the
    headwind cancels all ground progress.
    """
    if airspeed_mps <= 0:
        raise ValueError("airspeed must be positive")
    if wind is None or wind.speed_mps == 0:
        return airspeed_mps, course_deg % 360.0
    rel = math.radians(wind.direction_from_deg - course_deg)
    crosswind = wind.speed_mps * math.sin(rel)
    along_wind = -wind.speed_mps * math.cos(rel)
    if abs(crosswind) > airspeed_mps:
        raise ValueError(
            f"crosswind {abs(crosswind):.1f} m/s exceeds airspeed "
            f"{airspeed_mps:.1f} m/s, track cannot be held"
        )
    crab_deg = math.degrees(math.asin(crosswind / airspeed_mps))
    ground = math.sqrt(airspeed_mps**2 - crosswind**2) + along_wind
    if ground <= 0:
        raise ValueError(
            f"headwind cancels ground progress at airspeed {airspeed_mps:.1f} m/s"
        )
    heading = (course_deg + crab_deg) % 360.0
    if heading > 359.999999 or heading < 1e-9:
        heading = 0.0
    return ground, heading


@dataclass
class Waypoint:
    """One point in a mission."""

    lat: float
    lon: float
    altitude_m: float = 50.0
    action: str = "none"
    loiter_s: float = 0.0
    speed_mps: float | None = None  # airspeed for the leg ending here

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(
                f"unknown waypoint action {self.action!r}, expected one of {ACTIONS}"
            )
        if self.loiter_s < 0:
            raise ValueError("loiter_s cannot be negative")
        if self.speed_mps is not None and self.speed_mps <= 0:
            raise ValueError("speed_mps must be positive")

    @property
    def dwell_s(self) -> float:
        """Seconds spent holding at this waypoint (loiter actions only)."""
        return self.loiter_s if self.action == "loiter" else 0.0

    def to_dict(self) -> dict:
        return {
            "lat": self.lat,
            "lon": self.lon,
            "altitude_m": self.altitude_m,
            "action": self.action,
            "loiter_s": self.loiter_s,
            "speed_mps": self.speed_mps,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Waypoint":
        return cls(
            lat=float(data["lat"]),
            lon=float(data["lon"]),
            altitude_m=float(data.get("altitude_m", 50.0)),
            action=str(data.get("action", "none")),
            loiter_s=float(data.get("loiter_s", 0.0)),
            speed_mps=(
                float(data["speed_mps"]) if data.get("speed_mps") is not None else None
            ),
        )


@dataclass
class Leg:
    """One flown segment between two consecutive waypoints."""

    index: int  # 1-based leg number
    from_index: int  # 0-based waypoint index the leg departs from
    to_index: int  # 0-based waypoint index the leg arrives at
    distance_m: float
    bearing_deg: float
    cumulative_m: float  # distance from mission start to the end of this leg
    airspeed_mps: float = 0.0  # commanded airspeed on this leg
    altitude_change_m: float = 0.0  # destination altitude minus departure


@dataclass
class Mission:
    """An ordered waypoint list with cruise speed, per-leg speeds, wind."""

    name: str = "Untitled mission"
    waypoints: list[Waypoint] = field(default_factory=list)
    cruise_speed_mps: float = 12.0
    wind: Wind | None = None

    def legs(self) -> list[Leg]:
        """Compute the leg between each pair of consecutive waypoints."""
        legs: list[Leg] = []
        cumulative = 0.0
        for i in range(len(self.waypoints) - 1):
            a = self.waypoints[i]
            b = self.waypoints[i + 1]
            distance = haversine_m(a.lat, a.lon, b.lat, b.lon)
            cumulative += distance
            legs.append(
                Leg(
                    index=i + 1,
                    from_index=i,
                    to_index=i + 1,
                    distance_m=distance,
                    bearing_deg=initial_bearing_deg(a.lat, a.lon, b.lat, b.lon),
                    cumulative_m=cumulative,
                    airspeed_mps=(
                        b.speed_mps if b.speed_mps is not None
                        else self.cruise_speed_mps
                    ),
                    altitude_change_m=b.altitude_m - a.altitude_m,
                )
            )
        return legs

    def total_distance_m(self) -> float:
        """Sum of all leg distances, in metres."""
        return sum(leg.distance_m for leg in self.legs())

    def total_dwell_s(self) -> float:
        """Total loiter time across all waypoints, in seconds."""
        return sum(wp.dwell_s for wp in self.waypoints)

    def estimated_duration_s(self, cruise_speed_mps: float | None = None) -> float:
        """Flight time estimate: cruise time over all legs plus dwell time.

        Wind and per-leg airspeeds are included through ground speed.
        Vertical time, acceleration, and turns are not included here; the
        energy assessment adds vertical time and the report uses that
        total. A cruise_speed_mps argument forces that airspeed on every
        leg, ignoring per-leg speeds.
        """
        if cruise_speed_mps is not None and cruise_speed_mps <= 0:
            raise ValueError("cruise speed must be positive")
        total = self.total_dwell_s()
        for leg in self.legs():
            airspeed = (
                cruise_speed_mps if cruise_speed_mps is not None else leg.airspeed_mps
            )
            ground, _heading = wind_ground_speed(leg.bearing_deg, airspeed, self.wind)
            total += leg.distance_m / ground
        return total

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "cruise_speed_mps": self.cruise_speed_mps,
            "wind": self.wind.to_dict() if self.wind is not None else None,
            "waypoints": [wp.to_dict() for wp in self.waypoints],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Mission":
        return cls(
            name=str(data.get("name", "Untitled mission")),
            cruise_speed_mps=float(data.get("cruise_speed_mps", 12.0)),
            waypoints=[Waypoint.from_dict(wp) for wp in data.get("waypoints", [])],
            wind=Wind.from_dict(data["wind"]) if data.get("wind") else None,
        )

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    @classmethod
    def from_json(cls, text: str) -> "Mission":
        return cls.from_dict(json.loads(text))

    def save_json(self, path: str | Path) -> None:
        Path(path).write_text(self.to_json() + "\n", encoding="utf-8")

    @classmethod
    def load_json(cls, path: str | Path) -> "Mission":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))
