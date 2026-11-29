"""Tests for the async Xbox controller reader, driven by a fake evdev device."""

import asyncio
import logging
from contextlib import suppress
from typing import NamedTuple

from evdev import AbsInfo, EvdevError, InputEvent, ecodes

import src.xbox_controller as xc
from src.xbox_controller import XboxController, find_controller, list_controllers, name_of, normalize

KEY, ABS, SYN = ecodes.EV_KEY, ecodes.EV_ABS, ecodes.EV_SYN
BTN_SOUTH, BTN_EAST = ecodes.BTN_SOUTH, ecodes.BTN_EAST
ABS_X, ABS_Z = ecodes.ABS_X, ecodes.ABS_Z  # left stick X, left trigger
NEUTRAL = {"BTN_A": False, "BTN_B": False, "ABS_X": 0.0, "ABS_Z": 0.0}


def ev(type_, code, value):
    return InputEvent(0, 0, type_, code, value)


class Lost(NamedTuple):
    """An event the reader never gets (e.g. kernel queue overflow); like any
    event it still changes what the device reports when asked."""

    event: InputEvent


class Pause(NamedTuple):
    """The device stays quiet this many seconds before its next event."""

    seconds: float


class FakeDevice:
    """Stands in for evdev.InputDevice: two buttons, one stick axis, one trigger.

    Like the kernel, every event it delivers (or loses, see Lost) also changes
    what active_keys() and absinfo() report. After its events it either stays
    connected ("wait"), raises the OSError a real device raises when it is
    unplugged ("unplug"), or raises an unexpected error ("crash").
    """

    name = "Fake Gamepad"
    path = "/dev/input/event99"

    def __init__(self, events=(), *, then="wait", active=(), x=0, z=0, ff=False):
        self.events = list(events)
        self.then = then
        self.active = list(active)
        self.abs = {
            ABS_X: AbsInfo(x, -32768, 32767, 0, 0, 0),
            ABS_Z: AbsInfo(z, 0, 255, 0, 0, 0),
        }
        self.ff = ff
        self.closed = False
        self.uploaded_ids = []
        self.writes = []
        self.upload_error = None
        self.write_error = None

    def capabilities(self, verbose=False, absinfo=True):
        # A real device lists EV_ABS as (code, AbsInfo) pairs unless absinfo=False.
        assert not absinfo, "the reader must ask for plain codes"
        caps = {KEY: [BTN_SOUTH, BTN_EAST], ABS: list(self.abs)}
        if self.ff:
            caps[ecodes.EV_FF] = [ecodes.FF_RUMBLE]
        return caps

    def active_keys(self, verbose=False):
        return list(self.active)

    def absinfo(self, code):
        return self.abs[code]

    def _apply(self, event):
        if event.type == KEY:
            if event.value and event.code not in self.active:
                self.active.append(event.code)
            elif not event.value and event.code in self.active:
                self.active.remove(event.code)
        elif event.type == ABS:
            self.abs[event.code] = self.abs[event.code]._replace(value=event.value)

    async def _read(self):
        for event in self.events:
            if isinstance(event, Pause):
                await asyncio.sleep(event.seconds)
                continue
            if isinstance(event, Lost):
                self._apply(event.event)
                continue
            self._apply(event)
            yield event
        if self.then == "unplug":
            await asyncio.sleep(0)  # a busy reconnect loop then fails the test instead of hanging it
            raise OSError(19, "No such device")
        if self.then == "crash":
            await asyncio.sleep(0)
            raise RuntimeError("boom")
        await asyncio.Event().wait()

    def async_read_loop(self):
        return self._read()

    def close(self):
        self.closed = True

    def upload_effect(self, effect):
        if self.upload_error is not None:
            raise self.upload_error
        self.uploaded_ids.append(effect.id)
        return 0

    def write(self, etype, code, value):
        if self.write_error is not None:
            raise self.write_error
        self.writes.append((etype, code, value))


async def cancel(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def started(dev):
    """Return a pad connected to ``dev`` and its run() task."""
    pad = XboxController(find_device=lambda: dev)
    task = asyncio.create_task(pad.run())
    await asyncio.sleep(0.01)
    assert pad.connected
    return pad, task


def test_name_of_uses_first_alias():
    keys = ecodes.bytype[KEY]
    assert name_of(keys, BTN_SOUTH) == "BTN_A"
    assert name_of(ecodes.ABS, ABS_X) == "ABS_X"
    assert name_of(keys, 99999) == 99999


def test_normalize_sticks_and_triggers():
    dev = FakeDevice()
    assert normalize(dev, ABS_X, 32767) == 1.0
    assert normalize(dev, ABS_X, -32768) == -1.0
    assert normalize(dev, ABS_X, 2000) == 0.0  # inside the 10 % deadzone
    assert normalize(dev, ABS_Z, 255) == 1.0
    assert normalize(dev, ABS_Z, 0) == 0.0


def test_state_filled_on_connect():
    dev = FakeDevice(active=[BTN_SOUTH], x=32767)
    changes = []

    async def scenario():
        pad = XboxController(lambda n, v: changes.append((n, v)), find_device=lambda: dev)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.01)
        assert pad.connected
        assert pad.state == {"BTN_A": True, "BTN_B": False, "ABS_X": 1.0, "ABS_Z": 0.0}
        # A reader that takes a missing name as neutral sees only these change.
        assert changes == [("BTN_A", True), ("ABS_X", 1.0)]
        await cancel(task)

    asyncio.run(scenario())


def test_values_held_on_reconnect_call_on_change():
    # A queue fed by on_change must learn that the stick is deflected again.
    dev1 = FakeDevice(then="unplug", x=32767)
    dev2 = FakeDevice(active=[BTN_SOUTH], x=32767)
    devices = iter([dev1, dev2])
    changes = []

    async def scenario():
        pad = XboxController(
            lambda n, v: changes.append((n, v)),
            find_device=lambda: next(devices, None),
            retry_interval=0.01,
        )
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)
        assert pad.connected  # dev2
        assert changes == [("ABS_X", 1.0), ("ABS_X", 0.0), ("BTN_A", True), ("ABS_X", 1.0)]
        await cancel(task)

    asyncio.run(scenario())


def test_events_update_state_and_call_on_change():
    dev = FakeDevice([ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 32767), ev(ABS, ABS_X, 32767)])
    changes = []

    async def scenario():
        pad = XboxController(lambda n, v: changes.append((n, v)), find_device=lambda: dev)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.01)
        assert pad.state["BTN_A"] is True
        assert pad.state["ABS_X"] == 1.0
        assert changes == [("BTN_A", True), ("ABS_X", 1.0)]
        await cancel(task)

    asyncio.run(scenario())


def test_key_repeat_counts_as_pressed():
    dev = FakeDevice([ev(KEY, BTN_SOUTH, 1), ev(KEY, BTN_SOUTH, 2)])  # 2 = autorepeat
    changes = []

    async def scenario():
        pad = XboxController(lambda n, v: changes.append((n, v)), find_device=lambda: dev)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.01)
        assert pad.state["BTN_A"] is True
        assert changes == [("BTN_A", True)]
        await cancel(task)

    asyncio.run(scenario())


def test_disconnect_resets_to_neutral_and_reconnects():
    dev1 = FakeDevice([ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 32767)], then="unplug")
    dev2 = FakeDevice()
    devices = iter([dev1, None, dev2])
    changes, seen = [], []

    async def scenario():
        def find():
            seen.append((pad.connected, pad.state))  # what a reader sees at each search
            return next(devices, None)

        pad = XboxController(
            lambda n, v: changes.append((n, v)), find_device=find, retry_interval=0.01
        )
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.1)
        assert dev1.closed
        assert seen[1] == (False, NEUTRAL)  # first search after dev1 dropped
        assert changes == [("BTN_A", True), ("ABS_X", 1.0), ("BTN_A", False), ("ABS_X", 0.0)]
        assert pad.connected  # dev2
        await cancel(task)

    asyncio.run(scenario())


def test_no_controller_logged_once(caplog):
    caplog.set_level(logging.INFO)
    calls = []

    async def scenario():
        pad = XboxController(find_device=lambda: calls.append(1), retry_interval=0.01)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)
        await cancel(task)

    asyncio.run(scenario())
    assert len(calls) >= 3
    assert caplog.text.count("No controller found") == 1


def test_failing_device_does_not_busy_loop():
    calls = []

    def find():
        calls.append(1)
        return FakeDevice(then="unplug")

    async def scenario():
        pad = XboxController(find_device=find, retry_interval=0.02)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.1)
        await cancel(task)

    asyncio.run(scenario())
    assert 2 <= len(calls) <= 6


def test_cancel_closes_device_and_resets_state():
    dev = FakeDevice([ev(KEY, BTN_SOUTH, 1)])

    async def scenario():
        pad = XboxController(find_device=lambda: dev)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.01)
        assert pad.state["BTN_A"] is True
        await cancel(task)
        assert dev.closed
        assert not pad.connected
        assert pad.state == NEUTRAL

    asyncio.run(scenario())


def test_find_controller_skips_vanished_device(monkeypatch):
    def vanished(path):
        raise OSError(19, "No such device")

    monkeypatch.setattr(xc, "list_devices", lambda: ["/dev/input/event99"])
    monkeypatch.setattr(xc, "InputDevice", vanished)
    assert find_controller() is None


def test_rumble_reuses_effect_slot():
    dev = FakeDevice(ff=True)

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()
        pad.rumble(strong=1.0)
        await cancel(task)

    asyncio.run(scenario())
    assert dev.uploaded_ids == [-1, 0]  # the second upload updates slot 0
    assert dev.writes == [(ecodes.EV_FF, 0, 1)] * 2


def test_rumble_uses_new_slot_after_reconnect():
    dev1 = FakeDevice(ff=True, then="unplug")
    dev2 = FakeDevice(ff=True)
    devices = iter([dev1, dev2])

    async def scenario():
        pad = XboxController(find_device=lambda: next(devices, None), retry_interval=0.01)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0)  # connected to dev1
        pad.rumble()
        await asyncio.sleep(0.05)  # dev1 dropped, connected to dev2
        assert pad.connected
        pad.rumble()
        await cancel(task)

    asyncio.run(scenario())
    assert dev1.uploaded_ids == [-1]
    assert dev2.uploaded_ids == [-1]  # slot 0 belonged to dev1


def test_rumble_error_is_logged_not_a_disconnect(caplog):
    dev = FakeDevice(ff=True)
    dev.upload_error = OSError(28, "No space left on device")

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()  # must not raise
        await asyncio.sleep(0.01)
        assert pad.connected
        assert not task.done()
        await cancel(task)

    asyncio.run(scenario())
    assert "Rumble failed" in caplog.text


def test_rumble_noop_when_disconnected_or_no_ff():
    XboxController().rumble()  # never connected: no error
    dev = FakeDevice(ff=False)

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()
        await cancel(task)

    asyncio.run(scenario())
    assert dev.uploaded_ids == []
    assert dev.writes == []


def test_dropped_events_resync_state_from_device():
    # The kernel queue overflowed: the release of A and the return of the stick
    # were lost. Events up to the next SYN_REPORT are incomplete and ignored,
    # then the state is re-read from the device (A and the stick released, B held).
    dev = FakeDevice([
        ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 32767), ev(SYN, ecodes.SYN_REPORT, 0),
        Lost(ev(KEY, BTN_SOUTH, 0)), Lost(ev(ABS, ABS_X, 0)), Lost(ev(SYN, ecodes.SYN_REPORT, 0)),
        ev(SYN, ecodes.SYN_DROPPED, 0),
        ev(KEY, BTN_EAST, 1),  # partial packet, must be ignored
        ev(SYN, ecodes.SYN_REPORT, 0),
    ])
    changes = []

    async def scenario():
        pad = XboxController(lambda n, v: changes.append((n, v)), find_device=lambda: dev)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.01)
        assert pad.connected
        assert pad.state == dict(NEUTRAL, BTN_B=True)
        # B comes from the re-read (in device order, after A), not from its event.
        assert changes == [
            ("BTN_A", True), ("ABS_X", 1.0),
            ("BTN_A", False), ("BTN_B", True), ("ABS_X", 0.0),
        ]
        await cancel(task)

    asyncio.run(scenario())


def test_cyclic_resync_corrects_lost_events_and_logs_once(caplog):
    # A stick flicked fast: its return to center and the release of A never
    # arrive as events, but the device reports them; the next resync fixes both.
    dev = FakeDevice([
        ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 32767), ev(SYN, ecodes.SYN_REPORT, 0),
        Lost(ev(KEY, BTN_SOUTH, 0)), Lost(ev(ABS, ABS_X, 0)), Lost(ev(SYN, ecodes.SYN_REPORT, 0)),
    ])
    changes = []

    async def scenario():
        pad = XboxController(
            lambda n, v: changes.append((n, v)), find_device=lambda: dev, resync_interval=0.01
        )
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)
        assert pad.connected
        assert pad.state == NEUTRAL
        await cancel(task)

    asyncio.run(scenario())
    assert changes == [("BTN_A", True), ("ABS_X", 1.0), ("BTN_A", False), ("ABS_X", 0.0)]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == ["BTN_A was True, the controller reports False: event lost, corrected"]


def test_cyclic_resync_changes_nothing_without_lost_events(caplog):
    dev = FakeDevice([
        ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 20000), ev(ABS, ABS_Z, 128),
        ev(SYN, ecodes.SYN_REPORT, 0),
    ])
    changes = []

    async def scenario():
        pad = XboxController(
            lambda n, v: changes.append((n, v)), find_device=lambda: dev, resync_interval=0.005
        )
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)  # ~10 resyncs
        await cancel(task)

    asyncio.run(scenario())
    assert changes == [
        ("BTN_A", True), ("ABS_X", 0.61), ("ABS_Z", 0.502),  # the events
        ("BTN_A", False), ("ABS_X", 0.0), ("ABS_Z", 0.0),  # the reset on cancel
    ]
    assert "event lost" not in caplog.text


def test_value_differing_at_one_resync_only_is_not_corrected(caplog):
    # The kernel updates a value a moment before its event can be read. A resync
    # in between must not call that a lost event: the event is on its way.
    dev = FakeDevice([
        Lost(ev(ABS, ABS_X, 32767)),  # the device already reports it ...
        Pause(0.07),  # ... over one resync (at 0.05) ...
        ev(ABS, ABS_X, 32767), ev(SYN, ecodes.SYN_REPORT, 0),  # ... then it arrives
    ])

    async def scenario():
        pad = XboxController(find_device=lambda: dev, resync_interval=0.05)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.15)
        assert pad.state["ABS_X"] == 1.0
        await cancel(task)

    asyncio.run(scenario())
    assert "event lost" not in caplog.text


def test_event_after_many_resyncs_is_not_lost():
    # The read waiting for the next event must survive every resync timeout.
    dev = FakeDevice([Pause(0.05), ev(KEY, BTN_SOUTH, 1), ev(SYN, ecodes.SYN_REPORT, 0)])

    async def scenario():
        pad = XboxController(find_device=lambda: dev, resync_interval=0.005)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.1)
        assert pad.state["BTN_A"] is True
        await cancel(task)

    asyncio.run(scenario())


def test_failing_on_change_does_not_leave_values_after_disconnect(caplog):
    def on_change(name, value):
        if not value:  # fails on every reset to neutral
            raise RuntimeError("consumer bug")

    dev = FakeDevice([ev(KEY, BTN_SOUTH, 1), ev(ABS, ABS_X, 32767)], then="unplug")
    devices = iter([dev])

    async def scenario():
        pad = XboxController(
            on_change, find_device=lambda: next(devices, None), retry_interval=0.01
        )
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)
        assert not pad.connected
        assert pad.state == NEUTRAL
        assert not task.done()
        await cancel(task)

    asyncio.run(scenario())
    assert "consumer bug" in caplog.text


def test_unexpected_error_reconnects_instead_of_stopping(caplog):
    dev1 = FakeDevice([ev(KEY, BTN_SOUTH, 1)], then="crash")
    dev2 = FakeDevice()
    devices = iter([dev1, dev2])

    async def scenario():
        pad = XboxController(find_device=lambda: next(devices, None), retry_interval=0.01)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0.05)
        assert dev1.closed
        assert pad.connected  # dev2
        assert not task.done()
        await cancel(task)

    asyncio.run(scenario())
    assert "boom" in caplog.text


def test_rumble_on_read_only_device_does_not_raise(caplog):
    dev = FakeDevice(ff=True)
    # What evdev raises from write() when the node could only be opened read-only.
    dev.write_error = EvdevError("Cannot write to device")

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()  # must not raise
        await cancel(task)

    asyncio.run(scenario())
    assert "Rumble failed" in caplog.text


def test_stop_rumble_stops_the_effect_that_is_playing():
    dev = FakeDevice(ff=True)

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()
        pad.stop_rumble()
        await cancel(task)

    asyncio.run(scenario())
    assert dev.writes == [(ecodes.EV_FF, 0, 1), (ecodes.EV_FF, 0, 0)]


def test_stop_rumble_noop_when_disconnected_or_nothing_uploaded():
    XboxController().stop_rumble()  # never connected: no error
    dev = FakeDevice(ff=True)

    async def scenario():
        pad, task = await started(dev)
        pad.stop_rumble()  # no effect uploaded on this device yet
        await cancel(task)

    asyncio.run(scenario())
    assert dev.writes == []


def test_stop_rumble_error_is_logged_not_raised(caplog):
    dev = FakeDevice(ff=True)

    async def scenario():
        pad, task = await started(dev)
        pad.rumble()
        dev.write_error = OSError(19, "No such device")
        pad.stop_rumble()  # must not raise
        await cancel(task)

    asyncio.run(scenario())
    assert "Rumble failed" in caplog.text


def test_rumble_failure_logged_once_per_connection(caplog):
    # The gateway restarts the effect every half second while the PLC asks for
    # rumble; a node that can't rumble must not flood the journal.
    dev1 = FakeDevice(ff=True, then="unplug")
    dev2 = FakeDevice(ff=True)
    for dev in (dev1, dev2):
        dev.upload_error = OSError(28, "No space left on device")
    devices = iter([dev1, dev2])

    async def scenario():
        pad = XboxController(find_device=lambda: next(devices, None), retry_interval=0.01)
        task = asyncio.create_task(pad.run())
        await asyncio.sleep(0)  # connected to dev1
        for _ in range(3):
            pad.rumble()
        await asyncio.sleep(0.05)  # dev1 dropped, connected to dev2
        assert pad.connected
        pad.rumble()
        pad.rumble()
        await cancel(task)

    asyncio.run(scenario())
    assert caplog.text.count("Rumble failed") == 2  # once for dev1, once for dev2


class ListedDevice:
    """An input device as find_controller / list_controllers see it."""

    def __init__(self, path, name, gamepad):
        self.path, self.name, self.gamepad = path, name, gamepad
        self.closed = False

    def capabilities(self, verbose=False, absinfo=True):
        return {KEY: [BTN_SOUTH] if self.gamepad else [ecodes.KEY_A]}

    def close(self):
        self.closed = True


def listed(monkeypatch, *devices):
    """Make list_devices() / InputDevice() see ``devices``; None = vanished."""
    by_path = {f"/dev/input/event{i}": d for i, d in enumerate(devices)}
    opened = []

    def open_device(path):
        opened.append(path)
        if by_path[path] is None:
            raise OSError(19, "No such device")
        return by_path[path]

    monkeypatch.setattr(xc, "list_devices", lambda: list(by_path))
    monkeypatch.setattr(xc, "InputDevice", open_device)
    return opened


def test_list_controllers_lists_every_gamepad_in_search_order(monkeypatch):
    pad1 = ListedDevice("/dev/input/event0", "Logitech Gamepad F710", gamepad=True)
    keyboard = ListedDevice("/dev/input/event1", "Keyboard", gamepad=False)
    pad2 = ListedDevice("/dev/input/event3", "Xbox Wireless Controller", gamepad=True)
    listed(monkeypatch, pad1, keyboard, None, pad2)
    assert list_controllers() == [
        ("/dev/input/event0", "Logitech Gamepad F710"),
        ("/dev/input/event3", "Xbox Wireless Controller"),
    ]
    assert pad1.closed and keyboard.closed and pad2.closed  # listing keeps nothing open


def test_find_controller_picks_the_first_listed_gamepad(monkeypatch):
    keyboard = ListedDevice("/dev/input/event0", "Keyboard", gamepad=False)
    pad1 = ListedDevice("/dev/input/event1", "Logitech Gamepad F710", gamepad=True)
    pad2 = ListedDevice("/dev/input/event2", "Xbox Wireless Controller", gamepad=True)
    opened = listed(monkeypatch, keyboard, pad1, pad2)
    assert find_controller() is pad1
    assert keyboard.closed
    assert not pad1.closed  # the caller reads from it
    assert opened == ["/dev/input/event0", "/dev/input/event1"]  # stops at the first gamepad
