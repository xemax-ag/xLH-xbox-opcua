#!/usr/bin/env python3
"""Find where a stick that snapped back loses its center position.

Prints every axis event of the first controller as the kernel delivers it
(raw value, scaled value, ms since the previous axis event). When the
controller has been quiet for QUIET_S, it prints for every axis that is not
at rest what the kernel reports and what the gateway's reader
(XboxController) has:

    KERNEL OFF CENTER  the kernel itself never got the center position: the
                       controller / radio / driver lost or never sent it.
    READER MISMATCH    the kernel has it, but XboxController.state doesn't.

Only reads the controller, so it can run while the gateway service runs.
Run on the Pi:  make trace   (or: uv run python tools/trace_axes.py), Ctrl+C to stop.
"""

import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from evdev import ecodes

from xbox_controller import XboxController, find_controller, name_of, normalize

QUIET_S = 0.5  # longer than the reader's resync needs (2 x RESYNC_INTERVAL_S)
_BUS = {0x03: "USB", 0x05: "Bluetooth"}


def _describe(dev) -> None:
    bus = _BUS.get(dev.info.bustype, f"0x{dev.info.bustype:02x}")
    print(f"{dev.name} ({dev.path}), bus {bus}, phys {dev.phys!r}")
    for code in dev.capabilities(absinfo=False).get(ecodes.EV_ABS, []):
        info = dev.absinfo(code)
        print(
            f"  {name_of(ecodes.ABS, code):10} min {info.min:6} max {info.max:6}"
            f" fuzz {info.fuzz:4} flat {info.flat:5}"
        )


def _check(dev, pad: XboxController, t: float) -> None:
    """Compare kernel and reader for every axis after the controller went quiet."""
    state = pad.state
    lines = []
    for code in dev.capabilities(absinfo=False).get(ecodes.EV_ABS, []):
        name = name_of(ecodes.ABS, code)
        raw = dev.absinfo(code).value
        kernel = normalize(dev, code, raw)
        reader = state.get(name)
        if kernel != 0.0:
            lines.append(f"  {name:10} KERNEL OFF CENTER: raw {raw}, {kernel:+.3f}")
        elif reader != kernel:
            lines.append(
                f"  {name:10} READER MISMATCH: kernel {kernel:+.3f}, reader {reader!r}"
            )
    print(
        f"{t:9.3f}  quiet {QUIET_S} s: "
        + ("all axes at rest" if not lines else "NOT at rest")
    )
    for line in lines:
        print(line)


async def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)  # live output also through `| tee file`
    dev = find_controller()
    if dev is None:
        sys.exit(
            "No controller found (reading /dev/input/event* needs e.g. the 'input' group)"
        )
    _describe(dev)
    print("Flick a stick and let it snap back; Ctrl+C to stop.\n")

    logging.basicConfig(
        level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    pad = XboxController()  # opens the same controller a second time, like the gateway
    reader = asyncio.create_task(pad.run())

    events = dev.async_read_loop()
    next_event = None
    t0 = last_abs = None
    moved = False
    try:
        while True:
            if next_event is None:
                next_event = asyncio.ensure_future(anext(events))
            # asyncio.wait leaves the read running on a timeout, so no event is lost.
            await asyncio.wait({next_event}, timeout=QUIET_S)
            if not next_event.done():
                if moved:
                    moved = False
                    _check(dev, pad, time.time() - t0)  # event times are wall-clock
                continue
            event = next_event.result()
            next_event = None
            t = event.timestamp()
            t0 = t if t0 is None else t0
            if event.type == ecodes.EV_ABS:
                moved = True
                gap = "" if last_abs is None else f"+{(t - last_abs) * 1000:6.1f} ms"
                last_abs = t
                print(
                    f"{t - t0:9.3f}  {name_of(ecodes.ABS, event.code):10}"
                    f" raw {event.value:6}  {normalize(dev, event.code, event.value):+.3f}  {gap}"
                )
            elif event.type == ecodes.EV_SYN and event.code == ecodes.SYN_DROPPED:
                print(
                    f"{t - t0:9.3f}  SYN_DROPPED: kernel queue overflowed, events lost"
                )
    finally:
        reader.cancel()
        dev.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
