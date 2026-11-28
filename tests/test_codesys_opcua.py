"""Tests for the OPC UA link to the PLC, driven by a fake asyncua client."""

import logging

import pytest

import codesys_opcua
from codesys_opcua import (
    AB_FROM_XBOX_LEN, AB_TO_XBOX_LEN, AF_FROM_XBOX_LEN, TOGGLE_PERIOD_S, CodesysOpcUa,
)

LENGTHS = {
    "abDataToXbox": AB_TO_XBOX_LEN,
    "abDataFromXbox": AB_FROM_XBOX_LEN,
    "afDataFromXbox": AF_FROM_XBOX_LEN,
}
AB_FROM = [False] * AB_FROM_XBOX_LEN
AF_FROM = [0.0] * AF_FROM_XBOX_LEN


class FakeServer:
    """The PLC's OPC UA server: the three arrays, and switchable failures."""

    def __init__(self):
        self.arrays = {
            "abDataToXbox": [False] * AB_TO_XBOX_LEN,
            "abDataFromXbox": [False] * AB_FROM_XBOX_LEN,
            "afDataFromXbox": [0.0] * AF_FROM_XBOX_LEN,
        }
        self.connect_error = None
        self.write_error = None
        self.writes = []


class FakeNode:
    def __init__(self, server, name):
        self.server = server
        self.name = name

    def read_value(self):
        value = self.server.arrays[self.name]
        return list(value) if isinstance(value, list) else value


class FakeRoot:
    def __init__(self, server):
        self.server = server

    def get_child(self, path):
        return FakeNode(self.server, path[-1].split(":", 1)[1])


class FakeClient:
    """Stands in for asyncua.sync.Client, with the calls CodesysOpcUa makes."""

    def __init__(self, server):
        self.server = server

    def connect(self):
        if self.server.connect_error is not None:
            raise self.server.connect_error

    def get_root_node(self):
        return FakeRoot(self.server)

    def write_values(self, nodes, values):
        if self.server.write_error is not None:
            raise self.server.write_error
        self.server.writes.append({n.name: v.Value for n, v in zip(nodes, values)})

    def disconnect(self):
        pass

    def disconnect_socket(self):
        pass


@pytest.fixture
def server(monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(codesys_opcua, "Client", lambda url, timeout: FakeClient(server))
    return server


@pytest.fixture
def plc(server):
    return CodesysOpcUa(
        "192.0.2.1",
        path_in_abDataToXbox=["0:Objects", "4:abDataToXbox"],
        path_out_abDataFromXbox=["0:Objects", "4:abDataFromXbox"],
        path_out_afDataFromXbox=["0:Objects", "4:afDataFromXbox"],
        retry_interval=0,  # reconnect on every exchange
    )


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_exchange_writes_both_arrays_and_returns_abDataToXbox(server, plc):
    server.arrays["abDataToXbox"][0] = True
    ab = [True] + [False] * (AB_FROM_XBOX_LEN - 1)
    af = [0.5] + [0.0] * (AF_FROM_XBOX_LEN - 1)
    assert plc.exchange(ab, af) == [True] + [False] * (AB_TO_XBOX_LEN - 1)
    assert server.writes == [{"abDataFromXbox": ab, "afDataFromXbox": af}]
    assert plc.connected


# --- array sizes on the PLC ----------------------------------------------------


@pytest.mark.parametrize("name, factor", [
    ("abDataFromXbox", 2), ("afDataFromXbox", 2), ("abDataToXbox", 2), ("abDataFromXbox", 0.5),
])
def test_wrong_array_size_on_plc_is_named_in_the_warning(server, plc, caplog, name, factor):
    wrong = int(LENGTHS[name] * factor)
    server.arrays[name] = [False] * wrong
    plc.exchange(AB_FROM, AF_FROM)
    assert server.writes == []  # nothing written while a size is wrong
    assert not plc.connected
    [warning] = messages(caplog, logging.WARNING)
    assert f"{name} on the PLC has {wrong} elements, expected {LENGTHS[name]}" in warning


def test_scalar_instead_of_array_on_plc_is_named_in_the_warning(server, plc, caplog):
    server.arrays["afDataFromXbox"] = 1.5  # e.g. a browse path pointing at an LREAL
    plc.exchange(AB_FROM, AF_FROM)
    assert server.writes == []
    [warning] = messages(caplog, logging.WARNING)
    assert f"afDataFromXbox on the PLC is a float, expected {AF_FROM_XBOX_LEN} elements" in warning


# --- logging: once per outage and reason, not once per retry -------------------


def test_failing_write_is_logged_once_although_connect_works(server, plc, caplog):
    # Connect succeeds, the write fails: this used to log on every retry.
    caplog.set_level(logging.INFO)
    server.write_error = RuntimeError("The value was out of range.(BadOutOfRange)")
    for _ in range(5):
        plc.exchange(AB_FROM, AF_FROM)
    assert len(messages(caplog, logging.WARNING)) == 1
    assert len([m for m in messages(caplog, logging.INFO) if "Connected" in m]) == 1


def test_failing_connect_is_logged_once(server, plc, caplog):
    server.connect_error = TimeoutError()
    for _ in range(5):
        plc.exchange(AB_FROM, AF_FROM)
    [warning] = messages(caplog, logging.WARNING)
    assert "TimeoutError" in warning  # asyncua errors often have no text


def test_new_reason_during_outage_is_logged(server, plc, caplog):
    # A write fails mid-session (PLC program downloaded with new sizes); the
    # reconnect then finds the size mismatch, which must not be swallowed.
    plc.exchange(AB_FROM, AF_FROM)
    server.write_error = RuntimeError("BadOutOfRange")
    plc.exchange(AB_FROM, AF_FROM)
    server.write_error = None
    server.arrays["abDataFromXbox"] = [False] * (AB_FROM_XBOX_LEN * 2)
    for _ in range(3):
        plc.exchange(AB_FROM, AF_FROM)
    first, second = messages(caplog, logging.WARNING)
    assert "BadOutOfRange" in first
    assert "abDataFromXbox on the PLC has" in second


def test_recovery_is_logged_and_next_outage_logged_again(server, plc, caplog):
    caplog.set_level(logging.INFO)
    server.write_error = RuntimeError("BadOutOfRange")
    plc.exchange(AB_FROM, AF_FROM)
    plc.exchange(AB_FROM, AF_FROM)
    server.write_error = None
    plc.exchange(AB_FROM, AF_FROM)  # works again
    plc.exchange(AB_FROM, AF_FROM)
    server.write_error = RuntimeError("BadOutOfRange")
    plc.exchange(AB_FROM, AF_FROM)
    assert len(messages(caplog, logging.WARNING)) == 2
    assert len([m for m in messages(caplog, logging.INFO) if "works again" in m]) == 1


def test_warning_does_not_call_a_working_link_unreachable(server, plc, caplog):
    server.arrays["abDataFromXbox"] = [False] * (AB_FROM_XBOX_LEN * 2)
    plc.exchange(AB_FROM, AF_FROM)
    [warning] = messages(caplog, logging.WARNING)
    assert "unreachable" not in warning
    assert "192.0.2.1" in warning


# --- toggle bit: flips every TOGGLE_PERIOD_S, a watchdog for the PLC -----------


class Clock:
    def __init__(self, now=100.0):
        self.now = now

    def __call__(self):
        return self.now


def make_plc(**kwargs):
    return CodesysOpcUa(
        "192.0.2.1",
        path_in_abDataToXbox=["0:Objects", "4:abDataToXbox"],
        path_out_abDataFromXbox=["0:Objects", "4:abDataFromXbox"],
        path_out_afDataFromXbox=["0:Objects", "4:afDataFromXbox"],
        retry_interval=0,
        **kwargs,
    )


def test_toggle_bit_flips_every_toggle_period(server):
    clock = Clock()  # starts at a multiple of the period
    plc = make_plc(toggle_index=14, clock=clock)
    seen = []
    half = TOGGLE_PERIOD_S / 2
    for step in (0.0, half, half, half, half):  # two writes per period
        clock.now += step
        plc.exchange(AB_FROM, AF_FROM)
        seen.append(server.writes[-1]["abDataFromXbox"][14])
    first = seen[0]
    assert seen == [first, first, not first, not first, first]


def test_toggle_bit_overrides_the_value_passed_in(server):
    clock = Clock()
    plc = make_plc(toggle_index=3, clock=clock)
    ab = [True] * AB_FROM_XBOX_LEN
    plc.exchange(ab, AF_FROM)
    clock.now += TOGGLE_PERIOD_S
    plc.exchange(ab, AF_FROM)
    a, b = (w["abDataFromXbox"] for w in server.writes)
    assert a[3] != b[3]
    assert a[:3] + a[4:] == b[:3] + b[4:] == [True] * (AB_FROM_XBOX_LEN - 1)  # the rest as given


def test_no_toggle_bit_without_toggle_index(server):
    clock = Clock()
    plc = make_plc(clock=clock)
    for _ in range(3):
        plc.exchange(AB_FROM, AF_FROM)
        clock.now += 1.0
    assert all(w["abDataFromXbox"] == AB_FROM for w in server.writes)


@pytest.mark.parametrize("index", [-1, AB_FROM_XBOX_LEN])
def test_toggle_index_out_of_range_is_rejected(server, index):
    with pytest.raises(ValueError, match="toggle_index"):
        make_plc(toggle_index=index)
