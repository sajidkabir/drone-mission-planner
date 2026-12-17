"""Wind, per-leg airspeed, and climb/descent energy.

These are the effects that flip real go/no-go decisions: a headwind leg
takes longer at the same airspeed power, a crosswind stronger than the
airspeed cannot be crabbed against, and climbing costs potential energy
that descending does not refund.
"""

import math

from drone_mission_planner.energy import AircraftSpec, assess_mission
from drone_mission_planner.mission import Mission, Waypoint, Wind, wind_ground_speed
from drone_mission_planner.report import build_report

# Two points due north of each other, about 1.11 km apart.
SOUTH = (23.8103, 90.4125)
NORTH = (23.8203, 90.4125)


def northbound(wind=None, speed=10.0, end_altitude=50.0, leg_speed=None):
    return Mission(
        name="Northbound",
        cruise_speed_mps=speed,
        wind=wind,
        waypoints=[
            Waypoint(*SOUTH, altitude_m=50.0),
            Waypoint(*NORTH, altitude_m=end_altitude, speed_mps=leg_speed),
        ],
    )


def test_wind_triangle_head_tail_cross():
    ground, heading = wind_ground_speed(0.0, 10.0, Wind(5.0, 0.0))
    assert ground == 5.0 and heading == 0.0  # headwind from the north
    ground, heading = wind_ground_speed(0.0, 10.0, Wind(5.0, 180.0))
    assert ground == 15.0 and heading == 0.0  # tailwind from the south
    ground, heading = wind_ground_speed(0.0, 10.0, Wind(5.0, 90.0))
    assert abs(heading - 30.0) < 1e-9  # crab east into an easterly
    assert abs(ground - math.sqrt(75.0)) < 1e-9


def test_headwind_doubles_leg_time_and_energy():
    aircraft = AircraftSpec(battery_wh=400.0)
    calm = assess_mission(northbound(), aircraft)
    head = assess_mission(northbound(wind=Wind(5.0, 0.0)), aircraft)
    tail = assess_mission(northbound(wind=Wind(5.0, 180.0)), aircraft)
    assert abs(head.total_time_s - 2.0 * calm.total_time_s) < 1e-6
    assert abs(head.cruise_energy_wh - 2.0 * calm.cruise_energy_wh) < 1e-6
    assert tail.total_time_s < calm.total_time_s
    assert tail.cruise_energy_wh < calm.cruise_energy_wh
    leg = head.leg_energies[0]
    assert leg.airspeed_mps == 10.0 and leg.ground_speed_mps == 5.0


def test_wind_round_trip_can_flip_the_verdict():
    # Out north into a 6 m/s northerly at 10 m/s airspeed, back south with
    # it as a tailwind. The round trip is slower and hungrier than calm,
    # because the headwind leg loses more time than the tailwind leg gains.
    def round_trip(wind):
        return Mission(
            cruise_speed_mps=10.0,
            wind=wind,
            waypoints=[Waypoint(*SOUTH), Waypoint(*NORTH), Waypoint(*SOUTH)],
        )

    aircraft = AircraftSpec(battery_wh=400.0)
    calm = assess_mission(round_trip(None), aircraft)
    windy = assess_mission(round_trip(Wind(6.0, 0.0)), aircraft)
    assert windy.total_time_s > calm.total_time_s
    assert windy.total_energy_wh > calm.total_energy_wh


def test_crosswind_stronger_than_airspeed_is_infeasible():
    result = assess_mission(
        northbound(wind=Wind(12.0, 90.0)), AircraftSpec(battery_wh=400.0)
    )
    assert result.verdict == "infeasible"
    assert result.infeasible_legs == [1]
    assert "wind on leg 1" in result.binding_constraint
    assert "crosswind" in result.binding_constraint
    report = build_report(
        northbound(wind=Wind(12.0, 90.0)), aircraft=AircraftSpec(battery_wh=400.0)
    )
    assert "INFEASIBLE" in report
    assert "not flyable as planned" in report


def test_headwind_cancelling_progress_is_infeasible():
    result = assess_mission(
        northbound(wind=Wind(10.0, 0.0)), AircraftSpec(battery_wh=400.0)
    )
    assert result.verdict == "infeasible"
    assert "headwind cancels" in result.binding_constraint


def test_per_leg_speed_overrides_cruise():
    aircraft = AircraftSpec(battery_wh=400.0)
    slow = assess_mission(northbound(leg_speed=5.0), aircraft)
    cruise = assess_mission(northbound(), aircraft)
    assert slow.leg_energies[0].airspeed_mps == 5.0
    assert abs(slow.total_time_s - 2.0 * cruise.total_time_s) < 1e-6
    # Slower is not automatically cheaper per metre for a multirotor: the
    # induced term rises as speed falls. Just check the model responds.
    assert slow.cruise_energy_wh != cruise.cruise_energy_wh


def test_climb_costs_potential_energy_descent_refunds_nothing():
    aircraft = AircraftSpec(battery_wh=400.0)
    flat = assess_mission(northbound(), aircraft)
    climb = assess_mission(northbound(end_altitude=150.0), aircraft)
    expected_wh = (
        aircraft.mass_kg * 9.80665 * 100.0 / aircraft.climb_efficiency / 3600.0
    )
    assert abs(climb.vertical_energy_wh - expected_wh) < 1e-9
    assert abs((climb.total_energy_wh - flat.total_energy_wh) - expected_wh) < 1e-9
    # Same geometry flown downhill from 150 m: no credit, same cruise cost.
    downhill = Mission(
        cruise_speed_mps=10.0,
        waypoints=[
            Waypoint(*SOUTH, altitude_m=150.0),
            Waypoint(*NORTH, altitude_m=50.0),
        ],
    )
    descent = assess_mission(downhill, aircraft)
    assert descent.vertical_energy_wh == 0.0
    assert abs(descent.total_energy_wh - flat.total_energy_wh) < 1e-9


def test_descent_rate_extends_a_short_steep_leg():
    # 111 m horizontal, 100 m down at 2 m/s descent rate needs 50 s, far
    # longer than the 11 s horizontal leg. Time and energy must grow.
    steep = Mission(
        cruise_speed_mps=10.0,
        waypoints=[
            Waypoint(23.8103, 90.4125, altitude_m=150.0),
            Waypoint(23.8113, 90.4125, altitude_m=50.0),
        ],
    )
    result = assess_mission(steep, AircraftSpec(battery_wh=400.0))
    assert result.leg_energies[0].time_s >= 50.0
    assert result.vertical_energy_wh > 0.0


def test_json_round_trip_preserves_wind_and_leg_speed():
    mission = northbound(wind=Wind(5.0, 270.0), leg_speed=8.0)
    loaded = Mission.from_json(mission.to_json())
    assert loaded.wind == Wind(5.0, 270.0)
    assert loaded.waypoints[1].speed_mps == 8.0
    assert loaded.legs()[0].airspeed_mps == 8.0
    assert loaded.legs()[0].altitude_change_m == 0.0


def test_report_shows_wind_and_ground_speed():
    report = build_report(
        northbound(wind=Wind(5.0, 0.0)), aircraft=AircraftSpec(battery_wh=400.0)
    )
    assert "Wind:" in report and "from 0 deg" in report
    assert "ground 5.0 m/s" in report
    assert "Vertical energy:" in report
