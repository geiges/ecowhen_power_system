"""④ Control — the brain, off-device.

Nothing here touches hardware, and that is not a testing compromise: Control's only
actuation path is `GatewayClient`, so replacing it with a fake replaces *all* of its
I/O. What is left under test is the real config tree, the real state reader, the real
agents and the real coordinator from the Phase 1 spike.

`state_factory` follows the conftest rule: build the shared object through a factory,
never inline. The predecessor grew 46 inline `CurrentState(...)` constructions and
one added field turned its whole suite red.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ecowhen_power_system.control import actuation
from ecowhen_power_system.control.agents import forecast_ac_solar
from ecowhen_power_system.control.agents.forecast_ac_solar import AC_SolarScheduler
from ecowhen_power_system.control.agents.soc_wallbox_charge import SocWallboxChargeAgent
from ecowhen_power_system.control.agents.system_safety import SystemSafetyAgent
from ecowhen_power_system.control.config import TZ, ControlConfig, now
from ecowhen_power_system.control.forecast import ForecastEntry, SolarForecast
from ecowhen_power_system.control.coordinator import Coordinator
from ecowhen_power_system.control.state import (CurrentState, StateUnavailableError,
                                                read_current_state)
from ecowhen_power_system.control import gateway_client


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeGateway:
    """The Gateway, as far as Control can tell: names in, booleans out.

    `latency` is the number of ticks a write takes to show up on a read — the
    default, because hardware that switches instantly is the exception and a state
    machine that only works against it does not work.
    """

    def __init__(self, latency=0, unreachable=()):
        self.actual = {}
        self.commands = []
        self.context = []           # (actuator, on, source, reason) — the command log's view
        self.reads = []
        self.latency = latency
        self.unreachable = set(unreachable)
        self._pending = {}

    def read(self, actuator, max_age=None):
        # `max_age` is the real client's "not from memory older than this". There is
        # no memory here, so every read is already fresh.
        self.reads.append((actuator, max_age))
        if actuator in self.unreachable:
            return None
        if actuator in self._pending:
            target, ticks = self._pending[actuator]
            ticks -= 1
            if ticks <= 0:
                self.actual[actuator] = target
                del self._pending[actuator]
            else:
                self._pending[actuator] = (target, ticks)
        return self.actual.get(actuator, False)

    def command(self, actuator, on, source="", reason=""):
        self.commands.append((actuator, on))
        self.context.append((actuator, on, source, reason))
        if self.latency == 0:
            self.actual[actuator] = on
        else:
            self._pending[actuator] = (on, self.latency)
        return True


@pytest.fixture
def config():
    return ControlConfig()


@pytest.fixture
def state_factory():
    def make(**overrides):
        values = dict(
            timestamp=now(),
            age_seconds=1.0,
            soc=0.8,
            battery_voltage=26.4,
            battery_current=-5.0,
            battery_temp=22.0,
            solar_power_w=300.0,
            ac_load_w=210.0,
            mppt_150_power_w=200.0,
            mppt_100_power_w=100.0,
            minutes_at_full_soc=0.0,
            averages = dict(),
        )
        values.update(overrides)
        return CurrentState(**values)
    return make


@pytest.fixture
def projection_factory(state_factory):
    def make(forecast=None, **overrides):
        return SimpleNamespace(current=state_factory(**overrides), forecast=forecast,
                               horizon_hours=96, steps=[])
    return make


@pytest.fixture
def forecast_factory():
    """A forecast of balcony watts, one value per hour. As in production it comes as
    15-min rows (each hour's value four times); step=1h gives the old hourly files.
    The other two strings stay at zero — nothing that reads a forecast here cares
    what the roof does."""
    def make(balcony_w, start, step=timedelta(minutes=15)):
        per_hour = timedelta(hours=1) // step
        return SolarForecast(fetched_at=start, entries=[
            ForecastEntry(time=start + i * step, mppt150_w=0.0, mppt100_w=0.0,
                          mppt_AC_w=balcony_w[i // per_hour])
            for i in range(len(balcony_w) * per_hour)
        ])
    return make


def write_state(paths_mod, **overrides):
    """A state.json as the Power System publishes it, post-A12."""
    state = {
        "timestamp": now().isoformat(),
        "SOC_counted": 0.8,
        "SOC_Kf": 0.79,
        "battery/voltage": 26.4,
        "battery/current": -5.0,
        "battery/voltage_spread": 0.02,
        "system/battery_voltage": 26.23,      # raw, and no longer the same thing
        "system/battery_temperature": 22.0,
        "system/power_yield": 300.0,
        "multiplus/AC_power_output": 210.0,
        "mppt150/power_yield": 200.0,
        "mppt100/power_yield": 100.0,
        "minutes_at_full_soc": 0.0,
    }
    state.update(overrides)
    paths_mod.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    paths_mod.STATE_PATH.write_text(json.dumps(state))
    return state


# ---------------------------------------------------------------------------
# Config — bug #3 was two sets of defaults disagreeing
# ---------------------------------------------------------------------------

def test_from_dict_does_not_invent_its_own_defaults():
    """The predecessor's `from_dict` said 24 h / 200 W where its fields said 96 / 20.

    An empty dict must produce exactly the defaults, or a config file that omits a
    key means something different from one that was never written.
    """
    assert ControlConfig.from_dict({}) == ControlConfig()


def test_config_round_trips_through_yaml(runtime_dirs, tmp_path):
    path = tmp_path / "control_config.yaml"
    original = ControlConfig()
    original.agents.soc_wallbox_charge.soc_on_minutes = 45
    original.save(path)
    assert ControlConfig.load(path) == original


def test_the_battery_is_not_restated_in_control(config):
    """Control's battery defaults are the Power System's battery, not a copy."""
    from ecowhen_power_system import config_default

    assert config.battery.capacity_ah == config_default.battery.Q_tot
    assert config.battery.max_voltage == config_default.battery.max_safety_voltage
    assert config.battery.min_soc == config_default.battery.SOC_low


# ---------------------------------------------------------------------------
# State — A12's rename, and staleness as a safety event
# ---------------------------------------------------------------------------

def test_the_derived_clamp_values_are_what_control_reads(runtime_dirs):
    """A12: `battery/voltage` is the battery's; `system/battery_voltage` is the GX's."""
    write_state(runtime_dirs)
    state = read_current_state()
    assert state.battery_voltage == 26.4
    assert state.battery_current == -5.0


def test_a_frozen_state_is_refused(runtime_dirs):
    """The predecessor stamped today's date onto a bare "01:04:27", so a state frozen
    yesterday read as current and Control could not tell the Power System had died."""
    write_state(runtime_dirs,
                timestamp=(now() - timedelta(minutes=10)).isoformat())
    with pytest.raises(StateUnavailableError, match="old"):
        read_current_state(max_age_seconds=120)


def test_a_state_without_derived_values_is_refused(runtime_dirs):
    state = write_state(runtime_dirs)
    del state["battery/voltage"]
    runtime_dirs.STATE_PATH.write_text(json.dumps(state))
    with pytest.raises(StateUnavailableError, match="derived"):
        read_current_state()


def test_the_standalone_probes_are_read_by_short_name(runtime_dirs):
    """`<component>/temperature` and nothing else: the battery's own reading has its
    own field, and `multiplus/alarm_temperature` is an alarm flag, not a °C."""
    write_state(runtime_dirs, **{
        "DS18B20_shunt/temperature": 31.5,
        "DS18B20_inside/temperature": 28.0,
        "multiplus/alarm_temperature": 0,
    })
    assert read_current_state().sensor_temps == {
        "DS18B20_shunt": 31.5, "DS18B20_inside": 28.0,
    }


def test_minutes_at_full_soc_comes_from_the_contract_not_the_logger(runtime_dirs):
    """Decision #7: the Logger is a pure sink. Nothing may glob `sim_*.csv`."""
    write_state(runtime_dirs, minutes_at_full_soc=42.0)
    assert read_current_state().minutes_at_full_soc == 42.0


# ---------------------------------------------------------------------------
# The safety agent — bug #2 lived here
# ---------------------------------------------------------------------------

def test_safety_stays_enabled_unless_both_flags_say_otherwise(config):
    """Bug #2: `is_enabled` was a bare `True` with no `return`, so it answered None,
    and the runner never called it. Both flags, or the agent runs."""
    agent = SystemSafetyAgent()
    assert agent.is_enabled(config) is True

    config.agents.system_safety.enabled = False
    assert agent.is_enabled(config) is True, "one flag is not enough"

    config.agents.system_safety.confirmed_disable = True
    assert agent.is_enabled(config) is False


def test_a_low_voltage_breach_cuts_the_drains_and_inhibits(config, projection_factory):
    result = SystemSafetyAgent().run(projection_factory(battery_voltage=23.0), config)

    assert dict((c.actuator, c.on) for c in result.commands) == {
        "multiplus_mode": False, "mppt100_load": False,
    }
    assert "below limit" in result.inhibit
    assert result.rationale.startswith("SAFETY ACTION")


def test_an_over_voltage_hard_cuts_mains_to_the_deye(config, projection_factory):
    result = SystemSafetyAgent().run(projection_factory(battery_voltage=30.0), config)
    assert [(c.actuator, c.on) for c in result.commands] == [("ac_inverter_relay", False)]
    assert [b.mode for b in result.blocks] == ["ac_solar"], (
        "the cut, and the mode that owns the plug held off so it cannot undo it")


def test_the_veto_on_solar_releases_on_the_warn_line_not_the_limit(config,
                                                                  projection_factory):
    """The deadband, and the reason it exists: cutting solar lowers the voltage,
    which clears the breach, which would re-arm the solar. Between the warn
    threshold and the limit the plug stays off — no cycling on the boundary."""
    agent = SystemSafetyAgent()

    breaching = agent.run(projection_factory(battery_voltage=30.0), config)
    assert breaching.commands and breaching.blocks

    # Under the limit, over the warn line: no breach, no command, no inhibit —
    # and still no solar.
    easing = agent.run(projection_factory(battery_voltage=28.5), config)
    assert easing.commands == []
    assert easing.inhibit == ""
    assert [b.mode for b in easing.blocks] == ["ac_solar"]
    assert "28.4" in easing.blocks[0].reason

    settled = agent.run(projection_factory(battery_voltage=27.0), config)
    assert settled.blocks == []


def test_the_deadband_is_read_from_the_config_not_baked_in(config,
                                                           projection_factory):
    """28.5 V vetoes at the default 28.4 and does not at 29.0. The thresholds live
    in `battery` with the limits, so widening a deadband is an edit, not a deploy."""
    assert SystemSafetyAgent().run(
        projection_factory(battery_voltage=28.5), config).blocks

    config.battery.warn_max_voltage = 29.0
    assert SystemSafetyAgent().run(
        projection_factory(battery_voltage=28.5), config).blocks == []


def test_a_hot_probe_acts_exactly_like_the_battery_sensor(config, projection_factory):
    """The three DS18B20s carry the battery's own limits and the battery's own
    actions — one compartment, one rating. A cold one cuts the drains; a hot one
    cuts mains to the Deye and holds `ac_solar` off across the deadband."""
    agent = SystemSafetyAgent()

    hot = agent.run(projection_factory(sensor_temps={"DS18B20_shunt": 47.0}), config)
    assert [(c.actuator, c.on) for c in hot.commands] == [("ac_inverter_relay", False)]
    assert [b.mode for b in hot.blocks] == ["ac_solar"]
    assert "DS18B20_shunt temperature" in hot.inhibit

    easing = agent.run(projection_factory(sensor_temps={"DS18B20_shunt": 42.0}), config)
    assert easing.commands == [] and [b.mode for b in easing.blocks] == ["ac_solar"]

    cold = agent.run(projection_factory(sensor_temps={"DS18B20_inside": 2.0}), config)
    assert dict((c.actuator, c.on) for c in cold.commands) == {
        "multiplus_mode": False, "mppt100_load": False,
    }

    # A probe that stopped reporting is not a breach at 0 °C.
    assert agent.run(projection_factory(), config).commands == []


def test_a_quiet_system_neither_commands_nor_inhibits(config, projection_factory):
    result = SystemSafetyAgent().run(projection_factory(), config)
    assert result.commands == []
    assert result.inhibit == ""


def test_heat_asks_for_the_cooling_mode_rather_than_writing_the_fan(config,
                                                                   projection_factory):
    """The fan is shared with the wallbox, so cooling has to go through the same
    reference count — a direct write would fight whoever else is holding it."""
    result = SystemSafetyAgent().run(projection_factory(ac_load_w=1500.0), config)

    assert [(r.mode, r.active) for r in result.requests] == [("cooling", True)]
    assert result.commands == []


def test_heat_memory_is_per_instance(config, projection_factory):
    """It used to be a class attribute, shared by every agent ever constructed."""
    hot = SystemSafetyAgent()
    hot.run(projection_factory(ac_load_w=1500.0), config)
    assert SystemSafetyAgent().heat_memory["cooling_AC_load"] == 0


# ---------------------------------------------------------------------------
# The SOC agent — a request, not a sequence
# ---------------------------------------------------------------------------

def test_a_long_full_battery_requests_the_wallbox(config, state_factory, projection_factory):
    projection = projection_factory(soc=1.0, minutes_at_full_soc=45.0)
    result = SocWallboxChargeAgent().run(state_factory, projection, config)
    assert [(r.mode, r.active) for r in result.requests] == [("wallbox", True)]


def test_a_low_battery_releases_it(config, state_factory,projection_factory):
    projection = projection_factory(soc=0.1, minutes_at_full_soc=0.0)
    result = SocWallboxChargeAgent().run(state_factory,projection, config)
    assert [(r.mode, r.active) for r in result.requests] == [("wallbox", False)]


# ---------------------------------------------------------------------------
# The AC solar agent — threshold, and the switching budget
# ---------------------------------------------------------------------------

@pytest.fixture
def ac_solar_clock(monkeypatch):
    """Pin the agent's clock to 08:00 so no window can fall over midnight.

    Windows are capped *per day*, so a test run at 23:00 would otherwise split a
    contiguous run in two and the counts below would be lies about the code.
    """
    t = TZ.localize(datetime(2026, 8, 8, 8, 0))
    monkeypatch.setattr(forecast_ac_solar, "now", lambda: t)
    return t


def _windows(result):
    return [(b.start.hour, b.end.hour) for b in result.bookings]


def test_no_forecast_means_the_agent_says_nothing(config, state_factory, projection_factory):
    result = AC_SolarScheduler().run(state_factory,projection_factory(), config)
    assert result.bookings == []
    assert "no solar forecast" in result.rationale


def test_the_window_covers_exactly_the_hours_above_the_threshold(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    # 08 09 10 11 12 13
    forecast = forecast_factory([20, 90, 150, 400, 120, 60], start=ac_solar_clock)
    result = AC_SolarScheduler().run(state_factory(),
        projection_factory(forecast=forecast), config)

    assert _windows(result) == [(10, 13)]        # end exclusive: off at 13:00
    assert [b.mode for b in result.bookings] == ["ac_solar"]


def test_the_threshold_is_configurable(config, state_factory, projection_factory,
                                       forecast_factory, ac_solar_clock):
    forecast = forecast_factory([20, 90, 150, 400, 120, 60], start=ac_solar_clock)
    config.agents.forecast_ac_solar.min_yield_w = 50.0
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)

    assert _windows(result) == [(9, 14)]


def test_a_gap_below_the_threshold_splits_the_day_in_two(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    #                    08   09   10  11   12   13
    forecast = forecast_factory([200, 200, 10, 200, 200, 10], start=ac_solar_clock)
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)

    assert _windows(result) == [(8, 10), (11, 13)]


def test_a_third_run_is_merged_into_its_nearest_neighbour_not_dropped(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    """Three runs, two windows allowed. The excess hours cost standby power; dropping
    a run would cost the yield instead, so the smallest gap is closed."""
    #                    08   09  10   11  12   13   14   15  16   17
    forecast = forecast_factory([200, 10, 200, 10, 200, 200, 200, 10, 10, 200],
                                start=ac_solar_clock)
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)

    # 08-09, 10-11 and 12-15 are one hour apart; 17-18 is two. So the first pair
    # merges and the far one survives on its own.
    assert _windows(result) == [(8, 15), (17, 18)]


def test_the_number_of_windows_is_configurable(
        config, state_factory,projection_factory, forecast_factory, ac_solar_clock):
    forecast = forecast_factory([200, 10, 200, 10, 200], start=ac_solar_clock)
    config.agents.forecast_ac_solar.max_windows_per_day = 3
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)
    assert _windows(result) == [(8, 9), (10, 11), (12, 13)]

    config.agents.forecast_ac_solar.max_windows_per_day = 1
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)
    assert _windows(result) == [(8, 13)]


def test_each_day_gets_its_own_window_budget(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    """Two windows a day, not two in the plan — a four-day forecast is four days of
    switching, and capping the plan would leave day four unplanned."""
    day = [200, 10, 200] + [0] * 21          # 08:00, gap, 10:00, then dark
    forecast = forecast_factory(day * 3, start=ac_solar_clock)
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)

    assert len(result.bookings) == 6
    assert len({b.start.date() for b in result.bookings}) == 3

def test_realtime_sufficient_AC_input_generates_additional_booking_for_next_interval(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    """Two windows a day, not two in the plan — a four-day forecast is four days of
    switching, and capping the plan would leave day four unplanned."""
    day = [200, 10, 200] + [0] * 21          # 08:00, gap, 10:00, then dark
    forecast = forecast_factory(day * 3, start=ac_solar_clock)
    result = AC_SolarScheduler().run(
        state_factory(averages= {
            "ac_inverter/power_w" : 100}
            ), projection_factory(forecast=forecast), config)

    assert len(result.bookings) == 7
    
    assert len({b.start.date() for b in result.bookings}) == 3


def test_hours_already_past_are_not_booked(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    """The forecast CSV carries the whole day, including this morning."""
    forecast = forecast_factory([200] * 12, start=ac_solar_clock - timedelta(hours=4))
    result = AC_SolarScheduler().run(
        state_factory(), projection_factory(forecast=forecast), config)

    assert _windows(result) == [(8, 16)]      # not (4, 16)


def test_old_hourly_files_give_the_same_windows(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock):
    """A control_config.yaml still naming the hourly files must not shrink every
    window to 15 min: the step comes from the data."""
    forecast = forecast_factory([20, 90, 150, 400, 120, 60], start=ac_solar_clock,
                                step=timedelta(hours=1))
    result = AC_SolarScheduler().run(state_factory(),
        projection_factory(forecast=forecast), config)

    assert _windows(result) == [(10, 13)]
    assert "670Wh" in result.bookings[0].reason        # 150 + 400 + 120 W for an hour each


def test_a_window_starts_and_ends_on_the_quarter(
        config, state_factory, projection_factory, ac_solar_clock):
    #       08:00 08:15 08:30 08:45 09:00 09:15
    watts = [20,   150,  400,  400,  120,  60]
    forecast = SolarForecast(fetched_at=ac_solar_clock, entries=[
        ForecastEntry(time=ac_solar_clock + timedelta(minutes=15 * i),
                      mppt150_w=0.0, mppt100_w=0.0, mppt_AC_w=w)
        for i, w in enumerate(watts)])
    result = AC_SolarScheduler().run(state_factory(),
        projection_factory(forecast=forecast), config)

    [booking] = result.bookings
    assert (booking.start.strftime("%H:%M"), booking.end.strftime("%H:%M")) == ("08:15", "09:15")
    assert "268Wh" in booking.reason                    # (150 + 400 + 400 + 120) W x 15 min


def test_the_quarter_we_are_in_still_counts(
        config, state_factory, projection_factory, forecast_factory, ac_solar_clock,
        monkeypatch):
    monkeypatch.setattr(forecast_ac_solar, "now", lambda: ac_solar_clock + timedelta(minutes=40))
    forecast = forecast_factory([200, 200], start=ac_solar_clock)
    result = AC_SolarScheduler().run(state_factory(),
        projection_factory(forecast=forecast), config)

    assert result.bookings[0].start == ac_solar_clock + timedelta(minutes=30)


def test_get_hour_is_the_mean_of_its_quarters(forecast_factory, ac_solar_clock):
    forecast = SolarForecast(fetched_at=ac_solar_clock, entries=[
        ForecastEntry(time=ac_solar_clock + timedelta(minutes=15 * i),
                      mppt150_w=w, mppt100_w=0.0)
        for i, w in enumerate([0, 100, 200, 300, 1000])])

    assert forecast.step == timedelta(minutes=15)
    assert forecast.get_hour(ac_solar_clock + timedelta(minutes=50)) == 150   # 08:00-09:00
    assert forecast.get_hour(ac_solar_clock + timedelta(hours=1)) == 1000
    assert forecast.get_hour(ac_solar_clock + timedelta(hours=5)) == 0.0
    hourly = forecast_factory([300, 500], start=ac_solar_clock, step=timedelta(hours=1))
    assert hourly.step == timedelta(hours=1)
    assert hourly.get_hour(ac_solar_clock + timedelta(minutes=59)) == 300


# ---------------------------------------------------------------------------
# The gateway client — unknown is not off
# ---------------------------------------------------------------------------

def test_the_client_speaks_names_and_booleans(monkeypatch):
    posted = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"value": 3, "on": True}

    monkeypatch.setattr(gateway_client.requests, "post",
                        lambda url, json=None, headers=None, timeout=None:
                        posted.update(url=url, body=json) or _Resp())
    monkeypatch.setattr(gateway_client.requests, "get",
                        lambda url, params=None, headers=None, timeout=None: _Resp())

    client = gateway_client.GatewayClient("http://gw:5101", api_key="k")
    assert client.command("multiplus_mode", True) is True
    assert posted["body"]["on"] is True, "never an integer — decision #5"
    assert posted["url"].endswith("/actuators/multiplus_mode")
    assert client.read("multiplus_mode") is True


def test_an_unreachable_gateway_reads_unknown_not_off(monkeypatch):
    def boom(*a, **kw):
        raise OSError("no route to host")

    monkeypatch.setattr(gateway_client.requests, "get", boom)
    monkeypatch.setattr(gateway_client.requests, "post", boom)

    client = gateway_client.GatewayClient("http://gw:5101")
    assert client.read("multiplus_mode") is None
    assert client.command("multiplus_mode", True) is False


# ---------------------------------------------------------------------------
# The whole graph, driven through the coordinator
# ---------------------------------------------------------------------------

@pytest.fixture
def system(config):
    gateway = FakeGateway(latency=1)
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)
    return SimpleNamespace(gateway=gateway, services=services, modes=modes,
                           coordinator=coordinator, config=config)


def tick_until(system, predicate, limit=10):
    for _ in range(limit):
        system.coordinator.tick(system.config)
        if predicate():
            return True
    return False


def want(system, *modes):
    """State this cycle's wants. Wholesale, because silence is release (A7)."""
    from ecowhen_power_system.control.coordinator import ModeRequest

    system.coordinator.set_agent_requests([
        ModeRequest(mode=m, active=True, agent=agent) for m, agent in modes
    ])


def test_dc_solar_holds_both_chargers_and_never_switches_them_off(system):
    """One mode, two chargers — and letting go of it must not stop the array.

    The risk here is the mirror image of the wallbox's: `mppt_charger_default_on` is
    True, so a release reverts to *on*. A mode nobody asks for switching the solar
    charging off would be the expensive way to find that out.
    """
    want(system, ("dc_solar", "user"))
    assert tick_until(system, lambda: system.modes["dc_solar"].state == "active")
    assert system.gateway.actual["mppt150_mode"] is True
    assert system.gateway.actual["mppt100_mode"] is True

    want(system)                                    # silence is release
    for _ in range(3):
        system.coordinator.tick(system.config)
    assert ("mppt150_mode", False) not in system.gateway.commands
    assert ("mppt100_mode", False) not in system.gateway.commands


def test_dc_solar_switches_the_chargers_off_once_the_default_says_off(config):
    """With the knob flipped the mode is a real lever: no requester, no charging."""
    config.services.mppt_charger_default_on = False
    gateway = FakeGateway(latency=1)
    services, modes = actuation.build(gateway, config)
    system = SimpleNamespace(gateway=gateway, services=services, modes=modes,
                             coordinator=Coordinator(services, modes), config=config)

    want(system, ("dc_solar", "user"))
    assert tick_until(system, lambda: system.modes["dc_solar"].state == "active")

    want(system)
    assert tick_until(system, lambda: gateway.actual["mppt150_mode"] is False)
    assert gateway.actual["mppt100_mode"] is False


def test_the_wallbox_waits_for_the_inverter(system):
    """The plan's live round trip, off-device: activate → services converge → plug on.

    The ordering is never stated here. It falls out of `required_services`, which is
    the entire point of the refactor.
    """
    want(system, ("wallbox", "user_agent"))

    system.coordinator.tick(system.config)
    assert ("wallbox_relay", True) not in system.gateway.commands, \
        "the plug must not be driven before its prerequisites are satisfied"

    assert tick_until(system, lambda: system.modes["wallbox"].state == "active")
    assert system.gateway.actual["multiplus_mode"] is True
    assert system.gateway.actual["wallbox_relay"] is True

    order = [a for a, on in system.gateway.commands if on]
    assert order.index("wallbox_relay") > order.index("multiplus_mode")


def test_the_plug_drops_before_the_services_do(system):
    want(system, ("wallbox", "user_agent"))
    assert tick_until(system, lambda: system.modes["wallbox"].state == "active")
    system.gateway.commands.clear()

    want(system)
    assert tick_until(system, lambda: system.gateway.actual["multiplus_mode"] is False)
    assert system.modes["wallbox"].state == "inactive"

    offs = [a for a, on in system.gateway.commands if not on]
    assert offs.index("wallbox_relay") < offs.index("multiplus_mode"), \
        "the inverter must not vanish from under a live plug"


def test_a_safety_cut_is_not_fought_by_the_plugs_own_service(system):
    """The reason the primary is released in the declare pass, not the reconcile.

    Safety cuts `ac_inverter_relay` by direct command and blocks `ac_solar` in the
    same cycle. The plug is a service now, so if the release came a pass later the
    service would see target=on, actual=off and drive it straight back on.
    """
    from ecowhen_power_system.control.coordinator import ModeBlock

    want(system, ("ac_solar", "user_agent"))
    assert tick_until(system, lambda: system.modes["ac_solar"].state == "active")

    system.gateway.command("ac_inverter_relay", False)      # safety, immediate
    system.gateway.commands.clear()
    want(system, ("ac_solar", "user_agent"))                # still wanted
    system.coordinator.set_agent_blocks(
        [ModeBlock("ac_solar", "system_safety", "battery hot")])
    system.coordinator.tick(system.config)

    assert ("ac_inverter_relay", True) not in system.gateway.commands


def test_the_fan_stays_up_while_cooling_still_wants_it(system):
    """Reference counting is the reason cooling is a mode and not a write."""
    want(system, ("wallbox", "soc_wallbox_charge"), ("cooling", "system_safety"))
    assert tick_until(system, lambda: system.modes["wallbox"].state == "active")

    want(system, ("cooling", "system_safety"))
    assert tick_until(system, lambda: system.modes["wallbox"].state == "inactive")

    assert system.services["mppt100_dc_load"].required_by == {"cooling"}
    assert system.gateway.actual["mppt100_load"] is True

    want(system)
    assert tick_until(system, lambda: system.gateway.actual["mppt100_load"] is False)


def test_an_unreachable_actuator_waits_instead_of_driving_blind(config):
    """`None` is unknown, and unknown is not a mismatch (A7)."""
    from ecowhen_power_system.control.coordinator import ModeRequest

    gateway = FakeGateway(unreachable=["multiplus_mode"])
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)
    coordinator.set_agent_requests([ModeRequest("wallbox", True, "user_agent")])

    for _ in range(6):
        coordinator.tick(config)

    assert ("multiplus_mode", True) not in gateway.commands
    assert services["multiplus_ac"].phase == "converging"
    # And it keeps going to the device: the Gateway answers reads from memory now,
    # and nothing else would ever refresh an entry that reads unknown — a service
    # never writes blind, so it would wait forever on a device that had come back.
    assert ("multiplus_mode", 0) in gateway.reads


def test_an_unreadable_actuator_nobody_wants_is_left_alone(config):
    """The three plugs that spammed the log. Unknown, at rest, nothing to converge
    to: the service reads the Gateway's memory once a tick and stops there."""
    from ecowhen_power_system.control.coordinator import ModeRequest

    gateway = FakeGateway(unreachable=["wallbox_relay"])
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)

    for _ in range(3):
        coordinator.tick(config)

    assert services["wallbox_charger"].phase == "idle"
    assert all(max_age is None for _, max_age in gateway.reads)

    # Wanted, and it goes back to the hardware on the same tick.
    coordinator.set_agent_requests([ModeRequest("wallbox", True, "user_agent")])
    for _ in range(4):
        coordinator.tick(config)
    assert ("wallbox_relay", 0) in gateway.reads


# ---------------------------------------------------------------------------
# The process
# ---------------------------------------------------------------------------

@pytest.fixture
def unit(runtime_dirs, config):
    from ecowhen_power_system.control_main import ControlUnit

    unit = ControlUnit(config, gateway=FakeGateway())
    unit.forecast_provider = SimpleNamespace(get=lambda: None)
    return unit


def test_a_stale_state_holds_every_mode_off(unit, runtime_dirs):
    """Control treats a dead Power System as a safety event: no measurements, no
    permission to run loads."""
    write_state(runtime_dirs, timestamp=(now() - timedelta(hours=1)).isoformat())

    status = unit.cycle()

    assert status["inhibited"] is True
    assert "state unavailable" in status["inhibit_reason"]


def test_a_cycle_publishes_both_status_files(unit, runtime_dirs):
    write_state(runtime_dirs)
    unit.cycle()

    modes = json.loads(runtime_dirs.MODES_STATUS_PATH.read_text())
    services = json.loads(runtime_dirs.SERVICES_STATUS_PATH.read_text())
    assert set(modes["modes"]) == {
        "wallbox", "ac_solar", "ac_other", "cooling", "main_ac", "dc_solar",
    }
    assert set(services["services"]) == {
        "multiplus_ac", "mppt100_dc_load", "mppt150_charger", "mppt100_charger",
        "wallbox_charger", "deye_inverter", "other_ac_supply",
    }


def test_the_user_request_file_activates_a_mode(unit, runtime_dirs):
    write_state(runtime_dirs, SOC_counted=0.5)      # too low for the SOC agent to ask
    runtime_dirs.MODE_REQUESTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    runtime_dirs.MODE_REQUESTS_PATH.write_text(json.dumps({"modes": ["wallbox"]}))

    for _ in range(6):
        status = unit.cycle()

    assert status["modes"]["wallbox"]["state"] == "active"
    assert unit.gateway.actual["wallbox_relay"] is True


def _slow_agent(bookings_from, bookings_until):
    """A planning agent that publishes one booking and counts its own runs."""
    from ecowhen_power_system.control.agents.base import AgentResult, BaseAgent
    from ecowhen_power_system.control.coordinator import Booking

    # Subclasses the real base class rather than restating its protocol: an agent
    # gained `interval` and a duplicate would have kept passing until it didn't.
    class Slow(BaseAgent):
        name = "slow_agent"
        interval_seconds = 300
        runs = 0
        enabled = True

        def is_enabled(self, config):
            return self.enabled

        def run(self, state, projection, config):
            Slow.runs += 1
            return AgentResult(agent_name=self.name, rationale="window",
                               bookings=[Booking(mode="wallbox",
                                                 start=bookings_from,
                                                 end=bookings_until)])

    return Slow()


def test_a_planning_agents_booking_survives_the_ticks_between_planning_cycles(unit,
                                                                             runtime_dirs):
    """A plan stands until its own agent revises it.

    The coordinator recomputes wants every tick and treats silence as release, so an
    agent that speaks every 5 minutes would lose its mode on the next tick if the
    booking did not carry the interval itself.
    """
    write_state(runtime_dirs)
    t = now()
    agent = _slow_agent(t - timedelta(minutes=5), t + timedelta(hours=1))

    unit.agents = [agent]
    for _ in range(4):
        unit.cycle()

    assert agent.runs == 1, "the slow agent must not be re-run every cycle"
    assert unit.modes["wallbox"].requesters == {"slow_agent"}


def test_a_booking_releases_the_mode_when_its_interval_ends(unit, runtime_dirs):
    """The boundary is honoured on the tick, not on the planning cycle."""
    write_state(runtime_dirs)
    t = now()
    unit.agents = [_slow_agent(t - timedelta(hours=2), t + timedelta(seconds=30))]

    unit.cycle()
    assert unit.modes["wallbox"].requesters == {"slow_agent"}

    # One tick later the window has closed. The agent has not run again and does not
    # need to: the booking says when it ends.
    unit.cycle(t_now=t + timedelta(minutes=1))
    assert unit.modes["wallbox"].requesters == set()


def test_a_disabled_planning_agent_stops_driving_its_plan(unit, runtime_dirs):
    """A plan outlives its author, so being switched off has to drop it."""
    write_state(runtime_dirs)
    t = now()
    agent = _slow_agent(t - timedelta(minutes=5), t + timedelta(hours=4))
    unit.agents = [agent]

    unit.cycle()
    assert unit.modes["wallbox"].requesters == {"slow_agent"}

    agent.enabled = False
    unit.cycle()
    assert unit.modes["wallbox"].requesters == set()


def test_an_agent_that_raises_stops_driving_its_plan(unit, runtime_dirs):
    """Same bound, other cause: it has told us nothing, so it speaks for nothing."""
    write_state(runtime_dirs)
    t = now()
    agent = _slow_agent(t - timedelta(minutes=5), t + timedelta(hours=4))
    unit.agents = [agent]

    unit.cycle()
    assert unit.modes["wallbox"].requesters == {"slow_agent"}

    def boom(projection, config):
        raise RuntimeError("forecast unreachable")

    agent.run = boom
    unit.cycle(t_now=now() + timedelta(minutes=10))   # forces a planning cycle
    assert unit.modes["wallbox"].requesters == set()


# ---------------------------------------------------------------------------
# Per-agent intervals, and the latch that makes them safe
# ---------------------------------------------------------------------------

def _interval_agent(seconds):
    """An agent on its own clock that wants the wallbox *now*, not on a calendar."""
    from ecowhen_power_system.control.agents.base import AgentResult, BaseAgent
    from ecowhen_power_system.control.coordinator import ModeRequest

    class Periodic(BaseAgent):
        name = "interval_agent"
        interval_seconds = seconds
        runs = 0
        enabled = True

        def is_enabled(self, config):
            return self.enabled

        def run(self, state, projection, config):
            Periodic.runs += 1
            return AgentResult(
                agent_name=self.name, rationale="wants it",
                requests=[ModeRequest("wallbox", True, self.name, "test")])

    return Periodic()


def test_an_agent_runs_on_its_own_interval_not_every_tick(unit, runtime_dirs):
    write_state(runtime_dirs)
    t = now()
    agent = _interval_agent(300)
    unit.agents = [agent]

    for i in range(4):
        unit.cycle(t_now=t + timedelta(seconds=10 * i))
    assert agent.runs == 1

    unit.cycle(t_now=t + timedelta(seconds=300))
    assert agent.runs == 2


def test_a_slow_agents_request_survives_the_ticks_between_its_runs(unit, runtime_dirs):
    """The latch. Without it a 5-minute agent releases the wallbox 29 ticks out of 30.

    The coordinator resolves requests wholesale every tick and treats absence as
    release, so an agent that did not run must still be answered for.
    """
    write_state(runtime_dirs)
    t = now()
    unit.agents = [_interval_agent(300)]

    for i in range(4):
        unit.cycle(t_now=t + timedelta(seconds=10 * i))
        assert unit.modes["wallbox"].requesters == {"interval_agent"}, \
            "the mode must not flap on the ticks between the agent's runs"


def test_a_slow_agent_that_changes_its_mind_is_heard_on_its_next_run(unit,
                                                                    runtime_dirs):
    """Latched is not latched forever: a run replaces the answer wholesale."""
    write_state(runtime_dirs)
    t = now()
    agent = _interval_agent(300)
    unit.agents = [agent]

    unit.cycle(t_now=t)
    assert unit.modes["wallbox"].requesters == {"interval_agent"}

    from ecowhen_power_system.control.agents.base import AgentResult
    agent.run = lambda projection, config: AgentResult(
        agent_name=agent.name, rationale="not any more")

    unit.cycle(t_now=t + timedelta(seconds=60))
    assert unit.modes["wallbox"].requesters == {"interval_agent"}, \
        "not due yet — the old answer still stands"

    unit.cycle(t_now=t + timedelta(seconds=300))
    assert unit.modes["wallbox"].requesters == set()


def test_a_disabled_agent_drops_its_latched_request_too(unit, runtime_dirs):
    """The plan and the latch are both how an agent speaks. Dropping half of it
    would leave a switched-off agent still holding the wallbox on."""
    write_state(runtime_dirs)
    t = now()
    agent = _interval_agent(300)
    unit.agents = [agent]

    unit.cycle(t_now=t)
    assert unit.modes["wallbox"].requesters == {"interval_agent"}

    agent.enabled = False
    unit.cycle(t_now=t + timedelta(seconds=10))
    assert unit.modes["wallbox"].requesters == set()


def test_an_agent_that_raises_drops_its_latched_request_too(unit, runtime_dirs):
    write_state(runtime_dirs)
    t = now()
    agent = _interval_agent(300)
    unit.agents = [agent]

    unit.cycle(t_now=t)
    assert unit.modes["wallbox"].requesters == {"interval_agent"}

    def boom(projection, config):
        raise RuntimeError("nope")

    agent.run = boom
    unit.cycle(t_now=t + timedelta(seconds=300))
    assert unit.modes["wallbox"].requesters == set()


def test_the_interval_is_overridable_from_the_config(unit, runtime_dirs):
    agent = _interval_agent(300)
    unit.config.agents.interval_agent.interval_seconds = 30
    assert agent.interval(unit.config) == 30

    unit.config.agents.interval_agent.interval_seconds = None
    assert agent.interval(unit.config) == 300, "None means the agent's own"


def test_an_inhibit_suppresses_the_calendar_without_deleting_it(unit, runtime_dirs):
    """A safety trip must not silently wipe what the planning agents worked out."""
    write_state(runtime_dirs)
    t = now()
    unit.agents = [_slow_agent(t - timedelta(minutes=5), t + timedelta(hours=4))]

    unit.cycle()
    assert unit.modes["wallbox"].requesters == {"slow_agent"}

    unit.coordinator.inhibit("test")
    unit.coordinator.tick(unit.config)
    assert unit.modes["wallbox"].requesters == set()
    assert unit.coordinator.schedule()["bookings"], "the plan itself must survive"

    unit.coordinator.clear_inhibit()
    unit.coordinator.tick(unit.config)
    assert unit.modes["wallbox"].requesters == {"slow_agent"}


def test_manual_runs_safety_only_and_drives_nothing(unit, runtime_dirs):
    """`control_mode: manual` pauses the graph — it does not tear it down.

    An inhibit would release the requesters and let every service revert to its
    default, which is a write. Manual must leave the hardware exactly where the
    person at the box put it, and resume from where it was.
    """
    write_state(runtime_dirs)
    agent = _interval_agent(0)
    unit.agents = [agent]

    unit.cycle()
    assert unit.modes["wallbox"].requesters == {"interval_agent"}
    assert unit.gateway.commands, "auto drives the prerequisites"

    unit.config.control_mode = "manual"
    unit.reload_config = lambda: None      # or the YAML default would put it back
    runs, frozen = agent.runs, unit.modes["wallbox"].state
    unit.gateway.commands.clear()

    for _ in range(4):
        status = unit.cycle()
    assert status["control_mode"] == "manual"
    assert unit.gateway.commands == [], "manual never writes hardware"
    assert agent.runs == runs, "only the safety agent runs in manual"
    assert unit.modes["wallbox"].state == frozen, "the graph is paused, not ticking"
    assert unit.modes["wallbox"].requesters == {"interval_agent"}, \
        "paused, not released — auto resumes where it left off"

    unit.config.control_mode = "auto"
    for _ in range(4):
        unit.cycle()
    assert unit.modes["wallbox"].state == "active", "and the graph converges again"


def test_a_control_mode_that_is_neither_is_refused_at_load():
    """Silently defaulting would read as configured and run the wrong half."""
    with pytest.raises(ValueError, match="control_mode"):
        ControlConfig.from_dict({"control_mode": "semi"})


# ---------------------------------------------------------------------------
# The round trip the plan asks for, end to end and off-device
# ---------------------------------------------------------------------------
#
# Real Control -> real HTTP routing -> real Gateway -> real registry -> the fake
# bus and two stubbed device protocols. The only fakes are the wires.
#
# This is the one test that pins the actuator *names* Control speaks against the
# registry discovery actually resolves: `multiplus_mode`, `mppt100_load`,
# `wallbox_relay` (A16 renamed the last two after Phase 1 — nothing consumed them
# then, and this is what "nothing consumed them" stops being true).

class _Bridged:
    """A requests-shaped answer wrapping a Flask test-client response."""

    def __init__(self, response):
        self._response = response

    def raise_for_status(self):
        if self._response.status_code >= 400:
            raise OSError(f"HTTP {self._response.status_code}: "
                          f"{self._response.get_json()}")

    def json(self):
        return self._response.get_json()


@pytest.fixture
def wired(fake_bus, bus_values, runtime_dirs, monkeypatch):
    """Control talking to a live Gateway over its real routes."""
    from urllib.parse import urlsplit

    from ecowhen_power_system import config_default, discovery
    from ecowhen_power_system.control_main import ControlUnit
    from ecowhen_power_system.gateway import transports
    from ecowhen_power_system.gateway.app import create_app
    from conftest import MPPT100

    system_config, _ = discovery.discover(fake_bus, config_default)
    discovery.save_system_configuration(system_config, runtime_dirs.SYSTEM_CONFIG_PATH)

    monkeypatch.setenv("ECOPS_API_KEY", "k")
    app = create_app(bus=fake_bus)
    app.config["TESTING"] = True
    http = app.test_client()

    # vregd, standing in for the fan's VE.Direct register. Writing the register's
    # 4/0 shows up on D-Bus as 1/0 — the A9 asymmetry, reproduced, because the bus
    # is not the register read back and a service that conflated the two would drive
    # a running fan until its retries ran out. The load current moves with it: the
    # state says the output is switched on, current says something is turning, and a
    # fake that never draws any is a fake fan that never comes on.
    class _Vregd:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(args, **kwargs):
        if "-s" in args:
            written = int(args[args.index("-s") + 2].split(":")[1])
            bus_values[MPPT100]["/Load/State"] = 1 if written else 0
            bus_values[MPPT100]["/Load/I"] = 0.1 if written else 0.0
        return _Vregd()

    monkeypatch.setattr(transports.subprocess, "run", fake_run)

    plugs = {}

    # One `get`, because `transports.requests` and `gateway_client.requests` are the
    # same module object: the Gateway's carry a Tasmota `cmnd` and go to the plug,
    # everything else is Control's (perhaps with a `max_age`) and goes to the Gateway.
    def fake_get(url, params=None, headers=None, timeout=None):
        if not params or "cmnd" not in params:
            return _Bridged(http.get(urlsplit(url).path, query_string=params,
                                     headers=headers))
        cmnd = params["cmnd"].split()
        if len(cmnd) > 1:
            plugs[url] = cmnd[1] == "1"
        return _Bridged(SimpleNamespace(
            status_code=200,
            get_json=lambda: {"POWER": "ON" if plugs.get(url) else "OFF"}))

    def fake_post(url, json=None, headers=None, timeout=None):
        return _Bridged(http.post(urlsplit(url).path, json=json, headers=headers))

    monkeypatch.setattr(gateway_client.requests, "get", fake_get)
    monkeypatch.setattr(gateway_client.requests, "post", fake_post)

    unit = ControlUnit(ControlConfig())
    unit.forecast_provider = SimpleNamespace(get=lambda: None)
    return SimpleNamespace(unit=unit, http=http, bus=bus_values, plugs=plugs)


def test_activating_the_wallbox_reaches_the_hardware(wired, runtime_dirs):
    """POST /control/modes/wallbox/activate → services converge → the plug goes on."""
    from conftest import MULTIPLUS

    write_state(runtime_dirs, SOC_counted=0.5)      # the SOC agent stays out of it
    wired.bus[MULTIPLUS]["/Mode"] = 4               # inverter off to begin with

    assert wired.http.post("/control/modes/wallbox/activate",
                           headers={"X-API-Key": "k"}).status_code == 200

    for _ in range(6):
        status = wired.unit.cycle()

    assert status["modes"]["wallbox"]["state"] == "active"
    assert wired.bus[MULTIPLUS]["/Mode"] == 3, "derived from the component's mapping"
    assert any(on for on in wired.plugs.values())

    services = json.loads(runtime_dirs.SERVICES_STATUS_PATH.read_text())["services"]
    assert services["multiplus_ac"]["phase"] == "satisfied"


def test_the_ac_plug_modes_bring_mains_up_first_and_leave_the_fan_alone(wired,
                                                                       runtime_dirs):
    """`ac_solar` and `ac_other` each own one plug and share the inverter.

    The fan assertion is the point of the pair: they are not wallbox. A mode that
    quietly required more than it needs would run the fan for hours for nothing.
    """
    from ecowhen_power_system import config_default
    from conftest import MPPT100, MULTIPLUS

    urls = {c.short_name: getattr(c, "url", None)
            for c in config_default.system_components}
    write_state(runtime_dirs, SOC_counted=0.5)
    wired.bus[MULTIPLUS]["/Mode"] = 4

    for mode in ("ac_solar", "ac_other"):
        assert wired.http.post(f"/control/modes/{mode}/activate",
                               headers={"X-API-Key": "k"}).status_code == 200

    for _ in range(6):
        status = wired.unit.cycle()

    assert status["modes"]["ac_solar"]["state"] == "active"
    assert status["modes"]["ac_other"]["state"] == "active"
    assert wired.bus[MULTIPLUS]["/Mode"] == 3, "both needed mains first"
    assert wired.plugs[f"{urls['ac_inverter']}/cm"] is True, "the Deye's mains"
    assert wired.plugs[f"{urls['ac_other']}/cm"] is True
    assert f"{urls['wallbox']}/cm" not in wired.plugs, "neither owns the wallbox"
    assert wired.bus[MPPT100]["/Load/State"] == 0, "and neither wants the fan"

    # One service, two holders: the inverter stays up until the second lets go.
    services = json.loads(runtime_dirs.SERVICES_STATUS_PATH.read_text())["services"]
    assert set(services["multiplus_ac"]["requirers"]) == {"ac_solar", "ac_other"}


def test_the_spare_socket_yields_to_the_wallbox(wired, runtime_dirs):
    """End to end: both wanted, one AC budget, and the spare gives way.

    Neither the wallbox nor any agent knows this rule — `ac_other` declares it
    against itself, and the coordinator resolves it before anything is driven.
    """
    from ecowhen_power_system import config_default

    urls = {c.short_name: getattr(c, "url", None)
            for c in config_default.system_components}
    other, box = f"{urls['ac_other']}/cm", f"{urls['wallbox']}/cm"
    write_state(runtime_dirs, SOC_counted=0.5)
    auth = {"X-API-Key": "k"}

    wired.http.post("/control/modes/ac_other/activate", headers=auth)
    for _ in range(6):
        status = wired.unit.cycle()
    assert status["modes"]["ac_other"]["state"] == "active"
    assert wired.plugs[other] is True

    wired.http.post("/control/modes/wallbox/activate", headers=auth)
    for _ in range(6):
        status = wired.unit.cycle()

    assert wired.plugs[other] is False, "the spare socket let go"
    assert wired.plugs[box] is True
    assert status["modes"]["ac_other"]["blockers"] == ["mode:wallbox"]
    assert status["modes"]["ac_other"]["requesters"] == ["user"], "still wanted"

    # The wallbox finishes; the standing want takes effect again on its own.
    wired.http.post("/control/modes/wallbox/deactivate", headers=auth)
    for _ in range(6):
        status = wired.unit.cycle()

    assert status["modes"]["ac_other"]["state"] == "active"
    assert wired.plugs[other] is True
    assert wired.plugs[box] is False


def test_a_user_booking_reaches_the_hardware_when_its_interval_opens(wired,
                                                                    runtime_dirs):
    """The calendar, end to end: POST a future interval, and nothing happens until
    the clock is inside it — at which point the same convergence runs."""
    from conftest import MULTIPLUS

    write_state(runtime_dirs, SOC_counted=0.5)
    wired.bus[MULTIPLUS]["/Mode"] = 4
    t = now()

    assert wired.http.post(
        "/control/modes/wallbox/activate", headers={"X-API-Key": "k"},
        json={"from": (t + timedelta(hours=2)).isoformat(),
              "until": (t + timedelta(hours=4)).isoformat()},
    ).status_code == 200

    for _ in range(6):
        status = wired.unit.cycle()
    assert status["modes"]["wallbox"]["state"] == "inactive"
    assert wired.bus[MULTIPLUS]["/Mode"] == 4, "a future booking must not act now"

    # Inside the window. The agents are unchanged; only the clock moved.
    for i in range(6):
        status = wired.unit.cycle(t_now=t + timedelta(hours=3, minutes=i))

    assert status["modes"]["wallbox"]["state"] == "active"
    assert wired.bus[MULTIPLUS]["/Mode"] == 3
    assert any(on for on in wired.plugs.values())

    schedule = json.loads(runtime_dirs.MODE_SCHEDULE_PATH.read_text())
    assert [b["source"] for b in schedule["bookings"]] == ["user"]


def test_deactivating_puts_it_all_back(wired, runtime_dirs):
    from conftest import MPPT100, MULTIPLUS

    write_state(runtime_dirs, SOC_counted=0.5)
    auth = {"X-API-Key": "k"}
    wired.http.post("/control/modes/wallbox/activate", headers=auth)
    for _ in range(6):
        wired.unit.cycle()

    wired.http.post("/control/modes/wallbox/deactivate", headers=auth)
    for _ in range(6):
        status = wired.unit.cycle()

    assert status["modes"]["wallbox"]["state"] == "inactive"
    assert not any(on for on in wired.plugs.values())
    assert wired.bus[MULTIPLUS]["/Mode"] == 4
    assert wired.bus[MPPT100]["/Load/I"] == 0.0, "the fan stopped drawing current"


# ---------------------------------------------------------------------------
# The forecast provider's own clock
# ---------------------------------------------------------------------------

def test_a_failed_forecast_fetch_is_not_retried_every_cycle(monkeypatch):
    """Three 10 s HTTP timeouts per cycle would occupy the whole 10 s loop.

    So the *attempt* is what is timed, not the result: while computepi is down the
    provider answers from `retry_minutes` and touches the network on that clock only.
    """
    from ecowhen_power_system.control.forecast import SolarForecastProvider

    provider = SolarForecastProvider(ControlConfig().forecast)
    attempts = []

    def boom():
        attempts.append(now())
        raise RuntimeError("computepi unreachable")

    provider._fetch = boom

    t = now()
    for i in range(6):
        monkeypatch.setattr("ecowhen_power_system.control.forecast.now",
                            lambda t=t + timedelta(seconds=10 * i): t)
        assert provider.get() is None
    assert len(attempts) == 1, "one attempt per retry_minutes, not one per cycle"

    monkeypatch.setattr("ecowhen_power_system.control.forecast.now",
                        lambda: t + timedelta(minutes=6))
    provider.get()
    assert len(attempts) == 2, "and it does try again once the interval has passed"


# ---------------------------------------------------------------------------
# The decision log's bound
# ---------------------------------------------------------------------------

def test_the_decision_log_keeps_only_the_last_entries(tmp_path):
    """Bounded, and trimmed amortised — the file sits between N and 2N lines.

    Rewriting on every append would cost the box's flash N times what appending
    does, which is the opposite of what bounding the file is for.
    """
    from ecowhen_power_system.control.decision_log import DecisionLog

    log = DecisionLog(tmp_path / "control_log.jsonl", max_entries=30)
    for i in range(200):
        log.append({"agent": "cycle", "i": i})
        assert len(log._path.read_text().splitlines()) <= 60

    entries = log.tail(100)
    assert len(entries) <= 60
    assert entries[-1]["i"] == 199, "the newest entry always survives"
    assert log.tail(30)[0]["i"] >= 200 - 60, "and the oldest are the ones dropped"


def test_an_unbounded_decision_log_still_grows(tmp_path):
    from ecowhen_power_system.control.decision_log import DecisionLog

    log = DecisionLog(tmp_path / "control_log.jsonl")
    for i in range(100):
        log.append({"agent": "cycle", "i": i})
    assert len(log.tail(1000)) == 100


def test_the_write_at_a_bookings_end_names_the_booking(system):
    """2026-11-24: the wallbox dropped at 12:00 and nothing could say why.

    The off-write follows a *release*, so nobody holds the service any more — the
    command must still name who let go, and the booking they let go of.
    """
    from ecowhen_power_system.control.coordinator import Booking
    start = datetime(2026, 11, 24, 10, 0, tzinfo=TZ)
    end = start + timedelta(hours=2)
    system.coordinator.set_plan("wallbox_optimal_charge", [
        Booking(mode="wallbox", start=start, end=end, reason="optimal charge")])

    for _ in range(8):
        system.coordinator.tick(system.config, start + timedelta(hours=1))
    assert system.gateway.actual.get("wallbox_relay") is True
    on = [c for c in system.gateway.context if c[:2] == ("wallbox_relay", True)][0]
    assert on[2] == "wallbox_charger ← wallbox ← wallbox_optimal_charge"

    for _ in range(4):
        system.coordinator.tick(system.config, end + timedelta(seconds=2))
    off = [c for c in system.gateway.context if c[:2] == ("wallbox_relay", False)][0]
    assert off[2] == "wallbox_charger ← wallbox ← nobody"
    assert off[3] == ("wallbox: released by wallbox_optimal_charge "
                      "(booking 10:00–12:00 optimal charge)")


def test_a_forced_plug_nobody_requires_is_still_reread(config):
    """Safe mode: nothing requires the wallbox, but it is forced off. A plug switched
    on at its button must be seen, so the read caps the cache's age like a wanted
    one does — otherwise memory says "off" until the next write, which never comes."""
    gateway = FakeGateway()
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)
    coordinator.set_safe_mode("test: drill")
    coordinator.tick(config)

    assert not services["wallbox_charger"].required_by
    assert ("wallbox_relay", config.services.required_max_age_seconds) in gateway.reads

    gateway.actual["wallbox_relay"] = True        # the button
    coordinator.tick(config)
    assert gateway.actual["wallbox_relay"] is False


def test_a_forced_plug_that_cannot_be_read_is_converging_not_idle(config):
    """Unknown in safe mode is not known to be off: it must not read as settled."""
    gateway = FakeGateway(unreachable=["wallbox_relay"])
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)
    coordinator.set_safe_mode("test: drill")
    for _ in range(2):
        coordinator.tick(config)

    assert services["wallbox_charger"].phase == "converging"
    assert ("wallbox_relay", True) not in gateway.commands


def test_a_required_plug_is_not_trusted_from_memory_forever(config):
    """2026-11-24: the wallbox plug went off behind the Gateway's back and read "on"
    from its cache for 57 minutes. A wanted actuator caps the cache's age."""
    from ecowhen_power_system.control.coordinator import ModeRequest

    gateway = FakeGateway()
    services, modes = actuation.build(gateway, config)
    coordinator = Coordinator(services, modes)
    coordinator.set_agent_requests([ModeRequest("wallbox", True, "user")])
    for _ in range(6):
        coordinator.tick(config)
    assert gateway.actual["wallbox_relay"] is True
    assert ("wallbox_relay", config.services.required_max_age_seconds) in gateway.reads

    gateway.actual["wallbox_relay"] = False       # Tasmota timer, button, reboot…
    coordinator.tick(config)
    assert gateway.actual["wallbox_relay"] is True


# ---------------------------------------------------------------------------
# Safe mode — everything off, the chargers only while the battery needs them
# ---------------------------------------------------------------------------

ACTUATORS = ("multiplus_mode", "mppt100_load", "mppt150_mode", "mppt100_mode",
             "wallbox_relay", "ac_inverter_relay", "ac_other_relay")
CHARGERS = ("mppt150_mode", "mppt100_mode")


def set_safe_mode(paths_mod, active=True, text=None):
    """safe_mode.json as the Gateway writes it."""
    paths_mod.SAFE_MODE_PATH.write_text(text if text is not None else json.dumps(
        {"active": active, "since": now().isoformat(), "source": "test",
         "reason": "drill"}))


def switched_on(gateway):
    return {a for a in ACTUATORS if gateway.actual.get(a)}


def wallbox_up(unit, runtime_dirs):
    """The user's wallbox running, the chargers on their default — the state safe
    mode has to tear down."""
    write_state(runtime_dirs)
    unit.agents = []
    runtime_dirs.MODE_REQUESTS_PATH.write_text(json.dumps({"modes": ["wallbox"]}))
    for _ in range(6):
        unit.cycle()
    assert {"wallbox_relay", "multiplus_mode", *CHARGERS} <= switched_on(unit.gateway)


def test_safe_mode_drives_every_service_off_even_the_chargers(unit, runtime_dirs):
    wallbox_up(unit, runtime_dirs)                  # SOC 0.8, chargers default_on

    set_safe_mode(runtime_dirs)
    for _ in range(4):
        status = unit.cycle()

    assert switched_on(unit.gateway) == set()
    assert status["safe_mode"] == {"active": True, "reason": "test: drill",
                                   "chargers_on": False}
    assert all(s["target_on"] is False and s["forced"] is False
               for s in status["services"].values())
    assert status["modes"]["wallbox"]["state"] == "inactive"
    assert status["modes"]["wallbox"]["requesters"] == [], \
        "the user's standing want is ignored while safe"
    off = [c for c in unit.gateway.context if c[:2] == ("wallbox_relay", False)][-1]
    assert off[2] == "wallbox_charger ← safe_mode"
    assert off[3] == "safe mode: test: drill"


def test_safe_mode_releases_a_failed_mode_and_a_burnt_budget_drives_again(system,
                                                                         monkeypatch):
    gw = system.gateway
    stuck = {"multiplus_mode", "ac_inverter_relay"}
    real = gw.command

    def command(actuator, on, source="", reason=""):
        if actuator in stuck:                       # accepted, and ignored
            gw.commands.append((actuator, on))
            return True
        return real(actuator, on, source, reason)

    monkeypatch.setattr(gw, "command", command)
    gw.actual["ac_inverter_relay"] = True          # on behind Control's back
    want(system, ("wallbox", "user"))
    assert tick_until(system, lambda: system.modes["wallbox"].state == "failed", 12)
    assert system.services["multiplus_ac"].required_by == {"wallbox"}, \
        "failed holds its prerequisite"
    assert system.services["deye_inverter"].phase == "failed"

    stuck.clear()                                   # the hardware would obey now
    system.coordinator.set_safe_mode("test: drill")
    assert tick_until(system, lambda: gw.actual["ac_inverter_relay"] is False, 4), \
        "the forced target gets a fresh budget"
    assert system.modes["wallbox"].state == "inactive"
    assert system.services["multiplus_ac"].required_by == set()


def test_safe_mode_beats_manual(unit, runtime_dirs):
    wallbox_up(unit, runtime_dirs)
    unit.config.control_mode = "manual"
    unit.reload_config = lambda: None

    set_safe_mode(runtime_dirs)
    for _ in range(4):
        status = unit.cycle()

    assert status["control_mode"] == "manual"
    assert switched_on(unit.gateway) == set()

    # R-11: released in manual, the services stop showing the override at once,
    # even though nothing reconciles until auto.
    set_safe_mode(runtime_dirs, active=False)
    status = unit.cycle()
    assert all(s["forced"] is None for s in status["services"].values())
    assert unit.gateway.commands[-1][1] is False, "and nothing was driven"


def test_a_restart_in_safe_mode_drives_everything_off(runtime_dirs, config):
    from ecowhen_power_system.control_main import ControlUnit

    gateway = FakeGateway()
    gateway.actual = {a: True for a in ACTUATORS}
    set_safe_mode(runtime_dirs)
    write_state(runtime_dirs)

    unit = ControlUnit(config, gateway=gateway)
    unit.forecast_provider = SimpleNamespace(get=lambda: None)
    unit.agents = []
    unit.cycle()
    unit.cycle()

    assert switched_on(gateway) == set()


def test_safetys_cooling_request_is_ignored_in_safe_mode(unit, runtime_dirs, monkeypatch):
    from ecowhen_power_system.control.agents.base import AgentResult
    from ecowhen_power_system.control.coordinator import ModeRequest

    write_state(runtime_dirs)
    unit.agents = []
    monkeypatch.setattr(unit.safety, "run", lambda projection, cfg: AgentResult(
        agent_name="system_safety", rationale="hot",
        requests=[ModeRequest("cooling", True, "system_safety")]))
    for _ in range(3):
        unit.cycle()
    assert unit.modes["cooling"].state == "active"      # it works when not safe

    set_safe_mode(runtime_dirs)
    for _ in range(3):
        unit.cycle()
    assert unit.modes["cooling"].requesters == set()
    assert unit.gateway.actual["mppt100_load"] is False


def test_safe_mode_chargers_follow_the_soc_hysteresis(unit, runtime_dirs):
    unit.agents = []
    set_safe_mode(runtime_dirs)

    def at(**state):
        write_state(runtime_dirs, **state)
        for _ in range(2):
            status = unit.cycle()
        assert switched_on(unit.gateway) <= set(CHARGERS), "nothing else, ever"
        on = status["safe_mode"]["chargers_on"]
        assert {a: bool(unit.gateway.actual.get(a)) for a in CHARGERS} == dict.fromkeys(
            CHARGERS, on)
        return on

    assert at(SOC_counted=0.14) is True
    assert at(SOC_counted=0.20) is True, "still charging inside the band"
    assert at(SOC_counted=0.25) is False
    assert at(SOC_counted=0.20) is False, "and not again until below the lower"
    assert at(timestamp=(now() - timedelta(hours=1)).isoformat()) is True, \
        "no usable SOC: charge"


def test_safe_mode_voltage_floor_forces_the_chargers_on(unit, runtime_dirs):
    """R-9: SOC_counted can read high while the battery drains. Under
    `battery.warn_min_voltage` the chargers go on whatever SOC says, and come off
    again only through the SOC hysteresis."""
    unit.agents = []
    set_safe_mode(runtime_dirs)
    floor = unit.config.battery.warn_min_voltage
    until = unit.config.safe_mode.charge_until_voltage

    def at(**state):
        write_state(runtime_dirs, **state)
        for _ in range(2):
            status = unit.cycle()
        return status["safe_mode"]["chargers_on"]

    assert at(SOC_counted=0.50) is False
    assert at(SOC_counted=0.50, **{"battery/voltage": floor - 0.1}) is True, \
        "SOC reads high, the voltage says otherwise"
    assert at(SOC_counted=0.50, **{"battery/voltage": floor + 0.5}) is True, \
        "floor cleared, but under charge_until_voltage: held"
    assert at(SOC_counted=0.50, **{"battery/voltage": until}) is False, \
        "charge_until_voltage reached and SOC over charge_until_soc: released"

    assert at(SOC_counted=0.20) is False, "inside the band, coming from off"
    assert at(SOC_counted=0.20, **{"battery/voltage": floor - 0.1}) is True
    assert at(SOC_counted=0.20, **{"battery/voltage": floor + 0.5}) is True, \
        "floor cleared inside the band: held, like any other on"
    assert at(SOC_counted=0.25, **{"battery/voltage": floor + 0.5}) is True, \
        "charge_until_soc reached, voltage still under charge_until_voltage: held"
    assert at(SOC_counted=0.25, **{"battery/voltage": until}) is False, \
        "released at charge_until_soc once the voltage is there too"


def test_chargers_on_voltage_floor_is_pure():
    from ecowhen_power_system.control import safe_mode
    from ecowhen_power_system.control.config import SafeModeConfig

    cfg = SafeModeConfig()          # 15 % / 25 %
    assert safe_mode.chargers_on(False, 0.9, cfg, 24.9, 25.0) is True
    assert safe_mode.chargers_on(False, 0.9, cfg, 25.0, 25.0) is False, "strictly below"
    assert safe_mode.chargers_on(False, 0.5, cfg, None, 25.0) is False, \
        "unknown voltage changes nothing"
    assert safe_mode.chargers_on(True, 0.2, cfg, None, 25.0) is True
    assert safe_mode.chargers_on(False, 0.5, cfg) is False, "no floor given"


def test_chargers_on_voltage_floor_latches_until_charge_until_voltage():
    """R-20: under PV the terminal voltage jumps over the floor the moment the
    chargers start. With SOC reading high, a floor without its own release voltage
    toggled them every tick. Rest 24.9 V, then charging 25.6 → 25.9 → 26.0 V."""
    from ecowhen_power_system.control import safe_mode
    from ecowhen_power_system.control.config import SafeModeConfig

    cfg = SafeModeConfig()          # 15 % / 25 %, released at 26.0 V
    on, seen = False, []
    for v in (24.9, 25.6, 25.9, 26.0, 26.2):
        on = safe_mode.chargers_on(on, 0.30, cfg, v, 25.0)
        seen.append(on)
    assert seen == [True, True, True, False, False]
    assert safe_mode.chargers_on(True, 0.30, cfg, None, 25.0) is False, \
        "unknown voltage: SOC alone decides, as before"
    assert safe_mode.chargers_on(False, 0.30, cfg, 25.6, 25.0) is False, \
        "the latch only holds an on, it never switches on"


def test_the_safe_mode_file_fails_closed(tmp_path):
    from ecowhen_power_system.control import safe_mode

    path = tmp_path / "safe_mode.json"
    assert safe_mode.read(path) is None
    path.write_text(json.dumps({"active": False}))
    assert safe_mode.read(path) is None
    path.write_text(json.dumps({"active": True, "source": "dashboard", "reason": "storm"}))
    assert safe_mode.read(path) == "dashboard: storm"
    for bad in ("{not json", "", json.dumps({"active": "yes"}), json.dumps([True])):
        path.write_text(bad)
        assert safe_mode.read(path) == safe_mode.UNREADABLE, bad


def test_a_corrupt_safe_mode_file_is_safe_mode(unit, runtime_dirs):
    write_state(runtime_dirs)
    unit.agents = []
    set_safe_mode(runtime_dirs, text="{trunc")
    status = unit.cycle()
    assert status["safe_mode"]["active"] is True
    assert status["safe_mode"]["reason"] == "safe_mode.json unreadable"


def test_after_release_only_the_chargers_default_comes_back(unit, runtime_dirs):
    wallbox_up(unit, runtime_dirs)
    set_safe_mode(runtime_dirs)
    for _ in range(3):
        unit.cycle()

    # The Gateway's release: user intent cleared first, then the flag.
    runtime_dirs.MODE_REQUESTS_PATH.write_text(json.dumps({"modes": [], "bookings": []}))
    set_safe_mode(runtime_dirs, active=False)
    for _ in range(4):
        status = unit.cycle()

    assert status["safe_mode"]["active"] is False
    assert switched_on(unit.gateway) == set(CHARGERS), "default_on, nothing else"
    assert all(s["forced"] is None for s in status["services"].values())


def test_safe_mode_knobs_are_validated():
    assert ControlConfig().safe_mode.charge_below_soc == 0.15
    assert ControlConfig().safe_mode.charge_until_soc == 0.25
    cfg = ControlConfig.from_dict({"safe_mode": {"charge_until_soc": 0.4}})
    assert cfg.safe_mode.charge_until_soc == 0.4
    with pytest.raises(ValueError, match="safe_mode"):
        ControlConfig.from_dict({"safe_mode": {"charge_below_soc": 0.3,
                                               "charge_until_soc": 0.2}})
    assert ControlConfig().safe_mode.charge_until_voltage == 26.0
    with pytest.raises(ValueError, match="charge_until_voltage.*warn_min_voltage"):
        ControlConfig.from_dict({"safe_mode": {"charge_until_voltage": 25.0}})
    with pytest.raises(ValueError, match="charge_until_voltage.*warn_min_voltage"):
        ControlConfig.from_dict({"safe_mode": {"charge_until_voltage": 25.5},
                                 "battery": {"warn_min_voltage": 25.6}})
    with pytest.raises(ValueError, match="charge_until_voltage"):
        ControlConfig.from_dict({"safe_mode": {"charge_until_voltage": "26"}})


def test_the_alert_engine_still_evaluates_and_snapshots_in_safe_mode(unit, runtime_dirs):
    """An alert is a record of what happened; safe mode must not blind it."""
    set_safe_mode(runtime_dirs)
    raw = {"mppt150/DC_0_voltage": 26.0, "mppt100/DC_0_voltage": 26.3}
    for age in (20, 0):
        write_state(runtime_dirs, timestamp=(now() - timedelta(seconds=age)).isoformat(),
                    **raw)
        status = unit.cycle()
    assert status["safe_mode"]["active"] is True
    [header] = runtime_dirs.ALERTS_DIR.glob("A*.json")
    assert json.loads(header.read_text())["status"] == "active"
    assert len(header.with_suffix(".jsonl").read_text().splitlines()) == 2
