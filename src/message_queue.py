"""FIFO of controller changes between the Xbox reader and the PLC exchange.

``XboxController`` calls ``put`` (its ``on_change``) for every change; the
gateway takes one batch per PLC write. The PLC only sees whole arrays, one per
cycle, so a button that changes twice within a cycle (a short tap) would never
show up in a snapshot of the controller state. Here every press and every
release gets a write of its own: a batch ends before a button's second change.
Axes are continuous values, so a batch keeps only the last value of each.

The queue holds the batches themselves, one per write still to come: a change
goes into the newest batch, or starts a new one if it is a button that already
changed there. So ``maxsize`` limits the writes waiting (presses and releases),
and moving sticks alone never fill it. When a new batch doesn't fit, the queue
overflows: everything waiting is dropped and further changes are ignored until
``clear()``; the gateway then takes the current state from the controller
instead. Taps are lost then, but no button can stay stuck in a wrong state,
as it could if just the newest change (a release, say) were dropped.

Everything runs in the event loop thread (on_change is called from the reader
task), so no locking is needed.
"""

import logging
from collections import deque

from xbox_controller import Value

log = logging.getLogger(__name__)


class MessageQueue:
    """Batches of changes ``name -> value``, one per write still to come, oldest first."""

    def __init__(self, maxsize: int) -> None:
        if maxsize < 1:
            raise ValueError(f"maxsize must be at least 1, got {maxsize}")
        self.maxsize = maxsize  # batches (writes) that may wait
        self._batches: deque[dict[str, Value]] = deque()
        self.overflowed = False  # changes were dropped; cleared by clear()

    def __len__(self) -> int:
        """Batches waiting."""
        return len(self._batches)

    def put(self, name: str, value: Value) -> None:
        """Add a change; usable as XboxController's on_change. Ignored after
        an overflow, until clear()."""
        if self.overflowed:
            return
        newest = self._batches[-1] if self._batches else None
        if newest is not None and not (isinstance(value, bool) and name in newest):
            newest[name] = value
            return
        if len(self._batches) >= self.maxsize:
            self._batches.clear()
            self.overflowed = True
            log.warning(
                "Message queue full (%d writes waiting), changes dropped; "
                "the PLC gets the current controller state",
                self.maxsize,
            )
            return
        self._batches.append({name: value})

    def take_batch(self) -> dict[str, Value]:
        """Remove and return the changes for the next write; empty when none wait."""
        return self._batches.popleft() if self._batches else {}

    def clear(self) -> None:
        """Drop every waiting change and accept new ones again after an overflow."""
        self._batches.clear()
        self.overflowed = False
