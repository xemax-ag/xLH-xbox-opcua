#!/usr/bin/env python3
"""
Xbox controller reader for Linux, using python-evdev with asyncio.

``XboxController.run()`` is a coroutine: it finds the first gamepad, keeps
``state`` up to date from its events and reconnects after an unplug or a
dropped Bluetooth link. Other tasks read ``connected`` and ``state`` at any
time. While no controller is connected every value is neutral (buttons False,
axes 0.0), so a stick held when the link drops never stays deflected.

Works with Xbox 360 / One / Series controllers over USB (xpad driver) or
Bluetooth (xpadneo recommended), and with XInput pads like the Logitech F710.

Run:    uv run python src/xbox_controller.py   (prints every change)
List:   uv run python src/xbox_controller.py --list   (or: make controllers)
Debug:  sudo apt install evtest
"""
import asyncio
import logging
from collections.abc import Callable, Iterator

from evdev import EvdevError, InputDevice, ecodes, ff, list_devices

log = logging.getLogger(__name__)

DEADZONE = 0.10  # ignore stick noise below 10%

Value = bool | float  # buttons: pressed; axes: -1..1 (sticks, d-pad) or 0..1 (triggers)


def _gamepads() -> Iterator[InputDevice]:
    """Yield every input device that looks like a gamepad, open, in search order.

    Only devices the user may read are listed (list_devices() skips the rest).
    """
    for path in list_devices():
        try:
            dev = InputDevice(path)
        except OSError:  # unplugged between listing and opening
            continue
        keys = dev.capabilities(absinfo=False).get(ecodes.EV_KEY, [])
        if ecodes.BTN_SOUTH in keys:  # BTN_SOUTH == "A" button
            yield dev
        else:
            dev.close()


def find_controller() -> InputDevice | None:
    """Return the first input device that looks like a gamepad."""
    return next(_gamepads(), None)


def list_controllers() -> list[tuple[str, str]]:
    """Return (path, name) of every gamepad; the first is the one find_controller() picks."""
    found = []
    for dev in _gamepads():
        found.append((dev.path, dev.name))
        dev.close()
    return found


def normalize(dev, code, value):
    """Scale a raw axis value to -1..1 (sticks) or 0..1 (triggers)."""
    info = dev.absinfo(code)
    lo, hi = info.min, info.max
    if lo < 0:  # centered axis (sticks, d-pad)
        v = value / (hi if value >= 0 else -lo)
        return 0.0 if abs(v) < DEADZONE else round(v, 3)
    return round((value - lo) / (hi - lo), 3)  # trigger


def name_of(table, code):
    n = table.get(code, code)
    return n[0] if isinstance(n, (list, tuple)) else n  # some codes have aliases


class XboxController:
    """Keeps the state of the first gamepad found up to date; run() as an asyncio task.

    ``state`` maps evdev names ("BTN_A", "ABS_X"; first alias for aliased codes)
    to their values. ``on_change(name, value)`` is called for every value an
    event or a disconnect changes, not for the values read on connect; an
    exception it raises is logged and does not stop the reader.
    Buttons such as X/Y show up as BTN_NORTH/BTN_WEST; check which is which with `evtest`.
    """

    def __init__(
        self,
        on_change: Callable[[str, Value], None] | None = None,
        *,
        find_device: Callable[[], InputDevice | None] = find_controller,
        retry_interval: float = 2.0,
    ) -> None:
        self.on_change = on_change
        self.find_device = find_device
        self.retry_interval = retry_interval  # seconds between searches / after a drop
        self._dev: InputDevice | None = None
        self._state: dict[str, Value] = {}
        self._ff_id: int | None = None  # force-feedback slot of the open device
        self._ff_failed = False  # a rumble failure on the open device was logged

    @property
    def connected(self) -> bool:
        """True while a controller is open."""
        return self._dev is not None

    @property
    def state(self) -> dict[str, Value]:
        """A copy of the current values; neutral while disconnected."""
        return dict(self._state)

    def rumble(self, strong: float = 0.7, weak: float = 0.3, ms: int = 300) -> None:
        """Vibrate the controller for ``ms``; a new call restarts it. Does nothing
        while disconnected or without force feedback; a failure is logged (once
        per connection), never raised."""
        dev = self._dev
        if dev is None or ecodes.EV_FF not in dev.capabilities(absinfo=False):
            return
        effect = ff.Effect(
            ecodes.FF_RUMBLE, -1 if self._ff_id is None else self._ff_id, 0,
            ff.Trigger(0, 0),
            ff.Replay(ms, 0),
            ff.EffectType(ff_rumble_effect=ff.Rumble(
                strong_magnitude=int(strong * 0xFFFF),
                weak_magnitude=int(weak * 0xFFFF))),
        )
        try:
            # Uploading with the id of the last upload updates that slot in place;
            # a new slot per call would run out after ~16 calls (xpad).
            self._ff_id = dev.upload_effect(effect)
            dev.write(ecodes.EV_FF, self._ff_id, 1)
        except (OSError, EvdevError) as e:  # EvdevError: node opened read-only
            self._rumble_failed(e)

    def stop_rumble(self) -> None:
        """Stop the vibration started by rumble(). Does nothing while disconnected
        or before the first rumble(); a failure is logged, never raised."""
        dev, ff_id = self._dev, self._ff_id
        if dev is None or ff_id is None:
            return
        try:
            dev.write(ecodes.EV_FF, ff_id, 0)
        except (OSError, EvdevError) as e:
            self._rumble_failed(e)

    def _rumble_failed(self, error: Exception) -> None:
        # Callers may retry every few hundred ms; don't flood the log.
        if not self._ff_failed:
            self._ff_failed = True
            log.warning("Rumble failed: %s", error)

    async def run(self) -> None:
        """Find, read and re-find the controller until cancelled."""
        searching_logged = False
        while True:
            dev = self.find_device()
            if dev is None:
                if not searching_logged:
                    searching_logged = True
                    log.info("No controller found, retrying every %.1f s", self.retry_interval)
                await asyncio.sleep(self.retry_interval)
                continue
            searching_logged = False
            self._dev = dev
            try:
                self._state = self._read_all(dev)
                log.info("Connected: %s (%s)", dev.name, dev.path)
                # The kernel queue overflowed (event loop stalled): events up to the
                # next SYN_REPORT are incomplete, then re-read the device, since a
                # lost release would otherwise stay in the state.
                dropped = False
                async for event in dev.async_read_loop():
                    if event.type == ecodes.EV_SYN:
                        if event.code == ecodes.SYN_DROPPED:
                            dropped = True
                        elif event.code == ecodes.SYN_REPORT and dropped:
                            dropped = False
                            for name, value in self._read_all(dev).items():
                                self._set(name, value)
                    elif dropped:
                        pass
                    elif event.type == ecodes.EV_KEY:
                        # Includes KEY_* codes too (e.g. the Series X|S Share button).
                        name = name_of(ecodes.bytype[ecodes.EV_KEY], event.code)
                        self._set(name, event.value != 0)  # 1 = press, 2 = autorepeat
                    elif event.type == ecodes.EV_ABS:
                        name = name_of(ecodes.ABS, event.code)
                        self._set(name, normalize(dev, event.code, event.value))
            except OSError:  # unplugged / Bluetooth dropped
                log.info("Controller disconnected")
            except Exception:  # noqa: BLE001  # a reader that stops for good is worse
                log.exception("Controller reader failed, reconnecting")
            finally:  # also on cancellation
                self._close()
            # A stale device node can fail again at once; don't spin on it.
            await asyncio.sleep(self.retry_interval)

    def _read_all(self, dev: InputDevice) -> dict[str, Value]:
        """Return the current value of every button and axis the device reports."""
        caps = dev.capabilities(absinfo=False)
        active = set(dev.active_keys())
        keys = ecodes.bytype[ecodes.EV_KEY]
        state: dict[str, Value] = {
            name_of(keys, code): code in active for code in caps.get(ecodes.EV_KEY, [])
        }
        for code in caps.get(ecodes.EV_ABS, []):
            state[name_of(ecodes.ABS, code)] = normalize(dev, code, dev.absinfo(code).value)
        return state

    def _set(self, name: str, value: Value) -> None:
        if name in self._state and self._state[name] == value:
            return
        self._state[name] = value
        if self.on_change is not None:
            try:
                self.on_change(name, value)
            except Exception:  # noqa: BLE001  # must not stop the reader or the reset
                log.exception("on_change(%r, %r) failed", name, value)

    def _close(self) -> None:
        """Close the device and set every value to neutral."""
        dev, self._dev = self._dev, None
        self._ff_id = None  # slots belong to the device that was open
        self._ff_failed = False
        if dev is not None:
            dev.close()
        for name, value in list(self._state.items()):
            self._set(name, False if isinstance(value, bool) else 0.0)


def _print_controllers() -> None:
    controllers = list_controllers()
    if not controllers:
        print("No controller found (reading /dev/input/event* needs e.g. the 'input' group)")
    for i, (path, name) in enumerate(controllers):
        print(f"{path:20} {name}" + ("   <- used by the gateway" if i == 0 else ""))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Print every button / axis change of the first controller; rumble on A."
    )
    parser.add_argument("--list", action="store_true", help="list the available controllers and exit")
    if parser.parse_args().list:
        _print_controllers()
        raise SystemExit

    # Demo: print every change, rumble on A.
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    def on_change(name: str, value: Value) -> None:
        if isinstance(value, bool):
            print(f"{name:12} {'pressed' if value else 'released'}")
        else:
            print(f"{name:12} {value:+.3f}")
        if name == "BTN_A" and value is True:
            pad.rumble()

    pad = XboxController(on_change)
    try:
        asyncio.run(pad.run())
    except KeyboardInterrupt:
        pass
