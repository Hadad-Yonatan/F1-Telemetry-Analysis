"""Offline demo: a synthetic, clearly labelled Time Trial through the real pipeline.

Nothing here is real telemetry. ``write_demo_capture`` deterministically writes
an ordinary F1CAPv1 capture of a fictional circuit using the production
``CaptureWriter`` and the F1 25 packet layouts the game sends; the same seed
always gives byte-identical files. ``build_demo`` then runs that capture through
the production pipeline (capture inspection, ``analyze_capture``, verified
bundle, library import) into separate managed demo roots under
``<data root>/demo``. It never reads or writes the user's recordings, analysis
results, session index or app database, and it holds the same app-wide
operation lease as every other expensive job, so it never runs concurrently
with a recording, verification, analysis or index rebuild.

``DemoJobs`` is the thin adapter a local-app route can call: it runs the build
or reset as the app's one background operation through
``RecordingRuntime.start_background`` (busy is 409, a repeated request
identifier returns the same operation, stages are reported truthfully).
"""

from __future__ import annotations

import math
import os
import random
import shutil
import sqlite3
import stat
import time
import uuid
from bisect import bisect_right
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

from f1.packets import (
    PacketCarTelemetryData,
    PacketLapData,
    PacketMotionData,
    PacketMotionExData,
    PacketSessionData,
    PacketSessionHistoryData,
)

from f1_telemetry.app_runtime import AppError, FileLease, safe_path
from f1_telemetry.capture_format import CaptureWriter


# -- labels and fixed identity --------------------------------------------------

DEFAULT_SEED = 2025
DEMO_DIRECTORY = "demo"
DEMO_CAPTURE_BASENAME = "synthetic-demo-time-trial.f1cap"
DEMO_LABEL = "Synthetic demo session — generated data, not real telemetry"
DEMO_TRACK_LABEL = "Synthetic demo circuit (fictional)"
DEMO_DRIVER_LABEL = "Synthetic demo driver"
# A track ID outside the game's real circuits, so no corner catalog matches it.
DEMO_TRACK_ID = 99
# Fixed so the same seed always produces the same bytes (2026-01-01T00:00:00Z).
DEMO_CREATED_UNIX_NS = 1_767_225_600_000_000_000
# RFC 5737 documentation address: never a real sender.
DEMO_SENDER = ("192.0.2.25", 20777)
DEMO_SESSION_UID_BASE = 0x5D_E0_00_00_00_00_00_00

KIND_BUILD = "demo"
KIND_RESET = "demo-reset"
BUSY = "Another operation is running. Wait for it to finish, then open the demo again."
CANCELLED = "Cancelled. The demo was not changed."
FINISHING_STAGE = "Finishing: saving and indexing the demo"

FRAME_RATE_HZ = 20
_FRAME_MS = 1000 // FRAME_RATE_HZ
_RUN_UP_MS = 3_000
_IN_LAP_MS = 2_500
_G = 9.81
_V_MAX = 88.0  # m/s, about 317 km/h


class DemoError(AppError):
    """A clean, user-presentable demo failure (409 when busy or cancelled)."""


# -- fictional circuit ------------------------------------------------------------

# (kind, value...) clockwise; "a" and "b" straights are solved so the loop closes.
# Corners: (radius m, angle degrees, +1 right / -1 left). Total turning is 360 degrees.
_LAYOUT = (
    ("straight", "a"),
    ("corner", 22.0, 150.0, 1),     # Turn 1: hairpin after the main straight
    ("straight", "b"),
    ("corner", 90.0, 70.0, -1),     # Turn 2: medium left
    ("straight", 150.0),
    ("corner", 140.0, 95.0, 1),     # Turn 3: fast right
    ("straight", 320.0),
    ("corner", 38.0, 115.0, 1),     # Turn 4: slow right
    ("straight", 170.0),
    ("corner", 60.0, 65.0, -1),     # Turn 5: left
    ("straight", 130.0),
    ("corner", 110.0, 135.0, 1),    # Turn 6: long sweeper onto the main straight
    ("straight", 200.0),            # run to the timing line
)
_CORNERS = sum(1 for item in _LAYOUT if item[0] == "corner")
_EXIT_ZONE_M = 120


@dataclass(frozen=True)
class _Track:
    length: int                      # integer metres, as the Session packet carries it
    x: tuple[float, ...]             # per metre of lap distance, 0..length inclusive
    z: tuple[float, ...]
    heading: tuple[float, ...]
    curvature: tuple[float, ...]     # signed 1/m, smoothed (right positive)
    next_corner: tuple[int, ...]     # corner approached (braking zone owner)
    last_corner: tuple[int, ...]     # corner just left (exit/acceleration owner)
    corner_limit: tuple[float, ...]  # base grip-limited speed, m/s
    exit_zone: tuple[bool, ...]      # within the first metres after a corner (throttle reapplication)
    sector2: float
    sector3: float


def _solve_straights() -> tuple[float, float]:
    """Lengths of the two free straights that close the loop exactly."""
    heading, x, z, directions = 0.0, 0.0, 0.0, {}
    for item in _LAYOUT:
        if item[0] == "straight":
            if isinstance(item[1], str):
                directions[item[1]] = (math.cos(heading), math.sin(heading))
            else:
                x += item[1] * math.cos(heading)
                z += item[1] * math.sin(heading)
        else:
            radius, angle, side = item[1], math.radians(item[2]), item[3]
            # Chord of the arc.
            chord = 2 * radius * math.sin(angle / 2)
            middle = heading + side * angle / 2
            x += chord * math.cos(middle)
            z += chord * math.sin(middle)
            heading += side * angle
    (ax, az), (bx, bz) = directions["a"], directions["b"]
    determinant = ax * bz - az * bx
    a = (-x * bz + z * bx) / determinant
    b = (-ax * z + az * x) / determinant
    if a < 100 or b < 100:  # pragma: no cover - guards the fixed layout above
        raise RuntimeError("demo circuit layout does not close")
    return a, b


def _corner_speed(radius: float) -> float:
    # Grip grows with speed (downforce): v^2 = 1.6 g R / (1 - k g R).
    k = 0.0003
    return min(_V_MAX, math.sqrt(1.6 * _G * radius / max(0.05, 1 - k * _G * radius)))


def _build_track() -> _Track:
    a, b = _solve_straights()
    pieces = []  # (start s, length, curvature, corner index or None, radius, x, z, heading)
    heading, x, z, travelled, corner = 0.0, 0.0, 0.0, 0.0, -1
    for item in _LAYOUT:
        if item[0] == "straight":
            length = a if item[1] == "a" else b if item[1] == "b" else item[1]
            pieces.append((travelled, length, 0.0, None, 0.0, x, z, heading))
            x += length * math.cos(heading)
            z += length * math.sin(heading)
        else:
            corner += 1
            radius, angle, side = item[1], math.radians(item[2]), item[3]
            length, kappa = radius * angle, side / radius
            pieces.append((travelled, length, kappa, corner, radius, x, z, heading))
            x += (math.sin(heading + side * angle) - math.sin(heading)) / kappa
            z += (math.cos(heading) - math.cos(heading + side * angle)) / kappa
            heading += side * angle
        travelled += length
    length = int(round(travelled))
    scale = travelled / length
    xs, zs, headings, curvatures, owners, radii = [], [], [], [], [], []
    index = 0
    for metre in range(length + 1):
        s = metre * scale
        while index < len(pieces) - 1 and s >= pieces[index + 1][0]:
            index += 1
        start, _piece_length, kappa, owner, radius, x0, z0, h0 = pieces[index]
        local = s - start
        if kappa == 0:
            x, z, heading = x0 + local * math.cos(h0), z0 + local * math.sin(h0), h0
        else:
            heading = h0 + local * kappa
            x = x0 + (math.sin(heading) - math.sin(h0)) / kappa
            z = z0 + (math.cos(h0) - math.cos(heading)) / kappa
        xs.append(x)
        zs.append(z)
        headings.append(heading)
        curvatures.append(kappa)
        owners.append(owner)
        radii.append(radius)
    # Smooth curvature over +-12 m so steering builds up instead of stepping.
    window = 12
    smoothed = tuple(
        sum(curvatures[(index + offset) % length] for offset in range(-window, window + 1)) / (2 * window + 1)
        for index in range(length + 1)
    )
    next_corner, upcoming = [], 0
    for index in range(length, -1, -1):
        if owners[index] is not None:
            upcoming = owners[index]
        next_corner.append(upcoming)
    next_corner.reverse()
    last_corner, previous = [], _CORNERS - 1
    for index in range(length + 1):
        if owners[index] is not None:
            previous = owners[index]
        last_corner.append(previous)
    limits = tuple(_corner_speed(radius) if radius else _V_MAX for radius in radii)
    # The timing line is 200 m after the last corner, outside its exit zone.
    exit_zone, since = [], _EXIT_ZONE_M + 1
    for index in range(length + 1):
        since = 0 if owners[index] is not None else since + 1
        exit_zone.append(0 < since <= _EXIT_ZONE_M)
    return _Track(length, tuple(xs), tuple(zs), tuple(headings), smoothed, tuple(next_corner),
                  tuple(last_corner), limits, tuple(exit_zone),
                  sector2=round(length * 0.36, 1), sector3=round(length * 0.70, 1))


# -- per-lap driving --------------------------------------------------------------

@dataclass(frozen=True)
class DemoLap:
    lap_number: int
    lap_time_ms: int
    sector_times_ms: tuple[int, int, int]
    valid: bool
    note: str


@dataclass(frozen=True)
class _LapPlan:
    corner_speed: tuple[float, ...]   # factor on grip-limited corner speed
    braking: tuple[float, ...]        # factor on braking deceleration (lower brakes earlier)
    exit: tuple[float, ...]           # factor on acceleration after the corner
    line_offset: float                # metres of lateral line difference
    valid: bool
    note: str


def _plans(rng: random.Random) -> tuple[_LapPlan, ...]:
    """Five timed laps: lap 3 is cleanly fastest; each other lap loses time at named corners.

    Corners are numbered from 0 (Turn 1). Outside its mistakes a lap differs from
    the fastest only by a seed-dependent jitter of at most 0.2 percent.
    """
    def factors(overrides=None):
        values = [1.0 - rng.uniform(0, 0.002) for _ in range(_CORNERS)]
        for corner, value in (overrides or {}).items():
            values[corner] = value
        return tuple(values)

    clean = tuple(1.0 for _ in range(_CORNERS))
    return (
        _LapPlan(factors({2: 0.95}), factors({0: 0.72}), factors(), 0.6, True,
                 "Brakes early for Turn 1 and is slower through Turn 3"),
        _LapPlan(factors({3: 0.9}), factors(), factors({5: 0.7}), -0.4, True,
                 "Slow through Turn 4 and late on the throttle out of Turn 6"),
        _LapPlan(clean, clean, clean, 0.0, True, "Fastest lap"),
        _LapPlan(factors({3: 1.04}), factors(), factors(), 0.9, False,
                 "Cuts Turn 4: the game marks the lap invalid (track limits)"),
        _LapPlan(factors(), factors({3: 0.8}), factors({1: 0.65, 4: 0.7}), -0.7, True,
                 "Late on the throttle out of Turns 2 and 5, early braking for Turn 4"),
    )


def _accel(speed: float) -> float:
    return max(0.6, 12.0 * (1 - (speed / 92.0) ** 2))


def _decel(speed: float) -> float:
    return _G * (1.9 + 0.00042 * speed * speed)


@dataclass(frozen=True)
class _LapProfile:
    speed: tuple[float, ...]      # m/s per metre
    elapsed_ms: tuple[float, ...]  # per metre, finishing exactly at the official time
    throttle: tuple[float, ...]
    brake: tuple[float, ...]
    lap_time_ms: int
    sectors_ms: tuple[int, int, int]


def _profile(track: _Track, plan: _LapPlan, entry_speed: float | None) -> _LapProfile:
    n = track.length + 1
    limit = [min(_V_MAX, track.corner_limit[i] * plan.corner_speed[track.next_corner[i]])
             if track.corner_limit[i] < _V_MAX else _V_MAX for i in range(n)]
    start = entry_speed
    for _ in range(3):  # periodic: the line speed follows the previous lap's exit
        backward = limit[:]
        for i in range(n - 2, -1, -1):
            braking = _decel(backward[i + 1]) * plan.braking[track.next_corner[i]]
            backward[i] = min(backward[i], math.sqrt(backward[i + 1] ** 2 + 2 * braking))
        speed = backward[:]
        speed[0] = min(speed[0], start if start is not None else speed[0])
        for i in range(1, n):
            gain = _accel(speed[i - 1]) * (plan.exit[track.last_corner[i]] if track.exit_zone[i] else 1.0)
            speed[i] = min(backward[i], math.sqrt(speed[i - 1] ** 2 + 2 * gain))
        if entry_speed is not None:
            break
        start = speed[-1]
    elapsed = [0.0]
    for i in range(1, n):
        elapsed.append(elapsed[-1] + 2 / (speed[i - 1] + speed[i]))
    lap_time_ms = int(round(elapsed[-1] * 1000))
    scale = lap_time_ms / (elapsed[-1] * 1000)
    elapsed_ms = tuple(value * 1000 * scale for value in elapsed)
    s1 = int(round(elapsed_ms[int(track.sector2)]))
    s2 = int(round(elapsed_ms[int(track.sector3)])) - s1
    throttle, brake = [], []
    for i in range(n):
        following = speed[min(i + 1, n - 1)]
        if following < speed[i] - 1e-6:
            zone = plan.braking[track.next_corner[i]]
            # Trail off as the car approaches its corner speed.
            remaining = (speed[i] - _limit_after(limit, i)) / max(1.0, speed[i])
            brake.append(round(min(1.0, zone * (0.35 + 0.65 * min(1.0, remaining * 4))), 4))
            throttle.append(0.0)
        elif following > speed[i] + 1e-6 or speed[i] >= _V_MAX - 1e-6:
            brake.append(0.0)
            throttle.append(round(plan.exit[track.last_corner[i]] if track.exit_zone[i] else 1.0, 4))
        else:
            brake.append(0.0)
            throttle.append(round(0.3 + 0.35 * speed[i] / _V_MAX, 4))
    return _LapProfile(tuple(speed), elapsed_ms, tuple(throttle), tuple(brake), lap_time_ms,
                       (s1, s2, lap_time_ms - s1 - s2))


def _limit_after(limit, index):
    """Lowest speed limit in the next 150 m (the corner the car is braking for)."""
    return min(limit[index:index + 150])


# -- packet writing ---------------------------------------------------------------

_GEARS_KPH = (0, 95, 130, 165, 200, 235, 265, 292)


def _gear(kph: float) -> int:
    return max(1, sum(1 for threshold in _GEARS_KPH if kph >= threshold))


def _rpm(kph: float, gear: int) -> int:
    low = _GEARS_KPH[gear - 1]
    high = _GEARS_KPH[gear] if gear < len(_GEARS_KPH) else 330
    return int(round(10_500 + 2_000 * min(1.0, max(0.0, (kph - low) / (high - low)))))


def _header(packet, packet_id: int, session_uid: int, frame: int, session_time: float) -> None:
    header = packet.header
    header.packet_format = 2025
    header.game_year = 25
    header.game_major_version = 1
    header.game_minor_version = 0
    header.packet_version = 1
    header.packet_id = packet_id
    header.session_uid = session_uid
    header.session_time = session_time
    header.frame_identifier = frame
    header.overall_frame_identifier = frame
    header.player_car_index = 0
    header.secondary_player_car_index = 255


@dataclass(frozen=True)
class DemoCapture:
    path: Path
    seed: int
    size_bytes: int
    records: int
    track_length_m: int
    laps: tuple[DemoLap, ...]
    fastest_lap: int
    label: str = DEMO_LABEL
    track_label: str = DEMO_TRACK_LABEL
    driver_label: str = DEMO_DRIVER_LABEL


def _check_seed(seed) -> int:
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("demo seed must be an integer from 0 to 4294967295")
    return seed


def write_demo_capture(path: str | Path, *, seed: int = DEFAULT_SEED) -> DemoCapture:
    """Write a new synthetic Time Trial capture; the same seed gives the same bytes.

    The file is created exclusively (never overwritten). Laps 1-5 are timed
    flying laps (lap 4 officially invalid), preceded by a short run-up and
    followed by the start of an unfinished lap 6.
    """
    seed = _check_seed(seed)
    rng = random.Random(seed)
    track = _build_track()
    plans = _plans(rng)
    session_uid = DEMO_SESSION_UID_BASE | seed

    profiles, entry = [], None
    for plan in plans:
        profile = _profile(track, plan, entry)
        profiles.append(profile)
        entry = profile.speed[-1]
    cool_down = _LapPlan(*(tuple(0.85 for _ in range(_CORNERS)),) * 3, 0.0, False, "")
    in_lap = _profile(track, cool_down, entry)

    laps = tuple(DemoLap(number, profile.lap_time_ms, profile.sectors_ms, plan.valid, plan.note)
                 for number, (plan, profile) in enumerate(zip(plans, profiles), 1))
    fastest = min((lap for lap in laps if lap.valid), key=lambda lap: lap.lap_time_ms).lap_number

    starts = [_RUN_UP_MS]
    for profile in profiles:
        starts.append(starts[-1] + profile.lap_time_ms)
    end_ms = starts[-1] + _IN_LAP_MS
    run_up_speed = profiles[0].speed[0]
    invalid_from = {number: track.length * 0.6 for number, plan in enumerate(plans, 1) if not plan.valid}

    motion, motion_ex = PacketMotionData(), PacketMotionExData()
    lap_packet, telemetry = PacketLapData(), PacketCarTelemetryData()
    session = PacketSessionData()
    session.session_type = 18      # Time Trial
    session.game_mode = 5
    session.weather = 0
    session.track_temperature = 31
    session.air_temperature = 23
    session.track_length = track.length
    session.track_id = DEMO_TRACK_ID
    session.total_laps = 1
    session.sector2_lap_distance_start = track.sector2
    session.sector3_lap_distance_start = track.sector3

    path = Path(path)
    records = 0
    history_sent = 0
    frames = end_ms // _FRAME_MS + 1
    with CaptureWriter(path, sync_interval=3600.0, created_unix_ns=DEMO_CREATED_UNIX_NS) as writer:
        def send(packet, frame_ms):
            nonlocal records
            writer.write_datagram(packet.pack(), DEMO_SENDER,
                                  captured_unix_ns=DEMO_CREATED_UNIX_NS + frame_ms * 1_000_000)
            records += 1

        def history(frame, session_time, frame_ms, completed):
            packet = PacketSessionHistoryData()
            _header(packet, 11, session_uid, frame, session_time)
            packet.car_idx = 0
            packet.num_laps = min(completed + 1, len(laps) + 1)
            packet.best_lap_time_lap_num = min((lap for lap in laps[:completed] if lap.valid),
                                               key=lambda lap: lap.lap_time_ms, default=laps[0]).lap_number \
                if completed else 0
            for lap, entry_row in zip(laps[:completed], packet.lap_history_data):
                entry_row.lap_time_in_ms = lap.lap_time_ms
                entry_row.sector1_time_ms_part = lap.sector_times_ms[0]
                entry_row.sector2_time_ms_part = lap.sector_times_ms[1]
                entry_row.sector3_time_ms_part = lap.sector_times_ms[2]
                entry_row.lap_valid_bit_flags = 0x0F if lap.valid else 0x0A
            send(packet, frame_ms)

        total_before = 0.0
        for frame in range(frames):
            frame_ms = frame * _FRAME_MS
            session_time = 5.0 + frame_ms / 1000
            lap_index = bisect_right(starts, frame_ms) - 1
            if lap_index < 0:
                number, status = 1, 3          # out-lap run-up to the line
                distance = -run_up_speed * (starts[0] - frame_ms) / 1000
                speed, throttle, brake = run_up_speed, 1.0, 0.0
                offset, local_ms, position = 0.0, 0, 0.0
            else:
                if lap_index < len(profiles):
                    profile, plan, status = profiles[lap_index], plans[lap_index], 1
                else:
                    profile, plan, status = in_lap, cool_down, 2
                number = lap_index + 1
                local_ms = frame_ms - starts[lap_index]
                elapsed = profile.elapsed_ms
                metre = min(bisect_right(elapsed, local_ms) - 1, track.length - 1)
                ratio = (local_ms - elapsed[metre]) / (elapsed[metre + 1] - elapsed[metre])
                distance = metre + ratio
                speed = profile.speed[metre] + ratio * (profile.speed[metre + 1] - profile.speed[metre])
                throttle, brake = profile.throttle[metre], profile.brake[metre]
                offset = plan.line_offset
                position = distance
            if frame % 10 == 0:
                _header(session, 1, session_uid, frame, session_time)
                send(session, frame_ms)
            if lap_index >= 1 and history_sent < lap_index:
                history_sent = lap_index
                history(frame, session_time, frame_ms, min(lap_index, len(laps)))

            metre = int(min(max(position, 0.0), track.length - 1))
            heading = track.heading[metre]
            kappa = track.curvature[metre]
            # Smoothly vary the line by a lap-specific lateral offset through corners.
            lateral = offset * min(1.0, abs(kappa) * 40)
            cos_h, sin_h = math.cos(heading), math.sin(heading)
            x = track.x[metre] + (position - metre) * cos_h - sin_h * lateral
            z = track.z[metre] + (position - metre) * sin_h + cos_h * lateral
            if lap_index < 0:
                x, z = track.x[0] + distance * cos_h, track.z[0] + distance * sin_h
            kph = speed * 3.6
            gear = _gear(kph)
            steer = max(-1.0, min(1.0, kappa * 18.0))
            noise = rng.uniform(-0.004, 0.004)

            _header(motion, 0, session_uid, frame, session_time)
            car = motion.car_motion_data[0]
            car.world_position_x, car.world_position_y, car.world_position_z = x, 0.0, z
            car.world_velocity_x, car.world_velocity_y, car.world_velocity_z = speed * cos_h, 0.0, speed * sin_h
            car.world_forward_dir_x = int(round(cos_h * 32767))
            car.world_forward_dir_y = 0
            car.world_forward_dir_z = int(round(sin_h * 32767))
            car.world_right_dir_x = int(round(-sin_h * 32767))
            car.world_right_dir_y = 0
            car.world_right_dir_z = int(round(cos_h * 32767))
            car.g_force_lateral = speed * speed * kappa / _G
            car.g_force_longitudinal = (throttle * _accel(speed) - brake * _decel(speed)) / _G
            car.g_force_vertical = 1.0
            car.yaw = heading
            send(motion, frame_ms)

            _header(lap_packet, 2, session_uid, frame, session_time)
            lap = lap_packet.lap_data[0]
            completed = max(0, min(lap_index, len(laps)))
            lap.last_lap_time_in_ms = laps[completed - 1].lap_time_ms if completed else 0
            lap.current_lap_time_in_ms = int(local_ms)
            lap.lap_distance = distance
            lap.total_distance = total_before + distance if lap_index >= 0 else distance
            lap.car_position = 1
            lap.current_lap_num = number
            lap.sector = 0 if distance < track.sector2 else 1 if distance < track.sector3 else 2
            lap.current_lap_invalid = int(number in invalid_from and distance >= invalid_from[number])
            lap.driver_status = status
            lap.result_status = 2
            lap.grid_position = 1
            send(lap_packet, frame_ms)

            _header(telemetry, 6, session_uid, frame, session_time)
            values = telemetry.car_telemetry_data[0]
            values.speed = int(round(kph))
            values.throttle = max(0.0, min(1.0, throttle + (noise if 0 < throttle < 1 else 0.0)))
            values.brake = brake
            values.steer = steer
            values.clutch = 0
            values.gear = gear
            values.engine_rpm = _rpm(kph, gear)
            values.drs = 0
            send(telemetry, frame_ms)

            _header(motion_ex, 13, session_uid, frame, session_time)
            motion_ex.front_wheels_angle = steer * 0.3
            motion_ex.local_velocity_z = speed
            for wheel in range(4):
                motion_ex.wheel_speed[wheel] = speed
            send(motion_ex, frame_ms)

            if lap_index >= 0:
                following = bisect_right(starts, frame_ms + _FRAME_MS) - 1
                if following != lap_index:
                    total_before += track.length
        history(frames - 1, 5.0 + (frames - 1) * _FRAME_MS / 1000, (frames - 1) * _FRAME_MS, len(laps))
    return DemoCapture(path, seed, path.stat().st_size, records, track.length, laps, fastest)


# -- managed demo roots -----------------------------------------------------------

@dataclass(frozen=True)
class DemoRoots:
    data_root: Path
    root: Path
    captures: Path
    analysis: Path
    library_database: Path
    operation_lock: Path

    @property
    def capture(self) -> Path:
        return self.captures / DEMO_CAPTURE_BASENAME


def demo_roots(data_root: str | Path) -> DemoRoots:
    """The fixed demo locations under a data root (nothing is created)."""
    data = Path(data_root).absolute()
    root = data / DEMO_DIRECTORY
    return DemoRoots(data, root, root / "captures", root / "analysis", root / "library" / "telemetry.sqlite3",
                     data / "app" / "operation.lock")


def _real_directory(path: Path, *, create: bool) -> None:
    safe_path(path)
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
        safe_path(path)
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise DemoError("The demo data folder is not usable.", 503)


def _ensure_roots(roots: DemoRoots) -> None:
    for path in (roots.root, roots.captures, roots.analysis, roots.library_database.parent):
        _real_directory(path, create=True)


def _check_lease(lease: FileLease, roots: DemoRoots) -> None:
    """A caller-held lease must be the app's operation lease for this data root."""
    try:
        held = os.fstat(lease.fd)
        current = os.stat(roots.operation_lock, follow_symlinks=False)
    except (AttributeError, OSError, TypeError) as error:
        raise DemoError("The demo needs the app's operation lease.", 409) from error
    if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
        raise DemoError("The demo needs the app's operation lease.", 409)


def _acquire(roots: DemoRoots, lease: FileLease | None) -> FileLease | None:
    """Return a lease this call owns (to close), or None when the caller holds it."""
    _real_directory(roots.data_root, create=False)
    if lease is not None:
        _check_lease(lease, roots)
        return None
    _real_directory(roots.operation_lock.parent, create=True)
    try:
        return FileLease(roots.operation_lock)
    except AppError as error:
        if error.status == 409:
            raise DemoError(BUSY, 409) from error
        raise


def _remove_tree(path: Path) -> None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


# -- the pipeline -----------------------------------------------------------------

@dataclass(frozen=True)
class DemoResult:
    roots: DemoRoots
    capture: DemoCapture
    capture_sha256: str
    bundle_id: str
    bundle_path: Path
    reference_lap: int
    comparison_laps: tuple[int, ...]
    eligible_laps: tuple[int, ...]
    capture_reused: bool
    bundle_reused: bool
    imported: bool
    elapsed_seconds: float
    label: str = DEMO_LABEL


def _bundle_ids(database: Path) -> set[str]:
    """The bundle IDs in the demo index; raises sqlite3.DatabaseError/LibraryError when it is damaged."""
    from f1_telemetry.library import open_database

    if not database.exists():
        return set()
    with closing(open_database(database)) as connection:
        return {row[0] for row in connection.execute("SELECT bundle_id FROM bundles")}


def build_demo(
    data_root: str | Path,
    *,
    seed: int = DEFAULT_SEED,
    lease: FileLease | None = None,
    stop: Event | None = None,
    on_stage: Callable[[str], None] | None = None,
    begin_publishing: Callable[[], bool] | None = None,
    reference_lap: int | None = None,
    comparison_laps: tuple[int, ...] | list[int] | None = None,
) -> DemoResult:
    """Generate the demo capture and publish its analysis in the demo roots only.

    Holds the app-wide operation lease for the whole run: the caller's (it must
    be this data root's lease) or one acquired here, non-blocking, raising a
    409 ``DemoError`` when another operation holds it. Running it again with the
    same seed reuses the identical capture, bundle and index entry; the demo
    index always holds exactly the current demo result. A set ``stop`` event
    before publication cancels with nothing changed; ``begin_publishing``
    (e.g. ``RecordingRuntime.begin_finishing``) is the single point after which
    cancellation is refused, and returning False there cancels instead.
    ``reference_lap`` with ``comparison_laps`` (both or neither) choose the laps,
    exactly like a chosen selection in browser analysis; the default is the
    engine's (fastest valid reference, every other valid lap). The engine
    validates the laps; a rejected choice raises a 422 ``DemoError``.
    """
    from f1_telemetry.analysis_output import write_analysis_bundle
    from f1_telemetry.bundle import verify_bundle
    from f1_telemetry.capture_inventory import inspect_capture
    from f1_telemetry.lap_analysis import analyze_capture
    from f1_telemetry.library import LibraryError, import_bundles, init_library

    seed = _check_seed(seed)
    if (reference_lap is None) != (comparison_laps is None):
        raise DemoError("Choose both the reference lap and the laps to compare.", 400)
    selection = {} if reference_lap is None else dict(reference_lap=reference_lap,
                                                       comparison_laps=tuple(comparison_laps))
    started = time.monotonic()
    roots = demo_roots(data_root)
    owned = _acquire(roots, lease)
    stage = on_stage or (lambda _text: None)

    def check_stop():
        if stop is not None and stop.is_set():
            raise DemoError(CANCELLED, 409)

    try:
        _ensure_roots(roots)
        for entry in os.scandir(roots.root):
            if entry.name.startswith(".staging-"):
                _remove_tree(Path(entry.path))
        staging = roots.root / f".staging-{uuid.uuid4().hex}"
        _real_directory(staging, create=True)
        try:
            stage("Generating synthetic demo data")
            check_stop()
            capture = write_demo_capture(staging / DEMO_CAPTURE_BASENAME, seed=seed)

            stage("Checking the demo recording")
            check_stop()
            inspection = inspect_capture(staging, DEMO_CAPTURE_BASENAME, stop_event=stop)
            check_stop()
            if inspection.status != "verified" or inspection.support != "time_trial":
                raise DemoError("The generated demo recording did not verify.", 500)

            stage("Analysing laps")
            try:
                result = analyze_capture(capture.path, motion="auto", session_policy="time-trial", **selection)
            except ValueError as error:
                if selection:
                    raise DemoError(f"Those demo laps can't be analysed: {error}", 422) from error
                raise
            check_stop()
            stage("Writing results")
            write_analysis_bundle(result, staging / "bundle")
            bundle = verify_bundle(staging / "bundle")
            check_stop()

            # Publication: past this point the run completes.
            if begin_publishing is not None:
                if not begin_publishing():
                    raise DemoError(CANCELLED, 409)
            else:
                stage(FINISHING_STAGE)
            final_capture = roots.capture
            capture_reused = False
            if os.path.lexists(final_capture):
                from f1_telemetry.capture_format import digest_capture

                capture_reused = digest_capture(final_capture).hexdigest() == inspection.source_sha256
            if not capture_reused:
                os.replace(capture.path, final_capture)
            capture = DemoCapture(final_capture, *(getattr(capture, field) for field in
                                                   ("seed", "size_bytes", "records", "track_length_m",
                                                    "laps", "fastest_lap")))

            target = roots.analysis / bundle.bundle_id
            bundle_reused = False
            if os.path.lexists(target):
                try:
                    bundle_reused = verify_bundle(target).bundle_id == bundle.bundle_id
                except (OSError, ValueError):
                    bundle_reused = False
                if not bundle_reused:
                    _remove_tree(target)  # a damaged demo copy: demo data is regenerable
            if not bundle_reused:
                os.rename(staging / "bundle", target)

            # The demo index holds exactly the current demo result.
            stale = [Path(entry.path) for entry in os.scandir(roots.analysis) if entry.name != bundle.bundle_id]
            try:
                indexed = _bundle_ids(roots.library_database)
            except (sqlite3.DatabaseError, LibraryError):
                indexed = None  # a damaged demo index: demo data is regenerable, so rebuild it
            if stale or indexed is None or indexed - {bundle.bundle_id}:
                # The index goes first, so a reader sees "no demo" rather than a link to a
                # removed result while the old folders are deleted.
                for suffix in ("", "-wal", "-shm", "-journal"):
                    _remove_tree(Path(f"{roots.library_database}{suffix}"))
                for path in stale:
                    _remove_tree(path)
            init_library(roots.library_database)
            imported, _skipped = import_bundles(roots.library_database, [target])
        finally:
            _remove_tree(staging)
        return DemoResult(
            roots, capture, inspection.source_sha256, bundle.bundle_id, target,
            result.reference_lap, tuple(comparison.comparison_lap for comparison in result.comparisons),
            tuple(trace.lap_number for trace in result.session.laps),
            capture_reused, bundle_reused, bool(imported), round(time.monotonic() - started, 2),
        )
    except (OSError, sqlite3.Error) as error:
        raise DemoError("The demo could not be prepared: local storage could not be written.", 503) from error
    except ValueError as error:
        raise DemoError("The demo could not be analysed or saved.", 500) from error
    finally:
        if owned is not None:
            owned.close()


def reset_demo(data_root: str | Path, *, lease: FileLease | None = None) -> bool:
    """Remove the demo roots only. Returns whether anything was removed."""
    roots = demo_roots(data_root)
    owned = _acquire(roots, lease)
    try:
        try:
            info = os.stat(roots.root, follow_symlinks=False)
        except FileNotFoundError:
            return False
        safe_path(roots.root)
        if not stat.S_ISDIR(info.st_mode) or roots.root.resolve() != roots.root \
                or roots.root.parent != roots.data_root:
            raise DemoError("The demo data folder is not usable.", 503)
        shutil.rmtree(roots.root)
        return True
    except OSError as error:
        raise DemoError("The demo could not be removed: local storage could not be written.", 503) from error
    finally:
        if owned is not None:
            owned.close()


# -- app adapter ------------------------------------------------------------------

def _summary(result: DemoResult) -> dict:
    return dict(bundle_id=result.bundle_id, reference_lap=result.reference_lap,
                comparison_laps=list(result.comparison_laps), eligible_laps=list(result.eligible_laps),
                label=result.label, seed=result.capture.seed)


class DemoJobs:
    """Run the demo build or reset as the app's single background operation.

    A route calls ``start(request_id)`` / ``reset(request_id)`` and polls
    ``runtime.status(job_id)``. No path, file or seed comes from HTTP.
    """

    def __init__(self, runtime, *, seed: int = DEFAULT_SEED):
        self.runtime = runtime
        self.seed = _check_seed(seed)

    def start(self, request_id, selection=None):
        """Build the demo; ``selection`` is ``(reference_lap, comparison_laps)`` already validated, or None."""
        reference, comparisons = selection if selection is not None else (None, None)
        fields = dict(state="preparing", stage="Starting", basename=DEMO_CAPTURE_BASENAME,
                      message="Preparing the synthetic demo. You can leave this page; it keeps running.",
                      label=DEMO_LABEL, outcome=None, reference_lap=reference,
                      comparison_laps=list(comparisons) if comparisons is not None else None)
        return self.runtime.start_background(KIND_BUILD, request_id, None, fields, self._build, with_lease=True)

    def reset(self, request_id):
        fields = dict(state="removing", stage="Removing demo data", basename=DEMO_CAPTURE_BASENAME,
                      message="Removing the synthetic demo data.", label=DEMO_LABEL, outcome=None)
        return self.runtime.start_background(KIND_RESET, request_id, None, fields, self._reset, with_lease=True)

    def _build(self, job, stop, update, lease):
        try:
            self.runtime._check_directories()
            result = build_demo(
                self.runtime.root, seed=self.seed, lease=lease, stop=stop,
                on_stage=lambda text: update(stage=text),
                reference_lap=job.get("reference_lap"), comparison_laps=job.get("comparison_laps"),
                begin_publishing=lambda: self.runtime.begin_finishing(job, stop, stage=FINISHING_STAGE))
        except DemoError as error:
            state = "cancelled" if str(error) == CANCELLED else "failed"
            return state, str(error), None
        except AppError as error:
            return "failed", str(error), None
        update(outcome=_summary(result))
        return "completed", "Synthetic demo ready.", None

    def _reset(self, job, stop, update, lease):
        try:
            self.runtime._check_directories()
            removed = reset_demo(self.runtime.root, lease=lease)
        except AppError as error:
            return "failed", str(error), None
        update(outcome=dict(removed=removed))
        return "completed", "Synthetic demo data removed." if removed else "There was no demo data to remove.", None


# -- command line -----------------------------------------------------------------

def main(argv=None) -> int:
    """``python -m f1_telemetry.demo build|reset [--data-dir DIR] [--seed N]``."""
    import argparse

    parser = argparse.ArgumentParser(description="Build or remove the synthetic offline demo (not real telemetry).")
    parser.add_argument("action", choices=("build", "reset"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"),
                        help="app data root; the demo uses only its demo/ folder (default: data)")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    try:
        if args.action == "reset":
            print("Removed the demo data." if reset_demo(args.data_dir) else "There was no demo data to remove.")
            return 0
        result = build_demo(args.data_dir, seed=args.seed)
    except (AppError, ValueError) as error:
        print(f"error: {error}")
        return 1
    print(f"{DEMO_LABEL}\nBundle {result.bundle_id} in {result.bundle_path.parent} "
          f"(reference lap {result.reference_lap}, {result.elapsed_seconds:.2f} s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
