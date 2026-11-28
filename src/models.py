"""Pydantic models for the gateway settings in config.toml."""

import json
import sys
import tomllib
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

# One level of an OPC UA browse path: "<namespace index>:<browse name>", e.g. "4:xbox".
# asyncua would take an entry without the index as namespace 0 and never find the node.
BrowseName = Annotated[str, StringConstraints(pattern=r"^\d+:.+")]

# config.toml as written by Settings.to_toml; the shipped file is exactly this text.
_TEMPLATE = """\
# Xbox <-> CODESYS gateway settings, read at startup by Settings.from_toml and
# rewritten by Settings.to_toml (comments added by hand are lost on save).
# Keep this file next to models.py (or next to the exe when frozen by PyInstaller).
# Every key is required and unknown keys are rejected (see Settings in models.py).

[gateway]
auto_online = {auto_online}  # true = go online as soon as the app starts

[plc]  # CODESYS OPC UA server
ip = {ip}
port = {port}
# Browse paths from the root node to the three array variables,
# one "<namespace index>:<browse name>" entry per level.
# in = read from the PLC (PLC -> Xbox), out = written to the PLC (Xbox -> PLC).
path_in_abDataToXbox = [  # abDataToXbox: ARRAY[0..1] OF BOOL;
{path_in_abDataToXbox}
]
path_out_abDataFromXbox = [  # abDataFromXbox: ARRAY[0..13] OF BOOL;
{path_out_abDataFromXbox}
]
path_out_afDataFromXbox = [  # afDataFromXbox: ARRAY[0..9] OF LREAL;
{path_out_afDataFromXbox}
]
"""


def _toml_str(value: str) -> str:
    # A JSON string literal is also a valid TOML basic string (same escapes).
    return json.dumps(value, ensure_ascii=False)


def _toml_lines(entries: list[str]) -> str:
    return "\n".join(f"    {_toml_str(entry)}," for entry in entries)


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


class _StrictModel(BaseModel):
    # An unknown key is almost always a typo, so reject it instead of ignoring it.
    model_config = ConfigDict(extra="forbid")


class GatewaySettings(_StrictModel):
    """[gateway] section: behaviour of the gateway app itself."""

    auto_online: bool  # go online as soon as the app starts


class PlcSettings(_StrictModel):
    """[plc] section: the CODESYS OPC UA server."""

    ip: str
    port: int = Field(ge=1, le=65535)
    # Key names match config.toml; in = PLC -> Xbox, out = Xbox -> PLC.
    path_in_abDataToXbox: list[BrowseName] = Field(min_length=1)
    path_out_abDataFromXbox: list[BrowseName] = Field(min_length=1)
    path_out_afDataFromXbox: list[BrowseName] = Field(min_length=1)


class Settings(_StrictModel):
    """All settings from config.toml; every key is required."""

    gateway: GatewaySettings
    plc: PlcSettings

    @classmethod
    def from_toml(cls, path: Path) -> "Settings":
        """Read and validate a config.toml file; raises ValidationError on bad settings."""
        with open(path, "rb") as f:
            return cls.model_validate(tomllib.load(f))

    def to_toml(self, path: Path) -> None:
        """Write these settings to ``path`` in the commented layout of the shipped file."""
        text = _TEMPLATE.format(
            auto_online="true" if self.gateway.auto_online else "false",
            ip=_toml_str(self.plc.ip),
            port=self.plc.port,
            path_in_abDataToXbox=_toml_lines(self.plc.path_in_abDataToXbox),
            path_out_abDataFromXbox=_toml_lines(self.plc.path_out_abDataFromXbox),
            path_out_afDataFromXbox=_toml_lines(self.plc.path_out_afDataFromXbox),
        )
        path.write_text(text, encoding="utf-8", newline="\n")
