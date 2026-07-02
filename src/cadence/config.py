"""Configuration loading and saving (TOML).

The config is the single source of truth for user preferences: schedule,
heights, warning behavior, safety limits, working hours, and the discovered
BLE device. Defaults match the project handoff so the app runs before the
user has written a config file.
"""

from __future__ import annotations

import dataclasses
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomli_w

from . import paths


@dataclass
class Schedule:
    sit_minutes: float = 45.0
    stand_minutes: float = 15.0
    warning_seconds: float = 15.0
    enabled: bool = True


@dataclass
class Heights:
    sit_inches: float = 26.8
    stand_inches: float = 44.9


@dataclass
class Warning:
    enabled: bool = True
    # "tap" = small physical nudge, "notify" = desktop notification + sound,
    # "both" = notify then tap. Default to the safest option.
    mode: str = "notify"
    # One up-and-back nudge reads clearly as a warning; two felt excessive.
    tap_count: int = 1
    # Live-tested 2026-06-09: 0.2in (5mm) is swallowed by the controller's
    # goto deadband; 0.3in (8mm) reliably produces a visible nudge.
    tap_delta_inches: float = 0.3
    tap_pause_ms: int = 1200
    sound: bool = True


@dataclass
class Safety:
    min_height_inches: float = 22.0
    max_height_inches: float = 50.0
    require_manual_enable_on_start: bool = True
    do_not_move_if_user_recently_moved_desk: bool = True
    recent_manual_move_grace_seconds: float = 300.0
    # If the desk height cannot be read, refuse absolute moves entirely.
    refuse_move_without_height: bool = True
    # After this many consecutive collisions, pause automation entirely and
    # notify, instead of retrying into the obstruction every snooze cycle.
    collision_pause_threshold: int = 3


# Ordered to match datetime.weekday() (0 = Monday).
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass
class WorkingHours:
    enabled: bool = False
    days: list[str] = field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"])
    start: str = "09:00"
    end: str = "18:00"


@dataclass
class QuietHours:
    """A nightly window in which the desk never moves.

    Distinct from working_hours: that gates the schedule to a positive window
    (and is off by default); this carves out a quiet block that holds even when
    the schedule otherwise runs around the clock. The window normally wraps
    midnight (start > end), which within_quiet_hours handles. When it ends, the
    daemon eases in — re-deriving posture and restarting the phase — rather than
    firing an overnight-overdue transition the instant it lifts.
    """

    enabled: bool = False
    start: str = "22:00"
    end: str = "07:00"


@dataclass
class Behavior:
    snooze_minutes: float = 15.0
    reset_timer_on_manual_move: bool = True


@dataclass
class Presence:
    """Skip transitions when nobody is at the computer.

    Uses HID idle time (last physical input), which keep-awake apps like
    Caffeine do not affect — see presence.py.
    """

    enabled: bool = True
    idle_threshold_minutes: float = 10.0
    # Restart the current phase when the user returns, so coming back after
    # hours away doesn't trigger an immediate overdue transition.
    reset_timer_on_return: bool = True
    # A due transition fires only if the user touched the keyboard/mouse this
    # recently. Otherwise it holds and fires shortly after they're back, so
    # the desk never moves for an empty room during a short break that the
    # longer idle threshold wouldn't catch.
    active_threshold_minutes: float = 2.0


@dataclass
class Calibration:
    """Maps raw device height units to inches.

    The desk display was historically miscalibrated by ~2 inches, so we never
    trust either the display or a hardcoded conversion. The relationship is
    assumed linear:  inches = raw / raw_units_per_inch + offset_inches.

    CONFIRMED on the Apex Pro (live probe 2026-06-09): firmware reports height
    in 0.1 inch units (raw 448 = 44.8in, raw 269 = 26.9in, matching display).
    Use `cadence calibrate` with a tape measure if the display itself drifts.
    """

    raw_units_per_inch: float = 10.0  # 0.1 inch units (confirmed live)
    offset_inches: float = 0.0


@dataclass
class Device:
    """Discovered BLE device metadata (filled in by `cadence scan`)."""

    address: str | None = None
    name: str | None = None
    service_uuid: str | None = None
    command_char_uuid: str | None = None
    notify_char_uuid: str | None = None
    # Set by `cadence setup` after the supervised bring-up checks pass.
    # Absolute moves and the daemon require it; scan resets it when it saves
    # a different desk.
    verified: bool = False


@dataclass
class Config:
    schedule: Schedule = field(default_factory=Schedule)
    heights: Heights = field(default_factory=Heights)
    warning: Warning = field(default_factory=Warning)
    safety: Safety = field(default_factory=Safety)
    working_hours: WorkingHours = field(default_factory=WorkingHours)
    quiet_hours: QuietHours = field(default_factory=QuietHours)
    behavior: Behavior = field(default_factory=Behavior)
    presence: Presence = field(default_factory=Presence)
    calibration: Calibration = field(default_factory=Calibration)
    device: Device = field(default_factory=Device)


# --- Validation ---------------------------------------------------------------

def _hhmm_error(label: str, value: str) -> str | None:
    parts = value.split(":")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return None
    return f"{label} = {value!r} is not a valid HH:MM time"


def validate(cfg: Config) -> list[str]:
    """Config mistakes that would otherwise surface as crashes or silent
    no-ops deep inside the daemon loop. Returns human-readable errors;
    empty means the config is safe to run.

    Only enabled sections are checked — a malformed string in a feature the
    user has switched off shouldn't stop the daemon.
    """
    errors: list[str] = []
    if cfg.working_hours.enabled:
        for label, value in (
            ("working_hours.start", cfg.working_hours.start),
            ("working_hours.end", cfg.working_hours.end),
        ):
            if err := _hhmm_error(label, value):
                errors.append(err)
        for day in cfg.working_hours.days:
            if day.lower() not in DAY_NAMES:
                errors.append(
                    f"working_hours.days contains {day!r} "
                    f"(expected one of {', '.join(DAY_NAMES)})"
                )
    if cfg.quiet_hours.enabled:
        for label, value in (
            ("quiet_hours.start", cfg.quiet_hours.start),
            ("quiet_hours.end", cfg.quiet_hours.end),
        ):
            if err := _hhmm_error(label, value):
                errors.append(err)
    for label, value in (
        ("heights.sit_inches", cfg.heights.sit_inches),
        ("heights.stand_inches", cfg.heights.stand_inches),
    ):
        if not cfg.safety.min_height_inches <= value <= cfg.safety.max_height_inches:
            errors.append(
                f"{label} = {value} is outside the safety bounds "
                f"[{cfg.safety.min_height_inches}, {cfg.safety.max_height_inches}]; "
                "every move would be clamped"
            )
    return errors


# --- (de)serialization -------------------------------------------------------

_SECTION_TYPES: dict[str, type] = {
    "schedule": Schedule,
    "heights": Heights,
    "warning": Warning,
    "safety": Safety,
    "working_hours": WorkingHours,
    "quiet_hours": QuietHours,
    "behavior": Behavior,
    "presence": Presence,
    "calibration": Calibration,
    "device": Device,
}


def _build_section(cls: type, data: dict[str, Any]) -> Any:
    known = {f.name for f in dataclasses.fields(cls)}
    kwargs = {k: v for k, v in data.items() if k in known}
    return cls(**kwargs)


def from_dict(data: dict[str, Any]) -> Config:
    sections: dict[str, Any] = {}
    for key, cls in _SECTION_TYPES.items():
        sections[key] = _build_section(cls, data.get(key, {}) or {})
    return Config(**sections)


def to_dict(cfg: Config) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _SECTION_TYPES:
        section = getattr(cfg, key)
        d = dataclasses.asdict(section)
        # tomli_w cannot serialize None; drop unset device fields.
        out[key] = {k: v for k, v in d.items() if v is not None}
    return out


def load(path: Path | None = None) -> Config:
    """Load config from disk, falling back to defaults for missing values."""
    path = path or paths.config_file()
    if not path.exists():
        return Config()
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    return from_dict(data)


def save(cfg: Config, path: Path | None = None) -> Path:
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        tomli_w.dump(to_dict(cfg), fh)
    return path
