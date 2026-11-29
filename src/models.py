"""Settings from config.toml, as dataclasses.

Every key is required and unknown keys are rejected: an unknown key is almost
always a typo. Values are checked whenever an instance is created, also when
it is built directly rather than by from_dict / from_toml; a missing, unknown
or invalid setting raises ConfigError.
"""

import json
import re
import sys
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

from codesys_opcua import AB_FROM_XBOX_LEN, AB_TO_XBOX_LEN, AF_FROM_XBOX_LEN, TOGGLE_PERIOD_S

# One level of an OPC UA browse path: "<namespace index>:<browse name>", e.g. "4:xbox".
# asyncua would take an entry without the index as namespace 0 and never find the node.
_BROWSE_NAME = re.compile(r"\d+:.+")
# A name in a [mapping.*] table; to_toml writes it as a bare TOML key.
_MAP_NAME = re.compile(r"[A-Za-z0-9_]+")

TOGGLE = "toggle"  # pseudo-button: flips every TOGGLE_PERIOD_S, set by CodesysOpcUa

# config.toml as written by Settings.to_toml; the shipped file is exactly this text.
_TEMPLATE = """\
# Xbox <-> CODESYS gateway settings, read at startup by Settings.from_toml and
# rewritten by Settings.to_toml (comments added by hand are lost on save).
# Keep this file next to models.py (or next to the exe when frozen by PyInstaller).
# Every key is required and unknown keys are rejected (see Settings in models.py).

[gateway]
auto_online = {auto_online}  # true = go online as soon as the app starts
cycle_ms = {cycle_ms}  # pause after each exchange with the PLC; >= the PLC task cycle, < {toggle_ms} with toggle
queue_maxsize = {queue_maxsize}  # writes that may wait (one per button press/release); more = resend the current state

[plc]  # CODESYS OPC UA server
ip = {ip}
port = {port}
# Browse paths from the root node to the three array variables,
# one "<namespace index>:<browse name>" entry per level.
# in = read from the PLC (PLC -> Xbox), out = written to the PLC (Xbox -> PLC).
path_in_abDataToXbox = [  # abDataToXbox: ARRAY[0..{ab_to_last}] OF BOOL;
{path_in_abDataToXbox}
]
path_out_abDataFromXbox = [  # abDataFromXbox: ARRAY[0..{ab_from_last}] OF BOOL;
{path_out_abDataFromXbox}
]
path_out_afDataFromXbox = [  # afDataFromXbox: ARRAY[0..{af_from_last}] OF LREAL;
{path_out_afDataFromXbox}
]

# Which controller value goes into which array element: <name> = <index>.
# Names as printed by `python src/xbox_controller.py` (evdev names, first alias):
# A/B = BTN_A/BTN_B, X/Y = BTN_NORTH/BTN_WEST (check which is which with `evtest`),
# sticks ABS_X/ABS_Y (left) and ABS_RX/ABS_RY (right), triggers ABS_Z/ABS_RZ,
# d-pad ABS_HAT0X/ABS_HAT0Y. Each index at most once; unmapped elements stay FALSE / 0.0.
# Special name: toggle = flips every {toggle_period} s while the gateway writes (a watchdog
# for the PLC).
[mapping.out_abDataFromXbox]  # buttons, index 0..{ab_from_last}
{out_abDataFromXbox}

[mapping.out_afDataFromXbox]  # axes, index 0..{af_from_last}; sticks and d-pad -1..1 (up and left = -1), triggers 0..1
{out_afDataFromXbox}

[mapping.in_abDataToXbox]  # index 0..{ab_to_last}
rumble = {rumble}  # the controller rumbles while this element is TRUE
"""


def _toml_str(value: str) -> str:
    # A JSON string literal is also a valid TOML basic string (same escapes).
    return json.dumps(value, ensure_ascii=False)


def _toml_lines(entries: list[str]) -> str:
    return "\n".join(f"    {_toml_str(entry)}," for entry in entries)


def _toml_mapping(mapping: dict[str, int]) -> str:
    """One "<name> = <index>" line per entry, in index order."""
    return "\n".join(f"{name} = {index}" for name, index in sorted(mapping.items(), key=lambda e: e[1]))


def default_config_path() -> Path:
    """Return config.toml next to the exe when frozen by PyInstaller, else next to this file."""
    # A one-file exe runs from a temporary unpack folder, so __file__ would point there.
    base = (
        Path(sys.executable).parent
        if getattr(sys, "frozen", False)
        else Path(__file__).parent
    )
    return base / "config.toml"


def load_raw(path: Path) -> dict:
    """Return the unvalidated TOML data of ``path``, or {} if it cannot be read or parsed."""
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


class ConfigError(ValueError):
    """A setting in config.toml is missing, unknown or invalid."""


def _table(data: object, where: str, cls: type) -> dict:
    """Return ``data`` if it is a table whose keys are exactly the fields of ``cls``."""
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a table, got {data!r}")
    names = [f.name for f in fields(cls)]
    for key in data:
        if key not in names:
            raise ConfigError(f"{where}: unknown key {key!r}")
    for name in names:
        if name not in data:
            raise ConfigError(f"{where}: missing key {name!r}")
    return data


def _check_type(value: object, cls: type, where: str) -> None:
    if not isinstance(value, cls):
        raise ConfigError(f"{where} must be a {cls.__name__}, got {value!r}")


def _check_bool(value: object, where: str) -> None:
    if type(value) is not bool:
        raise ConfigError(f"{where} must be true or false, got {value!r}")


def _check_int(value: object, where: str, lo: int, hi: int | None = None) -> None:
    # type() and not isinstance(): bool is an int, and TOML true must not count as 1.
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        allowed = f"{lo}..{hi}" if hi is not None else f">= {lo}"
        raise ConfigError(f"{where} must be an integer {allowed}, got {value!r}")


def _check_browse_path(value: object, where: str) -> None:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where} must be a non-empty list of browse names, got {value!r}")
    for entry in value:
        if not isinstance(entry, str) or not _BROWSE_NAME.match(entry):
            raise ConfigError(f'{where}: {entry!r} is not "<namespace index>:<browse name>"')


def _check_mapping(value: object, where: str, length: int) -> None:
    """A table of name = index, each index 0..length-1 and used at most once."""
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be a table, got {value!r}")
    owner: dict[int, str] = {}
    for name, index in value.items():
        if not _MAP_NAME.fullmatch(name):
            raise ConfigError(f"{where}: {name!r} is not a name (letters, digits and _ only)")
        _check_int(index, f"{where} {name}", 0, length - 1)
        if index in owner:
            raise ConfigError(f"{where}: index {index} is used by both {owner[index]} and {name}")
        owner[index] = name


@dataclass
class GatewaySettings:
    """[gateway] section: behaviour of the gateway app itself."""

    auto_online: bool  # go online as soon as the app starts
    cycle_ms: int  # pause after each exchange with the PLC, >= 1
    queue_maxsize: int  # writes that may wait in the MessageQueue, >= 1

    def __post_init__(self) -> None:
        _check_bool(self.auto_online, "[gateway] auto_online")
        _check_int(self.cycle_ms, "[gateway] cycle_ms", 1)
        _check_int(self.queue_maxsize, "[gateway] queue_maxsize", 1)

    @classmethod
    def from_dict(cls, data: object) -> "GatewaySettings":
        return cls(**_table(data, "[gateway]", cls))


@dataclass
class PlcSettings:
    """[plc] section: the CODESYS OPC UA server."""

    ip: str
    port: int  # 1..65535
    # Key names match config.toml; in = PLC -> Xbox, out = Xbox -> PLC.
    path_in_abDataToXbox: list[str]
    path_out_abDataFromXbox: list[str]
    path_out_afDataFromXbox: list[str]

    def __post_init__(self) -> None:
        _check_type(self.ip, str, "[plc] ip")
        _check_int(self.port, "[plc] port", 1, 65535)
        _check_browse_path(self.path_in_abDataToXbox, "[plc] path_in_abDataToXbox")
        _check_browse_path(self.path_out_abDataFromXbox, "[plc] path_out_abDataFromXbox")
        _check_browse_path(self.path_out_afDataFromXbox, "[plc] path_out_afDataFromXbox")

    @classmethod
    def from_dict(cls, data: object) -> "PlcSettings":
        return cls(**_table(data, "[plc]", cls))


@dataclass
class InAbDataToXboxMapping:
    """[mapping.in_abDataToXbox]: which abDataToXbox element drives what."""

    rumble: int  # the controller rumbles while this element is TRUE

    def __post_init__(self) -> None:
        _check_int(self.rumble, "[mapping.in_abDataToXbox] rumble", 0, AB_TO_XBOX_LEN - 1)

    @classmethod
    def from_dict(cls, data: object) -> "InAbDataToXboxMapping":
        return cls(**_table(data, "[mapping.in_abDataToXbox]", cls))


@dataclass
class MappingSettings:
    """[mapping.*] tables: controller value <-> array element.

    Only the syntax and the index ranges are checked here; whether a name is one
    the controller reader reports is checked by main.build_io_map (needs evdev).
    """

    # Button name (or TOGGLE) -> abDataFromXbox index.
    out_abDataFromXbox: dict[str, int]
    # Axis name -> afDataFromXbox index.
    out_afDataFromXbox: dict[str, int]
    in_abDataToXbox: InAbDataToXboxMapping

    def __post_init__(self) -> None:
        _check_mapping(self.out_abDataFromXbox, "[mapping.out_abDataFromXbox]", AB_FROM_XBOX_LEN)
        _check_mapping(self.out_afDataFromXbox, "[mapping.out_afDataFromXbox]", AF_FROM_XBOX_LEN)
        _check_type(self.in_abDataToXbox, InAbDataToXboxMapping, "[mapping.in_abDataToXbox]")

    @classmethod
    def from_dict(cls, data: object) -> "MappingSettings":
        data = _table(data, "[mapping]", cls)
        return cls(
            out_abDataFromXbox=data["out_abDataFromXbox"],
            out_afDataFromXbox=data["out_afDataFromXbox"],
            in_abDataToXbox=InAbDataToXboxMapping.from_dict(data["in_abDataToXbox"]),
        )


@dataclass
class Settings:
    """All settings from config.toml; every key is required."""

    gateway: GatewaySettings
    plc: PlcSettings
    mapping: MappingSettings

    def __post_init__(self) -> None:
        _check_type(self.gateway, GatewaySettings, "[gateway]")
        _check_type(self.plc, PlcSettings, "[plc]")
        _check_type(self.mapping, MappingSettings, "[mapping]")
        toggle_ms = round(TOGGLE_PERIOD_S * 1000)
        if TOGGLE in self.mapping.out_abDataFromXbox and self.gateway.cycle_ms >= toggle_ms:
            # Written less often than it flips, the bit can skip a flip or keep
            # the same value in every write, and the PLC watchdog would trip.
            raise ConfigError(
                f"[gateway] cycle_ms must be below {toggle_ms} while {TOGGLE} is mapped "
                f"(it flips every {toggle_ms} ms), got {self.gateway.cycle_ms}"
            )

    @classmethod
    def from_dict(cls, data: object) -> "Settings":
        """Build and check settings from parsed TOML data; raises ConfigError."""
        data = _table(data, "config.toml", cls)
        return cls(
            gateway=GatewaySettings.from_dict(data["gateway"]),
            plc=PlcSettings.from_dict(data["plc"]),
            mapping=MappingSettings.from_dict(data["mapping"]),
        )

    @classmethod
    def from_toml(cls, path: Path) -> "Settings":
        """Read and check a config.toml file; raises ConfigError on bad settings
        (OSError / tomllib.TOMLDecodeError if it can't be read or parsed)."""
        with open(path, "rb") as f:
            return cls.from_dict(tomllib.load(f))

    def to_toml(self, path: Path) -> None:
        """Write these settings to ``path`` in the commented layout of the shipped file."""
        text = _TEMPLATE.format(
            auto_online="true" if self.gateway.auto_online else "false",
            cycle_ms=self.gateway.cycle_ms,
            queue_maxsize=self.gateway.queue_maxsize,
            toggle_period=f"{TOGGLE_PERIOD_S:g}",
            toggle_ms=round(TOGGLE_PERIOD_S * 1000),
            ab_to_last=AB_TO_XBOX_LEN - 1,
            ab_from_last=AB_FROM_XBOX_LEN - 1,
            af_from_last=AF_FROM_XBOX_LEN - 1,
            ip=_toml_str(self.plc.ip),
            port=self.plc.port,
            path_in_abDataToXbox=_toml_lines(self.plc.path_in_abDataToXbox),
            path_out_abDataFromXbox=_toml_lines(self.plc.path_out_abDataFromXbox),
            path_out_afDataFromXbox=_toml_lines(self.plc.path_out_afDataFromXbox),
            out_abDataFromXbox=_toml_mapping(self.mapping.out_abDataFromXbox),
            out_afDataFromXbox=_toml_mapping(self.mapping.out_afDataFromXbox),
            rumble=self.mapping.in_abDataToXbox.rumble,
        )
        path.write_text(text, encoding="utf-8", newline="\n")
