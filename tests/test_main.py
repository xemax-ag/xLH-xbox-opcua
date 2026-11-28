"""Tests for the gateway between the Xbox controller and the PLC (main.py)."""

import asyncio
import threading
from contextlib import suppress

import pytest
from evdev import ecodes

from codesys_opcua import AB_FROM_XBOX_LEN, AB_TO_XBOX_LEN, AF_FROM_XBOX_LEN
from main import (
    RUMBLE_MS, RUMBLE_REFRESH_S, TOGGLE, Gateway, IoMap, build_io_map, create_plc, run,
)
from models import InAbDataToXboxMapping, MappingSettings, Settings, default_config_path
from test_xbox_controller import KEY, BTN_SOUTH, FakeDevice, ev
from xbox_controller import XboxController


LAST_AB = AB_FROM_XBOX_LEN - 1  # last abDataFromXbox index
LAST_AF = AF_FROM_XBOX_LEN - 1  # last afDataFromXbox index


class FakePad:
    """Stands in for XboxController: fixed state, records rumble calls."""

    def __init__(self, state=None, connected=True):
        self.state = dict(state or {})
        self.connected = connected
        self.calls = []

    def rumble(self, strong=0.7, weak=0.3, ms=300):
        self.calls.append(("rumble", ms))

    def stop_rumble(self):
        self.calls.append("stop")


class FakePlc:
    """Stands in for CodesysOpcUa: records writes, returns a settable abDataToXbox."""

    def __init__(self, ab_to_xbox=None, connected=True):
        self.ab_to_xbox = list(ab_to_xbox or [False] * AB_TO_XBOX_LEN)
        self.connected = connected
        self.writes = []
        self.threads = []

    def exchange(self, ab_from_xbox, af_from_xbox):
        self.writes.append((list(ab_from_xbox), list(af_from_xbox)))
        self.threads.append(threading.get_ident())
        return list(self.ab_to_xbox)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def io(buttons=None, axes=None, rumble=0, toggle=None):
    return IoMap(buttons=dict(buttons or {}), axes=dict(axes or {}), rumble=rumble, toggle=toggle)


def mapping(buttons=None, axes=None, rumble=0):
    return MappingSettings(
        out_abDataFromXbox=dict(buttons or {}),
        out_afDataFromXbox=dict(axes or {}),
        in_abDataToXbox=InAbDataToXboxMapping(rumble=rumble),
    )


def bits(*on, length=AB_TO_XBOX_LEN):
    return [i in on for i in range(length)]


async def cancel(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


# --- build_io_map: names from config.toml checked against evdev ---------------


def test_build_io_map_takes_reader_names():
    m = build_io_map(mapping(
        buttons={"BTN_A": 0, "BTN_NORTH": 2, "KEY_RECORD": 12},
        axes={"ABS_X": 0, "ABS_RZ": 5},
        rumble=3,
    ))
    assert m == io(
        buttons={"BTN_A": 0, "BTN_NORTH": 2, "KEY_RECORD": 12},
        axes={"ABS_X": 0, "ABS_RZ": 5},
        rumble=3,
    )


def test_build_io_map_rejects_alias_and_names_the_reported_one():
    # The reader reports BTN_NORTH, so a BTN_X entry would never get a value.
    with pytest.raises(ValueError, match="BTN_X.*BTN_NORTH"):
        build_io_map(mapping(buttons={"BTN_X": 2}))


def test_build_io_map_rejects_connected_which_is_no_longer_a_name():
    with pytest.raises(ValueError, match="connected: unknown name"):
        build_io_map(mapping(buttons={"connected": LAST_AB}))


def test_build_io_map_rejects_unknown_name():
    with pytest.raises(ValueError, match="BTN_FOO"):
        build_io_map(mapping(buttons={"BTN_FOO": 0}))


def test_build_io_map_rejects_axis_among_buttons():
    with pytest.raises(ValueError, match="ABS_X.*out_afDataFromXbox"):
        build_io_map(mapping(buttons={"ABS_X": 0}))


def test_build_io_map_takes_toggle_out_of_the_buttons():
    # The toggle bit is set by CodesysOpcUa, not from the controller state.
    m = build_io_map(mapping(buttons={"BTN_A": 0, TOGGLE: 14}))
    assert m.toggle == 14
    assert m.buttons == {"BTN_A": 0}


def test_build_io_map_without_toggle():
    assert build_io_map(mapping(buttons={"BTN_A": 0})).toggle is None


def test_create_plc_passes_toggle_index():
    settings = Settings.from_toml(default_config_path())
    plc = create_plc(settings.plc, io(buttons={"BTN_A": 0}, toggle=LAST_AB - 1))
    assert plc.toggle_index == LAST_AB - 1
    assert plc.url == f"opc.tcp://{settings.plc.ip}:{settings.plc.port}"


@pytest.mark.parametrize("name", ["BTN_A", TOGGLE])
def test_build_io_map_rejects_bool_among_axes(name):
    with pytest.raises(ValueError, match=f"{name}.*out_abDataFromXbox"):
        build_io_map(mapping(axes={name: 0}))


# --- Gateway: one exchange per step -------------------------------------------


def test_step_writes_each_value_at_its_index():
    pad = FakePad({"BTN_A": True, "BTN_B": False, "ABS_X": -0.5, "ABS_RZ": 1.0})
    plc = FakePlc()
    gw = Gateway(pad, plc, io(
        buttons={"BTN_A": 3, "BTN_B": 0},
        axes={"ABS_X": LAST_AF, "ABS_RZ": 0},
    ), cycle_s=0.02)
    asyncio.run(gw.step())
    ab, af = plc.writes[0]
    assert ab == bits(3, length=AB_FROM_XBOX_LEN)
    assert af == [1.0] + [0.0] * (AF_FROM_XBOX_LEN - 2) + [-0.5]


def test_step_writes_neutral_for_values_the_pad_does_not_report():
    # Before the first connect the pad's state is empty.
    pad = FakePad({}, connected=False)
    plc = FakePlc()
    gw = Gateway(pad, plc, io(buttons={"BTN_A": 0}, axes={"ABS_X": 0}), cycle_s=0.02)
    asyncio.run(gw.step())
    assert plc.writes[0] == ([False] * AB_FROM_XBOX_LEN, [0.0] * AF_FROM_XBOX_LEN)


def test_step_runs_exchange_outside_the_event_loop_thread():
    # exchange() blocks for up to the OPC UA timeout; the pad reader must keep running.
    plc = FakePlc()
    asyncio.run(Gateway(FakePad(), plc, io(), cycle_s=0.02).step())
    assert plc.threads[0] != threading.get_ident()


# --- Gateway: rumble from abDataToXbox ----------------------------------------


def test_rumble_starts_when_plc_bit_true_and_is_refreshed():
    pad, plc, clock = FakePad(), FakePlc(bits(0)), Clock()
    gw = Gateway(pad, plc, io(rumble=0), cycle_s=0.02, clock=clock)

    async def scenario():
        await gw.step()
        assert pad.calls == [("rumble", RUMBLE_MS)]
        clock.now += RUMBLE_REFRESH_S / 2
        await gw.step()
        assert pad.calls == [("rumble", RUMBLE_MS)]  # still playing, not restarted
        clock.now += RUMBLE_REFRESH_S / 2
        await gw.step()
        assert pad.calls == [("rumble", RUMBLE_MS)] * 2  # restarted before it runs out

    asyncio.run(scenario())
    assert RUMBLE_MS / 1000 > RUMBLE_REFRESH_S


def test_rumble_follows_the_mapped_index():
    pad = FakePad()
    asyncio.run(Gateway(pad, FakePlc(bits(0)), io(rumble=5), cycle_s=0.02).step())
    assert pad.calls == []


def test_rumble_stops_once_when_plc_bit_turns_false():
    pad, plc = FakePad(), FakePlc(bits(0))
    gw = Gateway(pad, plc, io(rumble=0), cycle_s=0.02)

    async def scenario():
        await gw.step()
        plc.ab_to_xbox = bits()
        await gw.step()
        await gw.step()

    asyncio.run(scenario())
    assert pad.calls == [("rumble", RUMBLE_MS), "stop"]


def test_rumble_stops_when_plc_link_is_down():
    # While the PLC is unreachable exchange() returns the last abDataToXbox read.
    pad, plc = FakePad(), FakePlc(bits(0))
    gw = Gateway(pad, plc, io(rumble=0), cycle_s=0.02)

    async def scenario():
        await gw.step()
        plc.connected = False
        await gw.step()

    asyncio.run(scenario())
    assert pad.calls == [("rumble", RUMBLE_MS), "stop"]


def test_no_rumble_while_plc_link_is_down():
    pad = FakePad()
    asyncio.run(Gateway(pad, FakePlc(bits(0), connected=False), io(rumble=0), cycle_s=0.02).step())
    assert pad.calls == []


# --- Gateway.run and run(): the cycle and both tasks together -----------------


def test_gateway_run_exchanges_once_per_cycle():
    plc = FakePlc()

    async def scenario():
        task = asyncio.create_task(Gateway(FakePad(), plc, io(), cycle_s=0.02).run())
        await asyncio.sleep(0.1)
        await cancel(task)

    asyncio.run(scenario())
    assert 3 <= len(plc.writes) <= 6


def test_run_passes_button_to_plc_and_plc_bit_rumbles_pad():
    dev = FakeDevice([ev(KEY, BTN_SOUTH, 1)], ff=True)
    pad = XboxController(find_device=lambda: dev)
    plc = FakePlc(bits(0))
    gw = Gateway(pad, plc, io(buttons={"BTN_A": 4}, rumble=0), cycle_s=0.01)

    async def scenario():
        task = asyncio.create_task(run(pad, gw))
        await asyncio.sleep(0.05)
        await cancel(task)

    asyncio.run(scenario())
    assert plc.writes[-1][0] == bits(4, length=AB_FROM_XBOX_LEN)
    assert (ecodes.EV_FF, 0, 1) in dev.writes
    assert dev.closed  # cancelling run() stops the reader too
