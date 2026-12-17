"""Typed configuration: defaults, loading, validation and persistence.

The configuration lives outside the workspace (``~/.config/screen-timeline``)
because it can hold credentials and the workspace gets zipped and shared.
The file is written with mode 0600.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from .durable import atomic_write_text

CONFIG_VERSION = 1

CAPTURE_METHODS = ("adb", "root", "command")
IMAGE_FORMATS = ("jpg", "webp", "png")
RECYCLE_MODES = ("auto", "never")

_SIZE_PATTERN = re.compile(r"^[1-9][0-9]{1,4}x[1-9][0-9]{1,4}$")
_SERIAL_PATTERN = re.compile(r"^[A-Za-z0-9._:\-\[\]]+$")
SINK_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class ConfigError(ValueError):
    """Raised with every problem found, one per line."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


def config_path() -> Path:
    override = os.environ.get("SCREEN_TIMELINE_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "screen-timeline" / "config.json"


def state_dir() -> Path:
    override = os.environ.get("SCREEN_TIMELINE_STATE_DIR")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "screen-timeline"


@dataclass
class CaptureConfig:
    """How frames are obtained from the device."""

    method: str = "adb"
    adb_serial: str = ""
    command: list[str] = field(default_factory=list)
    size: str = ""
    bit_rate: int = 8_000_000
    segment_seconds: int = 170
    overlap_ms: int = 3000
    flush_gap_ms: int = 60
    show_touches: bool = True
    log_touch_events: bool = True
    # Clean shutdown at this battery percentage while discharging. 0 disables
    # the check. A sudden power loss is already safe, but a clean stop also
    # writes the bundle and starts delivery while there is still time.
    battery_stop_percent: int = 5


@dataclass
class DetectionConfig:
    """What counts as a screen change and what counts as noise.

    Fractions are relative to the analysed screen area, so 0.001 means 0.1 %
    of the pixels outside the ignored regions.
    """

    analysis_width: int = 360
    pixel_threshold: int = 40
    settle_ms: int = 400
    burst_interval_ms: int = 1000
    min_change_settled: float = 0.0002
    min_change_burst: float = 0.0015
    ignore_top: float = 0.045
    ignore_bottom: float = 0.0
    ignore_regions: list[list[float]] = field(default_factory=list)
    revert_window_ms: int = 600_000
    drop_transients: bool = True
    brief_detour_max_ms: int = 1500
    banner_zone: float = 0.25
    banner_max_ms: int = 8000
    tap_effect_ms: int = 1500


@dataclass
class OutputConfig:
    image_format: str = "jpg"
    quality: int = 85
    max_width: int = 0


@dataclass
class StorageConfig:
    """Where bundles are written and when the watchdog reclaims space.

    There is no size or duration cap. ``recycle`` "auto" deletes a local file
    once every enabled destination confirmed it. The free-space floors only
    protect the phone from filling up: below the soft floor in-motion samples
    stop, below the hard floor storing pauses until deliveries free space.
    """

    data_dir: str = "~/workspace/sessions"
    recycle: str = "auto"
    soft_free_fraction: float = 0.08
    soft_free_min_mb: int = 1500
    hard_free_fraction: float = 0.03
    hard_free_min_mb: int = 500
    stop_drain_timeout_s: int = 120
    # When the phone boots (or the recorder restarts) and the previous run
    # was recording, keep recording: recover the interrupted session first,
    # then start a new one linked to it.
    resume_on_boot: bool = True


@dataclass
class Config:
    version: int = CONFIG_VERSION
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    sinks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def data_dir(self) -> Path:
        return Path(self.storage.data_dir).expanduser()

    @property
    def hold_ms(self) -> int:
        """How long a stored frame waits before delivery so a transient can still be removed."""
        if not self.detection.drop_transients:
            return 0
        longest = max(self.detection.brief_detour_max_ms, self.detection.banner_max_ms)
        return longest + self.detection.settle_ms + 500

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _type_name(value: Any) -> str:
    return type(value).__name__


def _coerce(section: str, name: str, default: Any, value: Any, problems: list[str]) -> Any:
    """Check one value against the type of its default and return the accepted value."""
    label = f"{section}.{name}"
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
    elif isinstance(default, int):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, float) and value.is_integer():
            # A hand-edited file may spell a whole number as 400.0; JSON
            # makes it a float and the value is exactly representable.
            return int(value)
    elif isinstance(default, float):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif isinstance(default, str):
        if isinstance(value, str):
            return value
    elif isinstance(default, list):
        if isinstance(value, list):
            return value
    problems.append(f"{label}: expected {_type_name(default)}, got {_type_name(value)}")
    return default


def _load_section(cls: type, section: str, data: Any, problems: list[str]) -> Any:
    instance = cls()
    if data is None:
        return instance
    if not isinstance(data, dict):
        problems.append(f"{section}: expected an object, got {_type_name(data)}")
        return instance
    known = {f.name for f in fields(cls)}
    for key in data:
        if key not in known:
            problems.append(f"{section}.{key}: unknown setting")
    for f in fields(cls):
        if f.name in data:
            default = getattr(instance, f.name)
            setattr(instance, f.name, _coerce(section, f.name, default, data[f.name], problems))
    return instance


def _check_range(problems: list[str], label: str, value: float, low: float, high: float) -> None:
    if not (low <= value <= high):
        problems.append(f"{label}: {value} is outside {low}..{high}")


def validate(config: Config) -> list[str]:
    """Return every semantic problem in the configuration. Empty means valid."""
    problems: list[str] = []
    cap, det, out, sto = config.capture, config.detection, config.output, config.storage

    if cap.method not in CAPTURE_METHODS:
        problems.append(f"capture.method: must be one of {', '.join(CAPTURE_METHODS)}")
    if cap.adb_serial and not _SERIAL_PATTERN.match(cap.adb_serial):
        problems.append("capture.adb_serial: contains characters that are not valid in a device serial")
    if cap.method == "command":
        if not cap.command or not all(isinstance(part, str) and part for part in cap.command):
            problems.append("capture.command: needs a non-empty list of strings when method is 'command'")
    elif cap.command and not all(isinstance(part, str) for part in cap.command):
        problems.append("capture.command: must be a list of strings")
    if cap.size and not _SIZE_PATTERN.match(cap.size):
        problems.append("capture.size: use WIDTHxHEIGHT such as 720x1600, or leave empty for native")
    _check_range(problems, "capture.bit_rate", cap.bit_rate, 100_000, 200_000_000)
    _check_range(problems, "capture.segment_seconds", cap.segment_seconds, 10, 180)
    _check_range(problems, "capture.overlap_ms", cap.overlap_ms, 500, 8000)
    _check_range(problems, "capture.flush_gap_ms", cap.flush_gap_ms, 10, 1000)
    _check_range(problems, "capture.battery_stop_percent", cap.battery_stop_percent, 0, 50)
    if cap.overlap_ms >= cap.segment_seconds * 1000:
        problems.append("capture.overlap_ms: must be shorter than one segment")

    _check_range(problems, "detection.analysis_width", det.analysis_width, 64, 2160)
    _check_range(problems, "detection.pixel_threshold", det.pixel_threshold, 1, 254)
    _check_range(problems, "detection.settle_ms", det.settle_ms, 50, 60_000)
    _check_range(problems, "detection.burst_interval_ms", det.burst_interval_ms, 50, 3_600_000)
    _check_range(problems, "detection.min_change_settled", det.min_change_settled, 0.0, 1.0)
    _check_range(problems, "detection.min_change_burst", det.min_change_burst, 0.0, 1.0)
    if det.min_change_burst < det.min_change_settled:
        problems.append("detection.min_change_burst: must not be smaller than detection.min_change_settled")
    _check_range(problems, "detection.ignore_top", det.ignore_top, 0.0, 0.45)
    _check_range(problems, "detection.ignore_bottom", det.ignore_bottom, 0.0, 0.45)
    if det.ignore_top + det.ignore_bottom > 0.9:
        problems.append("detection: the ignored top and bottom bands leave almost nothing to analyse; "
                        "a screen that is ignored almost everywhere cannot be told to have changed")
    for index, region in enumerate(det.ignore_regions):
        label = f"detection.ignore_regions[{index}]"
        if (
            not isinstance(region, list)
            or len(region) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in region)
        ):
            problems.append(f"{label}: expected [x0, y0, x1, y1] with numbers between 0 and 1")
            continue
        x0, y0, x1, y1 = region
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            problems.append(f"{label}: needs 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1")
    _check_range(problems, "detection.revert_window_ms", det.revert_window_ms, 0, 86_400_000)
    _check_range(problems, "detection.brief_detour_max_ms", det.brief_detour_max_ms, 0, 600_000)
    _check_range(problems, "detection.banner_zone", det.banner_zone, 0.0, 1.0)
    _check_range(problems, "detection.banner_max_ms", det.banner_max_ms, 0, 600_000)
    _check_range(problems, "detection.tap_effect_ms", det.tap_effect_ms, 50, 60_000)

    if out.image_format not in IMAGE_FORMATS:
        problems.append(f"output.image_format: must be one of {', '.join(IMAGE_FORMATS)}")
    _check_range(problems, "output.quality", out.quality, 1, 100)
    _check_range(problems, "output.max_width", out.max_width, 0, 8192)

    if not sto.data_dir.strip():
        problems.append("storage.data_dir: must not be empty")
    if sto.recycle not in RECYCLE_MODES:
        problems.append(f"storage.recycle: must be one of {', '.join(RECYCLE_MODES)}")
    _check_range(problems, "storage.soft_free_fraction", sto.soft_free_fraction, 0.0, 0.9)
    _check_range(problems, "storage.hard_free_fraction", sto.hard_free_fraction, 0.0, 0.9)
    _check_range(problems, "storage.soft_free_min_mb", sto.soft_free_min_mb, 0, 10_000_000)
    _check_range(problems, "storage.hard_free_min_mb", sto.hard_free_min_mb, 0, 10_000_000)
    if sto.hard_free_fraction > sto.soft_free_fraction or sto.hard_free_min_mb > sto.soft_free_min_mb:
        problems.append("storage: the hard free-space floor must not be above the soft floor")
    _check_range(problems, "storage.stop_drain_timeout_s", sto.stop_drain_timeout_s, 0, 86_400)
    if not isinstance(sto.resume_on_boot, bool):
        problems.append("storage.resume_on_boot: must be true or false")

    from .sinks import validate_sink_options

    seen: set[str] = set()
    for index, sink in enumerate(config.sinks):
        label = f"sinks[{index}]"
        if not isinstance(sink, dict):
            problems.append(f"{label}: expected an object")
            continue
        name = sink.get("name")
        if not isinstance(name, str) or not SINK_NAME_PATTERN.match(name):
            problems.append(f"{label}.name: use 1-32 characters from a-z, 0-9, '-' and '_', starting with a letter or digit")
        elif name in seen:
            problems.append(f"{label}.name: '{name}' is used twice")
        else:
            seen.add(name)
        problems.extend(f"{label}: {p}" for p in validate_sink_options(sink))
        if isinstance(sink, dict) and sink.get("type") == "local":
            problems.extend(f"{label}: {p}" for p in _local_folder_problems(sink, sto.data_dir))
    return problems


def _local_folder_problems(sink: dict[str, Any], data_dir: str) -> list[str]:
    """Refuse a local destination that would deliver a file onto itself.

    Pointing the destination at the recorder's own session folder makes every
    "delivered" copy the source file, and the watchdog then deletes the only
    copy that exists under ``recycle = "auto"``.
    """
    path = sink.get("path")
    if not isinstance(path, str) or not path.strip():
        return []
    try:
        target = Path(os.path.expanduser(path)).resolve()
        source = Path(os.path.expanduser(data_dir)).resolve()
    except (OSError, RuntimeError):
        return []
    if target == source or source in target.parents:
        return ["path: must not be the recorder's own sessions folder; choose a different folder"]
    return []


def from_dict(data: Any) -> Config:
    """Build a validated Config from parsed JSON, reporting every problem at once."""
    problems: list[str] = []
    if not isinstance(data, dict):
        raise ConfigError(["configuration root must be a JSON object"])
    known = {"version", "capture", "detection", "output", "storage", "sinks"}
    for key in data:
        if key not in known:
            problems.append(f"{key}: unknown section")
    version = data.get("version", CONFIG_VERSION)
    if version != CONFIG_VERSION:
        problems.append(f"version: this build reads version {CONFIG_VERSION}, the file says {version!r}")
    sinks = data.get("sinks", [])
    if not isinstance(sinks, list):
        problems.append("sinks: expected a list")
        sinks = []
    config = Config(
        capture=_load_section(CaptureConfig, "capture", data.get("capture"), problems),
        detection=_load_section(DetectionConfig, "detection", data.get("detection"), problems),
        output=_load_section(OutputConfig, "output", data.get("output"), problems),
        storage=_load_section(StorageConfig, "storage", data.get("storage"), problems),
        sinks=[dict(s) if isinstance(s, dict) else s for s in sinks],
    )
    problems.extend(validate(config))
    if problems:
        raise ConfigError(problems)
    return config


def load(path: Path | None = None) -> Config:
    """Load the configuration file, or return defaults when none exists yet."""
    target = path or config_path()
    if not target.exists():
        return Config()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ConfigError([f"{target}: not valid JSON ({error})"]) from error
    except OSError as error:
        raise ConfigError([f"{target}: cannot be read ({error})"]) from error
    return from_dict(data)


def save(config: Config, path: Path | None = None) -> Path:
    """Validate and atomically write the configuration with owner-only permissions."""
    problems = validate(config)
    if problems:
        raise ConfigError(problems)
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass
    payload = json.dumps(config.to_dict(), indent=2, sort_keys=False) + "\n"
    # The same crash-safe write the recorder uses for its own state: the
    # file is fsynced and the directory entry is flushed, so a battery that
    # dies during a settings change cannot leave a torn configuration.
    atomic_write_text(target, payload, mode=0o600)
    return target


def redacted(config: Config) -> dict[str, Any]:
    """Configuration as a dict with credential values masked, for logs and status output."""
    from .sinks import SECRET_OPTIONS

    data = config.to_dict()
    for sink in data.get("sinks", []):
        for key in list(sink):
            if key in SECRET_OPTIONS and sink[key]:
                sink[key] = "***"
    return data
