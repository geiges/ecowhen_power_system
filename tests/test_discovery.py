"""Discovery builds the topology contract off a fake bus."""
import pytest

from ecowhen_power_system import config_default, discovery
from ecowhen_power_system.manufacturer import ActuatorType
from ecowhen_power_system.manufacturer.victron import (VictronMultiplusII,
                                                       VictronSolarMPPT,
                                                       VictronSolarMPPTWithDCLoad)

from conftest import MPPT100, MPPT150, MULTIPLUS, FakeBus, phoenix_service


MULTIPLUS_ON, MULTIPLUS_OFF = 3, 4
# An "invalid" value as Victron reports it: an empty array, not an error, not None.
DBUS_INVALID = []


@pytest.fixture
def fast_wake(monkeypatch, runtime_dirs):
    """Shrink the startup waits so the give-up path does not cost 15 s of sleeping.

    Also points DATA_DIR at tmp_path: the wake now reads safe_mode.json, and a stray
    one in the checkout must not decide these tests."""
    monkeypatch.setattr(VictronMultiplusII, "MEASUREMENT_WAKE_TIMEOUT", 0.05)
    monkeypatch.setattr(VictronMultiplusII, "MEASUREMENT_POLL_INTERVAL", 0.01)


def _asleep_multiplus(bus_values):
    """A Multiplus on the bus but never run since boot: no DC measurements."""
    bus_values[MULTIPLUS]["/Mode"] = MULTIPLUS_OFF
    bus_values[MULTIPLUS]["/Dc/0/Voltage"] = DBUS_INVALID
    bus_values[MULTIPLUS]["/Dc/0/Current"] = DBUS_INVALID
    return bus_values


class WakingBus(FakeBus):
    """A Multiplus whose measurement hardware comes alive once the inverter runs."""

    def get(self, service, path="/"):
        if self._values.get(MULTIPLUS, {}).get("/Mode") == MULTIPLUS_ON:
            self._values[MULTIPLUS]["/Dc/0/Voltage"] = 26.2
            self._values[MULTIPLUS]["/Dc/0/Current"] = -8.1
        return super().get(service, path)


def test_discovers_every_configured_component(system_config):

    comps = system_config["components"]
    assert set(comps) == {"system", "mppt150", "mppt100", "multiplus", "phoenix",
                          'DS18B20_inside', 'DS18B20_DC_multiplus', 'DS18B20_shunt'
                          }, print(set(comps))
    assert comps["multiplus"]["service"] == MULTIPLUS

    # phoenix is configured but has never been on the real bus, so it is reported
    # as unavailable rather than omitted — a configured-but-missing component is a
    # fact worth surfacing, not a silent gap.
    assert comps["phoenix"]["available"] is False
    assert all(
        c["available"] for name, c in comps.items() if name != "phoenix"
    )


def test_uncalibrated_voltage_component_on_the_bus_fails_at_startup(bus_values):
    """If the Phoenix were ever plugged in it could see the battery clamps, but with
    no cable declared for it the estimator would silently drop it from the average.
    Fail once, at startup, instead — and say which cable needs measuring.
    """
    service, values = phoenix_service()
    bus_values[service] = values

    with pytest.raises(ValueError, match="on the bus but not calibrated: phoenix"):
        discovery.discover(FakeBus(bus_values), config_default)


def test_poll_maps_travel_with_the_contract(system_config):
    """The Logger must never need to re-discover; the maps ride along."""
    variables = system_config["variables_to_log"]
    assert "mppt100/power_yield" in variables
    assert variables["mppt100/power_yield"]["address"] == "/Yield/Power"
    assert variables["mppt100/power_yield"]["dbus_device"] == MPPT100
    assert "multiplus/inverter_mode" in system_config["states_to_log"]


def test_dbus_actuator_derives_on_off_from_the_component_mapping(system_config):
    """The Multiplus already declares {3: "on", 4: "off"} — nothing restates it."""
    act = system_config["actuators"]["multiplus_mode"]
    assert act["available"]
    assert act["write"] == {
        "transport": "dbus",
        "service": MULTIPLUS,
        "path": "/Mode",
        "on": 3,
        "off": 4,
    }
    assert act["read"] == act["write"]


def test_charger_mode_actuator_states_its_own_on_off(system_config):
    """mppt_mode is three-valued ({0: ideal, 1: working, 4: off}) — nothing to invert.

    So this actuator names the pair itself, which is the only reason it can exist.
    Both chargers carry it: 1 is charging, 4 is off, and a 0 would read as unknown.
    """
    for name, service in (("mppt150_mode", MPPT150), ("mppt100_mode", MPPT100)):
        act = system_config["actuators"][name]
        assert act["available"]
        assert act["write"] == {
            "transport": "dbus",
            "service": service,
            "path": "/Mode",
            "on": 1,
            "off": 4,
        }
        assert act["read"] == act["write"]


def test_fan_actuator_is_asymmetric_write_vedirect_read_dbus(system_config):
    """The one actuator whose read and write disagree — see VictronSolarMPPTWithDCLoad.

    Writing goes out over VE.Direct (register 0xEDAB, `/Load/State` is read-only on
    this model) where on is 4; reading comes back over D-Bus, which answers only 0
    or 1 and where on is 1. The bus is not the register read back. Pin both halves:
    reading the register's numbers off the bus is what jammed the fan service.
    """
    act = system_config["actuators"]["mppt100_load"]

    assert act["write"] == {
        "transport": "vedirect",
        "component": "mppt100",
        "port": "/dev/ttyUSB1",
        "register": 0xEDAB,
        "value_type": "un8",
        "on": 4,
        "off": 0,
    }
    assert act["read"] == {
        "transport": "dbus",
        "service": MPPT100,
        "path": "/Load/State",
        "on": 1,
        "off": 0,
        # …and the state only says the output is switched on, so what it draws
        # settles whether anything is actually turning.
        "confirm": {"path": "/Load/I", "min_value": 0.1},
    }
    # The register's "on" is 4, the bus's is 1. Two value spaces, not one readback.
    assert act["write"]["on"] != act["read"]["on"]


def test_tasmota_actuator_takes_its_url_from_the_component(system_config):
    """One declaration, two uses. The predecessor had the reading URL and the
    writing URL in separate files; they drifted and the AC hard-cut stopped firing.
    """
    aux = {c.short_name: c for c in config_default.system_components}

    wallbox = system_config["actuators"]["wallbox_relay"]
    assert wallbox["write"]["url"] == aux["wallbox"].url
    assert wallbox["write"]["fallback_url"] == aux["wallbox"].fallback_url
    assert (wallbox["write"]["on"], wallbox["write"]["off"]) == (1, 0)

    ac_cut = system_config["actuators"]["ac_inverter_relay"]
    assert ac_cut["write"]["url"] == aux["ac_inverter"].url
    assert ac_cut["write"]["url"] != wallbox["write"]["url"]


def test_missing_component_yields_an_unavailable_actuator_not_a_missing_one(bus_values):
    """"The Multiplus is gone" and "no such actuator" are different 3am problems."""
    del bus_values[MULTIPLUS]
    config, _ = discovery.discover(FakeBus(bus_values), config_default)

    assert config["components"]["multiplus"]["available"] is False
    act = config["actuators"]["multiplus_mode"]
    assert act["available"] is False
    assert "write" not in act          # no address to offer
    assert "wallbox_relay" in config["actuators"]   # unrelated actuators survive


def test_startup_wakes_a_multiplus_with_dead_measurement_hardware(bus_values, fast_wake):
    """Switched off since boot, the Multiplus reports no DC voltage/current at all.

    Left alone it is discovered as present, contributes both variables to the poll
    map, and then drops them on every poll — the battery-voltage average quietly
    loses a component. Starting it once initialises the hardware; it is put back in
    the mode it was found in.
    """
    bus = WakingBus(_asleep_multiplus(bus_values))

    discovery.discover(bus, config_default)

    assert bus_values[MULTIPLUS]["/Dc/0/Voltage"] == 26.2
    assert bus_values[MULTIPLUS]["/Mode"] == MULTIPLUS_OFF     # found off, left off


def test_startup_gives_up_without_killing_discovery(bus_values, fast_wake, capsys):
    """A Multiplus that never reports measurements must not block startup."""
    bus = FakeBus(_asleep_multiplus(bus_values))     # never wakes

    config, _ = discovery.discover(bus, config_default)

    assert config["components"]["multiplus"]["available"] is True
    assert bus_values[MULTIPLUS]["/Mode"] == MULTIPLUS_OFF
    assert "still unavailable" in capsys.readouterr().out


def test_a_running_multiplus_is_left_alone(bus_values, fast_wake):
    """The default bus already reports DC measurements: no start, no AC pulse."""
    bus = FakeBus(bus_values)

    discovery.discover(bus, config_default)

    assert bus_values[MULTIPLUS]["/Mode"] == MULTIPLUS_ON      # untouched


def test_contract_round_trips_through_yaml(system_config, tmp_path):
    """It crosses a process boundary as YAML, so it must be plainly serialisable."""
    path = tmp_path / "system_configuration.yaml"
    discovery.save_system_configuration(system_config, path)
    assert discovery.load_system_configuration(path) == system_config


def test_state_without_on_off_labels_cannot_back_an_actuator(fake_bus, monkeypatch):
    """tracking_state maps {0: 'off', 3: 'bulk', ...} — no "on", so it is not binary.

    Which is why a component declares its actuators explicitly instead of every state
    carrying a mapping becoming one: most states are readings, not switches.
    """
    monkeypatch.setattr(VictronSolarMPPT, "component_actuators", [
        ActuatorType(
            basename="bogus",
            description="tracking_state is not a binary actuator",
            write=dict(transport="dbus", state="tracking_state"),
            read=dict(transport="dbus", state="tracking_state"),
        ),
    ])

    with pytest.raises(ValueError, match="no 'on'/'off' labels"):
        discovery.discover(fake_bus, config_default)


def test_vedirect_write_value_must_be_allowed_by_the_register(fake_bus, monkeypatch):
    monkeypatch.setattr(VictronSolarMPPTWithDCLoad, "component_actuators", [
        ActuatorType(
            basename="load",
            description="99 is not in allowed_values [0, 1, 4, 5]",
            write=dict(transport="vedirect", vedirect_set="load_control", on=99, off=0),
            read=dict(transport="dbus", state="load_state"),
        ),
    ])

    with pytest.raises(ValueError, match="not in allowed_values"):
        discovery.discover(fake_bus, config_default)


def test_read_only_discovery_never_writes_the_bus(bus_values, fast_wake):
    """Validating beside a live system must not pulse the inverter (A11 / deploy)."""
    bus = FakeBus(_asleep_multiplus(bus_values))

    discovery.discover(bus, config_default, run_startup_sequence=False)

    assert bus_values[MULTIPLUS]["/Mode"] == MULTIPLUS_OFF     # never started
    assert bus_values[MULTIPLUS]["/Dc/0/Voltage"] == DBUS_INVALID


def test_safe_mode_skips_the_wake_and_startup_still_succeeds(bus_values, fast_wake,
                                                            runtime_dirs, capsys,
                                                            monkeypatch):
    """R-1: safe mode means the inverter stays off, and the wake bypasses the Gateway.

    Without it the Multiplus is still discovered and its DC variables still enter the
    poll map (the map is built from the class, not from what reads), so the
    calibration guard passes. The poll then drops the two invalid readings and the
    battery voltage is averaged over the MPPTs alone.
    """
    import json
    from datetime import datetime

    from ecowhen_power_system import battery_simulation, poll

    runtime_dirs.SAFE_MODE_PATH.write_text(json.dumps(
        {"active": True, "source": "test", "reason": "drill"}))
    bus = WakingBus(_asleep_multiplus(bus_values))      # would wake if started

    config, psystem = discovery.discover(bus, config_default)

    assert bus_values[MULTIPLUS]["/Mode"] == MULTIPLUS_OFF     # never started
    assert bus_values[MULTIPLUS]["/Dc/0/Voltage"] == DBUS_INVALID
    assert "skipping the startup wake" in capsys.readouterr().out
    assert config["components"]["multiplus"]["available"] is True
    assert "multiplus/DC_0_voltage" in config["variables_to_log"]
    assert config["actuators"]["multiplus_mode"]["available"] is True

    monkeypatch.setattr(poll, "retrieve_aux_data", lambda c, debug=False: {})
    t = datetime(2026, 7, 15, 12, 0)
    state = poll.build_state(
        bus, psystem, config, config_default,
        simulator=battery_simulation.Battery_Simulation(config_default.battery,
                                                        debug=False),
        soc_tracker=poll.SocTracker(), state_averager=poll.Averager(config_default),
        t_now=t, running_since=t)

    assert "multiplus/DC_0_voltage" not in state
    assert "multiplus/DC_0_current" not in state
    estimates = [26.24 - 0.011 * 4.5 - 0.1, 26.24 - 0.015 * 4.5 - 0.1]
    assert state["battery/voltage"] == pytest.approx(sum(estimates) / 2)
    assert state["SOC_Kf"] is not None
