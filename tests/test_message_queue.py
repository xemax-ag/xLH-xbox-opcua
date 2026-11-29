"""Tests for the FIFO of controller changes between the reader and the gateway."""

import logging

import pytest

from message_queue import MessageQueue


def queued(*changes, maxsize=10):
    queue = MessageQueue(maxsize)
    for name, value in changes:
        queue.put(name, value)
    return queue


def test_take_batch_returns_queued_changes():
    queue = queued(("BTN_A", True), ("ABS_X", 0.5))
    assert queue.take_batch() == {"BTN_A": True, "ABS_X": 0.5}
    assert queue.take_batch() == {}


def test_take_batch_of_empty_queue_is_empty():
    assert MessageQueue(10).take_batch() == {}


def test_press_and_release_come_in_separate_batches():
    # A tap shorter than one cycle: the PLC must see TRUE in one write, FALSE in the next.
    queue = queued(("BTN_A", True), ("BTN_A", False))
    assert queue.take_batch() == {"BTN_A": True}
    assert queue.take_batch() == {"BTN_A": False}
    assert queue.take_batch() == {}


def test_double_tap_gives_four_batches():
    queue = queued(("BTN_A", True), ("BTN_A", False), ("BTN_A", True), ("BTN_A", False))
    assert [queue.take_batch() for _ in range(5)] == [
        {"BTN_A": True}, {"BTN_A": False}, {"BTN_A": True}, {"BTN_A": False}, {},
    ]


def test_axis_keeps_its_last_value_of_the_batch():
    queue = queued(("ABS_X", 0.2), ("ABS_X", 0.5), ("ABS_X", 0.9))
    assert queue.take_batch() == {"ABS_X": 0.9}


def test_changes_after_a_split_stay_behind_it():
    # The stick moved back after the release; that must not reach the PLC
    # together with the press.
    queue = queued(("BTN_A", True), ("ABS_X", 0.5), ("BTN_A", False), ("ABS_X", 0.0))
    assert queue.take_batch() == {"BTN_A": True, "ABS_X": 0.5}
    assert queue.take_batch() == {"BTN_A": False, "ABS_X": 0.0}


def test_different_buttons_share_a_batch():
    queue = queued(("BTN_A", True), ("BTN_B", True), ("BTN_B", False))
    assert queue.take_batch() == {"BTN_A": True, "BTN_B": True}
    assert queue.take_batch() == {"BTN_B": False}


def test_clear_drops_every_waiting_batch():
    queue = queued(("BTN_A", True), ("BTN_A", False), ("BTN_B", True))
    queue.clear()
    assert len(queue) == 0
    assert queue.take_batch() == {}


def test_put_after_clear_is_kept():
    queue = queued(("BTN_A", True))
    queue.clear()
    queue.put("BTN_B", True)
    assert queue.take_batch() == {"BTN_B": True}


# --- maxsize: batches (writes) waiting, not single changes --------------------


def test_moving_sticks_never_fill_the_queue():
    # Stick values merge into the batch they will be written with.
    queue = MessageQueue(1)
    for i in range(1000):
        queue.put("ABS_X", i / 1000)
        queue.put("ABS_Y", -i / 1000)
    assert not queue.overflowed
    assert queue.take_batch() == {"ABS_X": 0.999, "ABS_Y": -0.999}


def test_maxsize_counts_batches_not_changes():
    # A tap while both sticks move: 2 writes, however many stick changes.
    queue = MessageQueue(2)
    for name, value in [("ABS_X", 0.1), ("ABS_RX", 0.1), ("BTN_A", True),
                        ("ABS_X", 0.2), ("ABS_RX", 0.2), ("BTN_A", False),
                        ("ABS_X", 0.3), ("ABS_RX", 0.3)]:
        queue.put(name, value)
    assert not queue.overflowed
    assert len(queue) == 2


def test_full_queue_drops_everything_instead_of_one_change():
    # Dropping just the newest change could lose a release: a button stuck TRUE.
    queue = queued(("BTN_A", True), ("BTN_A", False), ("BTN_A", True), maxsize=2)
    assert queue.overflowed
    assert len(queue) == 0
    assert queue.take_batch() == {}


def test_changes_after_an_overflow_are_ignored_until_clear():
    # The gateway takes the whole state from the pad after an overflow anyway.
    queue = queued(("BTN_A", True), ("BTN_A", False), maxsize=1)
    queue.put("BTN_B", True)
    assert queue.take_batch() == {}
    queue.clear()
    assert not queue.overflowed
    queue.put("BTN_B", True)
    assert queue.take_batch() == {"BTN_B": True}


def test_overflow_is_logged(caplog):
    queued(("BTN_A", True), ("BTN_A", False), maxsize=1)
    assert any(
        r.levelno == logging.WARNING and "full" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize("maxsize", [0, -1])
def test_maxsize_must_be_at_least_one(maxsize):
    with pytest.raises(ValueError, match="maxsize"):
        MessageQueue(maxsize)
