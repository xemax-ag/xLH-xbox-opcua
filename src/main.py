#!/usr/bin/env python3
"""Xbox controller <-> CODESYS PLC gateway.

Runs the controller reader (asyncio task) and the PLC exchange side by side.
Every ``cycle_ms`` the gateway writes the controller state to abDataFromXbox /
afDataFromXbox and reads abDataToXbox, as mapped in the [mapping.*] tables of
config.toml. The controller rumbles while the PLC sets the mapped rumble
element; it stops when the element turns FALSE or the PLC link drops.
A ``toggle`` entry makes that abDataFromXbox element flip every TOGGLE_PERIOD_S
(set by CodesysOpcUa), so the PLC can tell when the gateway stops writing.

The OPC UA client blocks (up to its timeout while the PLC is unreachable), so
each exchange runs in a worker thread and never stalls the controller reader.

Run:  make run   (or: uv run python src/main.py)
Stop: Ctrl+C or SIGTERM (systemd); both close the PLC session cleanly.
"""

import asyncio
import logging
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from evdev import ecodes

from codesys_opcua import AB_FROM_XBOX_LEN, AF_FROM_XBOX_LEN, CodesysOpcUa
from models import MappingSettings, PlcSettings, Settings, default_config_path
from xbox_controller import XboxController

log = logging.getLogger(__name__)

TOGGLE = "toggle"  # pseudo-button: flips every TOGGLE_PERIOD_S, set by CodesysOpcUa

# While rumble is requested, each effect lasts RUMBLE_MS and is restarted every
# RUMBLE_REFRESH_S. A restart also covers a controller that reconnected, and the
# vibration dies out by itself if the gateway stops restarting it.
RUMBLE_MS = 1000
RUMBLE_REFRESH_S = 0.5


def _aliases(table: dict) -> dict[str, str]:
    """Map every evdev name in ``table`` to the one the reader reports (first alias)."""
    out = {}
    for names in table.values():
        names = names if isinstance(names, (list, tuple)) else (names,)
        for name in names:
            out[name] = names[0]
    return out


_BUTTONS = _aliases(ecodes.bytype[ecodes.EV_KEY])  # same tables as xbox_controller.name_of
_AXES = _aliases(ecodes.ABS)


@dataclass(frozen=True)
class IoMap:
    """Checked [mapping.*] tables of config.toml."""

    buttons: dict[str, int]  # button name -> abDataFromXbox index
    axes: dict[str, int]  # axis name -> afDataFromXbox index
    rumble: int  # abDataToXbox index; TRUE = rumble
    toggle: int | None = None  # abDataFromXbox index of the toggle bit, if mapped


def _check_name(name: str, section: str, own: dict, other: dict, other_section: str) -> None:
    reported = own.get(name)
    if reported == name:
        return
    if reported is not None:
        raise ValueError(
            f"[mapping.{section}] {name}: the controller reports this as {reported}, use that name"
        )
    if name in other:
        raise ValueError(
            f"[mapping.{section}] {name} has the wrong type, map it in [mapping.{other_section}]"
        )
    raise ValueError(f"[mapping.{section}] {name}: unknown name")


def build_io_map(mapping: MappingSettings) -> IoMap:
    """Check the mapped names against evdev; raises ValueError on a name that
    would never get a value (unknown, an alias, or the wrong type)."""
    buttons = dict(_BUTTONS, **{TOGGLE: TOGGLE})
    for name in mapping.out_abDataFromXbox:
        _check_name(name, "out_abDataFromXbox", buttons, _AXES, "out_afDataFromXbox")
    for name in mapping.out_afDataFromXbox:
        _check_name(name, "out_afDataFromXbox", _AXES, buttons, "out_abDataFromXbox")
    mapped_buttons = dict(mapping.out_abDataFromXbox)
    toggle = mapped_buttons.pop(TOGGLE, None)  # not from the controller state
    return IoMap(
        buttons=mapped_buttons,
        axes=dict(mapping.out_afDataFromXbox),
        rumble=mapping.in_abDataToXbox.rumble,
        toggle=toggle,
    )


def create_plc(plc: PlcSettings, io: IoMap) -> CodesysOpcUa:
    """The PLC link for the [plc] settings, with the mapped toggle bit."""
    return CodesysOpcUa(
        ip=plc.ip,
        port=plc.port,
        path_in_abDataToXbox=plc.path_in_abDataToXbox,
        path_out_abDataFromXbox=plc.path_out_abDataFromXbox,
        path_out_afDataFromXbox=plc.path_out_afDataFromXbox,
        toggle_index=io.toggle,
    )


class Gateway:
    """Exchanges the controller state with the PLC every ``cycle_s`` seconds."""

    def __init__(
        self,
        pad: XboxController,
        plc: CodesysOpcUa,
        io: IoMap,
        cycle_s: float,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.pad = pad
        self.plc = plc
        self.io = io
        self.cycle_s = cycle_s
        self._clock = clock
        self._rumble_started: float | None = None  # clock() of the last rumble(); None = off

    def outputs(self) -> tuple[list[bool], list[float]]:
        """abDataFromXbox and afDataFromXbox from the current controller state."""
        state = self.pad.state
        ab = [False] * AB_FROM_XBOX_LEN
        for name, index in self.io.buttons.items():
            ab[index] = bool(state.get(name, False))
        af = [0.0] * AF_FROM_XBOX_LEN
        for name, index in self.io.axes.items():
            af[index] = float(state.get(name, 0.0))
        return ab, af

    async def step(self) -> None:
        """One exchange with the PLC, then apply abDataToXbox."""
        ab, af = self.outputs()
        ab_to_xbox = await asyncio.to_thread(self.plc.exchange, ab, af)
        # While the link is down exchange() returns the last values read; don't act on them.
        self._set_rumble(self.plc.connected and ab_to_xbox[self.io.rumble])

    async def run(self) -> None:
        """Exchange every cycle_s until cancelled."""
        while True:
            started = monotonic()
            await self.step()
            await asyncio.sleep(max(0.0, self.cycle_s - (monotonic() - started)))

    def _set_rumble(self, on: bool) -> None:
        now = self._clock()
        if on:
            if self._rumble_started is None or now - self._rumble_started >= RUMBLE_REFRESH_S:
                self.pad.rumble(ms=RUMBLE_MS)
                self._rumble_started = now
        elif self._rumble_started is not None:
            self.pad.stop_rumble()
            self._rumble_started = None


async def run(pad: XboxController, gateway: Gateway) -> None:
    """Run the controller reader and the gateway until cancelled; if one fails,
    the other is cancelled and the error raised."""
    async with asyncio.TaskGroup() as tg:
        tg.create_task(pad.run(), name="xbox")
        tg.create_task(gateway.run(), name="gateway")


async def _serve(pad: XboxController, gateway: Gateway) -> None:
    # systemd stops the service with SIGTERM; cancel like Ctrl+C so cleanup runs.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    await run(pad, gateway)


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    path = default_config_path()
    try:
        settings = Settings.from_toml(path)
        io = build_io_map(settings.mapping)
    except (OSError, ValueError) as e:  # ConfigError and TOMLDecodeError are ValueErrors
        sys.exit(f"{path}: {e}")

    plc = create_plc(settings.plc, io)
    pad = XboxController()
    gateway = Gateway(pad, plc, io, settings.gateway.cycle_ms / 1000)
    log.info("Gateway to %s, cycle %d ms", plc.url, settings.gateway.cycle_ms)
    try:
        asyncio.run(_serve(pad, gateway))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        # asyncio.run() has waited for a running exchange() thread, so this can't overlap it.
        plc.disconnect()
    log.info("Stopped")


if __name__ == "__main__":
    main()
