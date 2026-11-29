"""Tests for the config.toml settings models."""

import copy
import tomllib

import pytest

from codesys_opcua import AB_FROM_XBOX_LEN, AB_TO_XBOX_LEN, AF_FROM_XBOX_LEN, TOGGLE_PERIOD_S
from models import ConfigError, InAbDataToXboxMapping, MappingSettings, Settings, default_config_path


def shipped() -> dict:
    with open(default_config_path(), "rb") as f:
        return tomllib.load(f)


def with_change(change) -> dict:
    data = copy.deepcopy(shipped())
    change(data)
    return data


def test_shipped_config_is_valid_and_written_back_unchanged(tmp_path):
    # config.toml promises to be exactly what Settings.to_toml writes.
    out = tmp_path / "config.toml"
    Settings.from_toml(default_config_path()).to_toml(out)
    assert out.read_text(encoding="utf-8") == default_config_path().read_text(encoding="utf-8")


def test_from_toml_reads_the_values():
    s = Settings.from_toml(default_config_path())
    assert s.gateway.cycle_ms == 20
    assert s.gateway.queue_maxsize == 10
    assert s.plc.port == 4840
    assert s.plc.path_in_abDataToXbox[-1] == "4:abDataToXbox"
    assert s.mapping.out_abDataFromXbox["BTN_A"] == 0
    assert s.mapping.in_abDataToXbox == InAbDataToXboxMapping(rumble=0)


def test_to_toml_writes_mapping_that_reads_back(tmp_path):
    data = with_change(lambda d: d["mapping"].update(
        out_abDataFromXbox={"BTN_B": 7, "BTN_A": 3, "toggle": AB_FROM_XBOX_LEN - 1},
        out_afDataFromXbox={"ABS_RZ": AF_FROM_XBOX_LEN - 1},
        in_abDataToXbox={"rumble": AB_TO_XBOX_LEN - 1},
    ))
    settings = Settings.from_dict(data)
    out = tmp_path / "config.toml"
    settings.to_toml(out)
    assert Settings.from_toml(out) == settings


# --- keys: every key required, unknown keys rejected --------------------------


@pytest.mark.parametrize(
    "change, match",
    [
        (lambda d: d.update(extra={}), "extra"),
        (lambda d: d["gateway"].update(auto_onlin=True), r"\[gateway\].*auto_onlin"),
        (lambda d: d["plc"].pop("port"), r"\[plc\].*port"),
        (lambda d: d["gateway"].pop("queue_maxsize"), r"\[gateway\].*queue_maxsize"),
        (lambda d: d.pop("mapping"), "mapping"),
        (lambda d: d["mapping"]["in_abDataToXbox"].update(rumbel=1), "rumbel"),
        (lambda d: d["mapping"].pop("out_afDataFromXbox"), "out_afDataFromXbox"),
        (lambda d: d.update(plc="192.168.1.151"), r"\[plc\].*table"),
    ],
)
def test_unknown_missing_or_misplaced_key_is_rejected(change, match):
    with pytest.raises(ConfigError, match=match):
        Settings.from_dict(with_change(change))


# --- values -------------------------------------------------------------------


@pytest.mark.parametrize(
    "section, key, value",
    [
        ("gateway", "auto_online", 1),  # not a bool
        ("gateway", "cycle_ms", 0),
        ("gateway", "cycle_ms", -5),
        ("gateway", "cycle_ms", True),  # bool is not an int here
        ("gateway", "cycle_ms", 20.0),
        ("gateway", "queue_maxsize", 0),
        ("gateway", "queue_maxsize", True),
        ("gateway", "queue_maxsize", "10"),
        ("plc", "ip", 192),
        ("plc", "port", 0),
        ("plc", "port", 65536),
        ("plc", "port", "4840"),
        ("plc", "path_in_abDataToXbox", []),
        ("plc", "path_in_abDataToXbox", ["0:Objects", "xbox"]),  # no namespace index
        ("plc", "path_out_abDataFromXbox", "0:Objects"),  # not a list
        ("plc", "path_out_afDataFromXbox", ["0:Objects", 4]),
    ],
)
def test_invalid_value_is_rejected(section, key, value):
    data = with_change(lambda d: d[section].update({key: value}))
    with pytest.raises(ConfigError, match=key):
        Settings.from_dict(data)


@pytest.mark.parametrize(
    "section, name, index",
    [
        ("out_abDataFromXbox", "BTN_A", AB_FROM_XBOX_LEN),  # one past the last element
        ("out_abDataFromXbox", "BTN_A", -1),
        ("out_afDataFromXbox", "ABS_X", AF_FROM_XBOX_LEN),
        ("in_abDataToXbox", "rumble", AB_TO_XBOX_LEN),
    ],
)
def test_mapping_index_out_of_range_is_rejected(section, name, index):
    data = with_change(lambda d: d["mapping"][section].update({name: index}))
    with pytest.raises(ConfigError, match=name):
        Settings.from_dict(data)


def test_mapping_index_used_twice_is_rejected():
    data = with_change(lambda d: d["mapping"]["out_abDataFromXbox"].update(BTN_A=5, BTN_B=5))
    with pytest.raises(ConfigError, match="BTN_A.*BTN_B|BTN_B.*BTN_A"):
        Settings.from_dict(data)


def test_mapping_index_must_be_an_integer():
    # TOML true would otherwise be taken as index 1.
    data = with_change(lambda d: d["mapping"]["out_abDataFromXbox"].update(BTN_A=True))
    with pytest.raises(ConfigError, match="BTN_A"):
        Settings.from_dict(data)


def test_mapping_name_must_be_a_bare_key():
    # to_toml writes names as bare keys; anything else would make invalid TOML.
    data = with_change(lambda d: d["mapping"]["out_abDataFromXbox"].update({"BTN A": 0}))
    with pytest.raises(ConfigError, match="BTN A"):
        Settings.from_dict(data)


# --- cycle_ms against the toggle watchdog -------------------------------------

TOGGLE_PERIOD_MS = round(TOGGLE_PERIOD_S * 1000)


def test_cycle_too_slow_for_the_toggle_is_rejected():
    # Written every TOGGLE_PERIOD_S or less often, the toggle bit can miss a
    # flip or always be written with the same value: the PLC watchdog trips.
    data = with_change(lambda d: d["gateway"].update(cycle_ms=TOGGLE_PERIOD_MS))
    with pytest.raises(ConfigError, match="cycle_ms.*toggle"):
        Settings.from_dict(data)


def test_cycle_below_the_toggle_period_is_accepted():
    data = with_change(lambda d: d["gateway"].update(cycle_ms=TOGGLE_PERIOD_MS - 1))
    assert Settings.from_dict(data).gateway.cycle_ms == TOGGLE_PERIOD_MS - 1


def test_slow_cycle_without_toggle_is_accepted():
    def change(d):
        d["gateway"]["cycle_ms"] = 2 * TOGGLE_PERIOD_MS
        d["mapping"]["out_abDataFromXbox"].pop("toggle")

    assert Settings.from_dict(with_change(change)).gateway.cycle_ms == 2 * TOGGLE_PERIOD_MS


def test_direct_construction_is_validated_too():
    with pytest.raises(ConfigError, match="rumble"):
        InAbDataToXboxMapping(rumble=AB_TO_XBOX_LEN)
    with pytest.raises(ConfigError, match="BTN_A"):
        MappingSettings(
            out_abDataFromXbox={"BTN_A": 99},
            out_afDataFromXbox={},
            in_abDataToXbox=InAbDataToXboxMapping(rumble=0),
        )


def test_config_error_is_a_value_error():
    # main.py reports bad settings by catching ValueError.
    assert issubclass(ConfigError, ValueError)
