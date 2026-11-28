#!/usr/bin/env python3
"""
Xbox controller interface for Linux using python-evdev.

Install (Debian):  sudo apt install python3-evdev evtest
Run:               python3 xbox_controller.py

Works with Xbox 360 / One / Series controllers over USB (xpad driver)
or Bluetooth (xpadneo recommended). Reconnects automatically.
"""
import time
from evdev import InputDevice, list_devices, ecodes, ff

DEADZONE = 0.10  # ignore stick noise below 10%


def find_controller():
    """Return the first input device that looks like a gamepad."""
    for path in list_devices():
        dev = InputDevice(path)
        keys = dev.capabilities().get(ecodes.EV_KEY, [])
        if ecodes.BTN_SOUTH in keys:  # BTN_SOUTH == "A" button
            return dev
        dev.close()
    return None


def normalize(dev, code, value):
    """Scale a raw axis value to -1..1 (sticks) or 0..1 (triggers)."""
    info = dev.absinfo(code)
    lo, hi = info.min, info.max
    if lo < 0:  # centered axis (sticks, d-pad)
        v = value / (hi if value >= 0 else -lo)
        return 0.0 if abs(v) < DEADZONE else round(v, 3)
    return round((value - lo) / (hi - lo), 3)  # trigger


def rumble(dev, strong=0.7, weak=0.3, ms=300):
    """Vibrate the controller (needs a driver with force feedback)."""
    if ecodes.EV_FF not in dev.capabilities():
        return
    effect = ff.Effect(
        ecodes.FF_RUMBLE, -1, 0,
        ff.Trigger(0, 0),
        ff.Replay(ms, 0),
        ff.EffectType(ff_rumble_effect=ff.Rumble(
            strong_magnitude=int(strong * 0xFFFF),
            weak_magnitude=int(weak * 0xFFFF))),
    )
    effect_id = dev.upload_effect(effect)
    dev.write(ecodes.EV_FF, effect_id, 1)


def name_of(table, code):
    n = table.get(code, code)
    return n[0] if isinstance(n, list) else n  # some codes have aliases


def run(dev):
    print(f"Connected: {dev.name} ({dev.path})")
    state = {}
    for event in dev.read_loop():
        if event.type == ecodes.EV_KEY:
            # Includes KEY_* codes too (e.g. the Series X|S Share button).
            # Check which of BTN_NORTH/BTN_WEST is X vs Y with `evtest`.
            btn = name_of(ecodes.bytype[ecodes.EV_KEY], event.code)
            pressed = event.value == 1
            state[btn] = pressed
            print(f"{btn:12} {'pressed' if pressed else 'released'}")
            if btn == "BTN_A" and pressed:  # demo: rumble on A
                rumble(dev)
        elif event.type == ecodes.EV_ABS:
            axis = name_of(ecodes.ABS, event.code)
            value = normalize(dev, event.code, event.value)
            if state.get(axis) != value:
                state[axis] = value
                print(f"{axis:12} {value:+.3f}")


def main():
    while True:
        dev = find_controller()
        if dev is None:
            print("No controller found, retrying...")
            time.sleep(2)
            continue
        try:
            run(dev)
        except OSError:  # unplugged / Bluetooth dropped
            print("Controller disconnected.")
            time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
