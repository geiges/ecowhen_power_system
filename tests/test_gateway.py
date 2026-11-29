"""The Gateway: the only process allowed to write hardware.

Everything here runs off-device. The D-Bus half goes through the same `FakeBus` the
Power System's tests use — it writes through, so a POST is observable as a changed
value on the bus. The other two transports shell out or make HTTP calls, so those
are stubbed at exactly that boundary and no further: the registry lookup, the on/off
resolution and the route logic are the real thing in every test below.
"""
import json
from datetime import datetime, timedelta

import pytest

from ecowhen_power_system import config_default, discovery
from ecowhen_power_system.gateway import actuators, transports
from ecowhen_power_system.gateway.app import create_app

from conftest import MPPT100, MULTIPLUS, FakeBus

API_KEY = "test-key-123"
AUTH = {"X-API-Key": API_KEY}


@pytest.fixture
def system_config_file(fake_bus, tmp_path):
    """A real topology contract, written by real discovery off the fake bus."""
    config, _ = discovery.discover(fake_bus, config_default)
    path = tmp_path / "system_configuration.yaml"
    discovery.save_system_configuration(config, path)
    return path


@pytest.fixture
def client(fake_bus, system_config_file, runtime_dirs, monkeypatch):
    monkeypatch.setenv("ECOPS_API_KEY", API_KEY)
    app = create_app(bus=fake_bus, system_config_path=system_config_file)
    app.config["TESTING"] = True
    return app.test_client()


@pytest.fixture
def live_fan(monkeypatch):
    """Undo `actuators.DISABLED` for the tests about the fan's real transports.

    The MPPT's load output is out of service and the Gateway simulates it, but the
    VE.Direct write and the D-Bus confirm below are what has to still be right when
    it comes back — so they are tested against hardware, not against the stand-in.
    """
    monkeypatch.setattr(actuators, "DISABLED", set())


@pytest.fixture
def vregd_calls(monkeypatch):
    """Capture vregd invocations instead of running them."""
    calls = []

    class _Result:
        returncode = 0
        stdout = "0x0004"
        stderr = ""

    def fake_run(args, **kwargs):
        calls.append(args)
        return _Result()

    monkeypatch.setattr(transports.subprocess, "run", fake_run)
    return calls


@pytest.fixture
def tasmota_calls(monkeypatch):
    """Capture Tasmota HTTP calls; answer as a plug that is currently off."""
    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"POWER": "OFF"}

    def fake_get(url, params=None, timeout=None):
        calls.append((url, params))
        return _Resp()

    monkeypatch.setattr(transports.requests, "get", fake_get)
    return calls


# ---------------------------------------------------------------------------
# Auth — it fails closed, which is the whole point of harvesting it verbatim
# ---------------------------------------------------------------------------

def test_health_needs_no_key(client):
    assert client.get("/health").status_code == 200


def test_health_reports_every_process_and_never_5xxes(client, runtime_dirs):
    """The UI's one dot per process. A process that never started is `down`, one
    whose loop stopped turning is `stale`, one still turning but raising is
    `error` — three different things a single "is it up" boolean cannot say."""
    from ecowhen_power_system import health
    t_now = datetime.now().astimezone()

    health.beat("power_system", 5, t_now)
    health.beat("control", 10, t_now, ok=False, detail="cycle failed: boom")
    health.beat("logger", 5, t_now - timedelta(minutes=5))
    # ...and nothing at all for the Gateway, which answers for itself.

    body = client.get("/health").get_json()
    assert client.get("/health").status_code == 200, "degraded is a body, not a 5xx"
    assert body["status"] == "degraded"
    assert {name: p["status"] for name, p in body["processes"].items()} == {
        "power_system": "ok", "control": "error", "logger": "stale", "gateway": "ok",
    }
    assert body["processes"]["control"]["detail"] == "cycle failed: boom"

    health.beat("control", 10, t_now)
    health.beat("logger", 5, t_now)
    assert client.get("/health").get_json()["status"] == "ok"


def test_a_process_that_has_not_run_reads_as_down_not_ok(client, runtime_dirs):
    """The failure mode this exists to catch: no file must never read as healthy."""
    body = client.get("/health").get_json()
    assert body["status"] == "degraded"
    assert body["processes"]["control"]["status"] == "down"


def test_every_other_route_needs_the_key(client):
    assert client.get("/actuators/").status_code == 401
    assert client.post("/actuators/multiplus_mode", json={"on": True}).status_code == 401


def test_an_unset_server_key_refuses_rather_than_opens(client, monkeypatch):
    monkeypatch.delenv("ECOPS_API_KEY")
    assert client.get("/actuators/", headers=AUTH).status_code == 503


# ---------------------------------------------------------------------------
# The registry is consumed, never re-derived
# ---------------------------------------------------------------------------

def test_read_only_refuses_actuation_but_still_reads(fake_bus, system_config_file,
                                                     bus_values, monkeypatch):
    """Running beside the live old system, reads are safe and writes are an incident."""
    monkeypatch.setenv("ECOPS_API_KEY", API_KEY)
    app = create_app(bus=fake_bus, system_config_path=system_config_file,
                     read_only=True)
    client = app.test_client()

    resp = client.post("/actuators/multiplus_mode", json={"on": False}, headers=AUTH)

    assert resp.status_code == 403
    assert bus_values[MULTIPLUS]["/Mode"] == 3          # untouched
    assert client.get("/actuators/multiplus_mode", headers=AUTH).status_code == 200


def test_actuators_come_from_the_topology_contract(client):
    body = client.get("/actuators/", headers=AUTH).get_json()
    assert set(body["actuators"]) == {
        "multiplus_mode", "mppt100_load", "mppt150_mode", "mppt100_mode",
        "wallbox_relay", "ac_inverter_relay", "ac_other_relay",
    }


def test_unknown_actuator_is_a_404_that_says_what_is_known(client):
    resp = client.get("/actuators/nonesuch", headers=AUTH)
    assert resp.status_code == 404
    assert "multiplus_mode" in resp.get_json()["known"]


def test_missing_hardware_is_503_not_404(bus_values, tmp_path, monkeypatch):
    """"The Multiplus is gone" and "no such actuator" are different 3am problems."""
    values = dict(bus_values)
    del values[MULTIPLUS]
    config, _ = discovery.discover(FakeBus(values), config_default)
    path = tmp_path / "system_configuration.yaml"
    discovery.save_system_configuration(config, path)

    monkeypatch.setenv("ECOPS_API_KEY", API_KEY)
    app = create_app(bus=FakeBus(values), system_config_path=path)
    resp = app.test_client().post("/actuators/multiplus_mode",
                                  json={"on": True}, headers=AUTH)

    assert resp.status_code == 503
    assert "not present" in resp.get_json()["error"]


def test_a_gateway_started_before_the_power_system_recovers(fake_bus, tmp_path,
                                                            monkeypatch):
    """The registry is re-read when it changes, so start order is not load-bearing."""
    path = tmp_path / "system_configuration.yaml"
    monkeypatch.setenv("ECOPS_API_KEY", API_KEY)
    client = create_app(bus=fake_bus, system_config_path=path).test_client()

    early = client.get("/actuators/multiplus_mode", headers=AUTH)
    assert early.status_code == 503
    assert "Power System" in early.get_json()["error"]

    config, _ = discovery.discover(fake_bus, config_default)
    discovery.save_system_configuration(config, path)

    assert client.get("/actuators/multiplus_mode", headers=AUTH).status_code == 200


# ---------------------------------------------------------------------------
# Set semantics: a boolean in, the component's own integer out
# ---------------------------------------------------------------------------

def test_commanding_off_writes_the_components_own_value(client, bus_values):
    """Control says on/off. That "off" is 4 came from the Multiplus's mapping."""
    assert bus_values[MULTIPLUS]["/Mode"] == 3

    resp = client.post("/actuators/multiplus_mode", json={"on": False}, headers=AUTH)

    assert resp.status_code == 200
    assert resp.get_json() == {
        "actuator": "multiplus_mode", "on": False, "value_written": 4,
    }
    assert bus_values[MULTIPLUS]["/Mode"] == 4


def test_commanding_is_idempotent(client, bus_values):
    """Set, not toggle. The predecessor's dbus_toggle would have flipped it back."""
    for _ in range(3):
        client.post("/actuators/multiplus_mode", json={"on": True}, headers=AUTH)
    assert bus_values[MULTIPLUS]["/Mode"] == 3


def test_the_body_must_be_a_boolean(client):
    """No integer from a client ever reaches the hardware — that is the registry's job."""
    for bad in ({"on": 3}, {"on": "true"}, {}, {"value": 4}):
        resp = client.post("/actuators/multiplus_mode", json=bad, headers=AUTH)
        assert resp.status_code == 400, bad


def test_reading_maps_the_raw_value_back_to_a_boolean(client, bus_values):
    bus_values[MULTIPLUS]["/Mode"] = 4
    body = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert body == {"actuator": "multiplus_mode", "value": 4, "on": False}


def test_an_unrecognised_reading_is_unknown_not_off(client, bus_values):
    """A service must wait, not assume off. /Mode has no third value, so an
    unrecognised one is genuinely unknown and there is nothing better to say.

    The fan is the opposite case — see the confirm tests — because there a
    measurement can settle what the state cannot.
    """
    bus_values[MULTIPLUS]["/Mode"] = 2
    body = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert body["value"] == 2
    assert body["on"] is None


def test_the_fan_is_on_at_exactly_the_threshold(client, bus_values, live_fan):
    """The fans draw 0.1 A, which *is* the threshold, so the comparison must be >=.
    A `>` here reads a running fan as stopped and the service flaps it forever."""
    bus_values[MPPT100]["/Load/State"] = 1
    bus_values[MPPT100]["/Load/I"] = 0.1

    body = client.get("/actuators/mppt100_load", headers=AUTH).get_json()

    assert body["on"] is True
    assert body["measured"] == 0.1


def test_a_fan_that_claims_on_without_current_is_off(client, bus_values, live_fan):
    """The failure the confirm exists for: the register took the write, the output
    says on, and nothing is turning. Reporting off makes the service retry and then
    fail loudly — reporting null would leave it waiting forever."""
    bus_values[MPPT100]["/Load/State"] = 1
    bus_values[MPPT100]["/Load/I"] = 0.0

    body = client.get("/actuators/mppt100_load", headers=AUTH).get_json()

    assert body["on"] is False
    assert body["measured"] == 0.0


def test_the_fan_read_never_uses_the_registers_value_space(client, bus_values,
                                                           live_fan):
    """The bug that jammed the fan on the device: /Load/State == 1 was read as the
    register's 1 and labelled "off", so a fan that had come up read as still off.
    The service mismatched every tick, drove again, and burned its retries."""
    bus_values[MPPT100]["/Load/State"] = 1
    bus_values[MPPT100]["/Load/I"] = 0.4

    assert client.get("/actuators/mppt100_load", headers=AUTH).get_json()["on"] is True


def test_an_unreadable_device_is_an_error_not_a_guess(client, bus_values):
    bus_values[MULTIPLUS]["/Mode"] = []      # Victron's "invalid"
    resp = client.get("/actuators/multiplus_mode", headers=AUTH)
    assert resp.status_code == 502
    assert "unreadable" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# A read is remembered: this process is the only writer
# ---------------------------------------------------------------------------

def test_a_second_read_comes_from_memory_not_the_hardware(client, bus_values):
    """The whole point: a settled system touches no hardware. Control asks five
    actuators every ten seconds, and three of them are HTTP plugs with a three
    second timeout each, twice over for the fallback URL."""
    first = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert first["on"] is True and "cached" not in first

    bus_values[MULTIPLUS]["/Mode"] = 4       # the bus moved; nobody asked the bus

    second = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert second["on"] is True and second["cached"] is True
    assert client.get("/actuators/multiplus_mode?max_age=0",
                      headers=AUTH).get_json()["on"] is False


def test_a_write_drops_what_was_remembered(client, bus_values):
    """Convergence still verifies: the read after a write goes to the device, which
    is what catches a write the hardware silently ignored."""
    client.get("/actuators/multiplus_mode", headers=AUTH)
    client.post("/actuators/multiplus_mode", json={"on": False}, headers=AUTH)

    body = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert body["on"] is False and "cached" not in body


def test_an_unreachable_plug_is_only_asked_once(client, monkeypatch):
    """A failure is remembered like any other answer. Retrying it every tick at three
    seconds a URL is the cost this cache exists to remove."""
    import requests as _requests
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append(url)
        raise _requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(transports.requests, "get", fake_get)

    for _ in range(4):
        resp = client.get("/actuators/wallbox_relay", headers=AUTH)
        assert resp.status_code == 502

    assert len(calls) == 2, "one attempt per declared URL, once — not per request"
    client.get("/actuators/wallbox_relay?max_age=0", headers=AUTH)
    assert len(calls) == 4, "and max_age=0 is the way back to the hardware"


def test_a_new_topology_forgets_the_old_readings(client, bus_values,
                                                  system_config_file):
    """New addresses, new hardware: what we remembered was about something else."""
    client.get("/actuators/multiplus_mode", headers=AUTH)
    bus_values[MULTIPLUS]["/Mode"] = 4
    system_config_file.touch()

    body = client.get("/actuators/multiplus_mode", headers=AUTH).get_json()
    assert body["on"] is False and "cached" not in body


# ---------------------------------------------------------------------------
# A9: the fan writes VE.Direct and reads D-Bus, in different value spaces
# ---------------------------------------------------------------------------

def test_the_fan_writes_vedirect_with_the_registers_own_off_value(client, vregd_calls,
                                                                  live_fan):
    resp = client.post("/actuators/mppt100_load", json={"on": False}, headers=AUTH)

    assert resp.status_code == 200
    assert resp.get_json()["value_written"] == 0
    assert vregd_calls == [
        ["vregd", "-c", "/dev/ttyUSB1", "-s", "0xEDAB", "un8:0"]
    ]


def test_the_fan_reads_dbus_where_off_is_a_different_number(client, bus_values,
                                                            vregd_calls, live_fan):
    """The register's on is 4, the bus's is 1, and off is 0 on both by coincidence
    rather than by correspondence. If the read ever collapses back onto the write's
    value space a reconcile loop calls a correct state a mismatch and flaps the fan.
    """
    assert bus_values[MPPT100]["/Load/State"] == 0
    assert bus_values[MPPT100]["/Load/I"] == 0.0

    body = client.get("/actuators/mppt100_load", headers=AUTH).get_json()

    assert body == {"actuator": "mppt100_load", "value": 0,
                    "on": False, "measured": 0.0}
    assert vregd_calls == []          # the read never touched VE.Direct


def test_a_disabled_actuator_is_simulated_not_written(client, bus_values, vregd_calls):
    """The MPPT's load output is broken, so the Gateway answers for it. Everything
    above keeps commanding `mppt100_load` — the safety agent, the `cooling` mode —
    and gets an actuator that converges, while no bus is touched either way."""
    assert client.get("/actuators/mppt100_load", headers=AUTH).get_json()["on"] is False

    resp = client.post("/actuators/mppt100_load", json={"on": True}, headers=AUTH)
    assert resp.get_json() == {"actuator": "mppt100_load", "on": True,
                               "value_written": None, "disabled": True}

    # Read back what was commanded, from nowhere near the hardware.
    body = client.get("/actuators/mppt100_load?max_age=0", headers=AUTH).get_json()
    assert body["on"] is True and body["disabled"] is True
    assert vregd_calls == []
    assert bus_values[MPPT100]["/Load/State"] == 0      # never left the Gateway

    assert client.get("/actuators/", headers=AUTH).get_json()[
        "actuators"]["mppt100_load"]["disabled"] is True


def test_a_failing_vregd_is_reported_not_swallowed(client, monkeypatch, live_fan):
    class _Result:
        returncode = 1
        stdout = ""
        stderr = "no such port"

    monkeypatch.setattr(transports.subprocess, "run", lambda *a, **k: _Result())

    resp = client.post("/actuators/mppt100_load", json={"on": True}, headers=AUTH)
    assert resp.status_code == 502
    assert "no such port" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Tasmota: one URL declaration, both directions (this is where bug #1 died)
# ---------------------------------------------------------------------------

def test_tasmota_writes_to_the_url_the_component_declared(client, tasmota_calls):
    aux = {c.short_name: c for c in config_default.system_components}

    client.post("/actuators/ac_inverter_relay", json={"on": True}, headers=AUTH)

    url, params = tasmota_calls[0]
    assert url == f"{aux['ac_inverter'].url}/cm"
    assert params == {"cmnd": "Power 1"}


def test_tasmota_falls_back_to_the_static_ip(client, monkeypatch):
    """mDNS names do not resolve on every host; the fallback is why both are declared."""
    import requests as _requests
    seen = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"POWER": "ON"}

    def fake_get(url, params=None, timeout=None):
        seen.append(url)
        if "tasmota-" in url:
            raise _requests.exceptions.ConnectionError("no mDNS here")
        return _Resp()

    monkeypatch.setattr(transports.requests, "get", fake_get)

    resp = client.get("/actuators/wallbox_relay", headers=AUTH)

    assert resp.get_json()["on"] is True
    assert len(seen) == 2 and "192.168.1.185" in seen[1]


def test_an_unreachable_plug_is_an_error_not_a_silent_no_op(client, monkeypatch):
    """The predecessor's AC hard-cut failed silently. It must never do that again."""
    import requests as _requests

    def fake_get(url, params=None, timeout=None):
        raise _requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(transports.requests, "get", fake_get)

    resp = client.post("/actuators/ac_inverter_relay", json={"on": False}, headers=AUTH)
    assert resp.status_code == 502
    assert "unreachable" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def test_serves_a_runtime_file(client, runtime_dirs):
    (runtime_dirs.RUNTIME_DIR / "state.json").write_text(json.dumps({"SOC_Kf": 0.5}))

    body = client.get("/files/runtime/state.json", headers=AUTH).get_json()
    assert body == {"SOC_Kf": 0.5}


def test_traversal_and_allow_list_both_hold(client, runtime_dirs):
    (runtime_dirs.RUNTIME_DIR / "secret.txt").write_text("nope")

    assert client.get("/files/runtime/../../etc/passwd", headers=AUTH).status_code in (400, 404)
    assert client.get("/files/runtime/secret.txt", headers=AUTH).status_code == 403
    assert client.get("/files/nosuch/x.json", headers=AUTH).status_code == 404


# ---------------------------------------------------------------------------
# Control's REST surface — deferred out of Phase 2 (A17), built in Phase 4
# ---------------------------------------------------------------------------

def test_activating_a_mode_writes_the_durable_request_file(client, runtime_dirs):
    """The Gateway is the producer of `mode_requests.json`; Control only reads it.

    Durable on purpose: a mode requested while Control is down is honoured when it
    starts, and someone who switched the wallbox on does not find it off because a
    process bounced.
    """
    body = client.post("/control/modes/wallbox/activate", headers=AUTH).get_json()
    assert body["modes"] == ["wallbox"]

    on_disk = json.loads(runtime_dirs.MODE_REQUESTS_PATH.read_text())
    assert on_disk["modes"] == ["wallbox"]

    client.post("/control/modes/wallbox/deactivate", headers=AUTH)
    assert json.loads(runtime_dirs.MODE_REQUESTS_PATH.read_text())["modes"] == []


def test_resetting_a_mode_writes_a_token_and_leaves_the_want_alone(client, runtime_dirs):
    """Reset means "try again", not "and stop wanting it" — the standing request
    stays, so the mode comes back up once its services have their budget back.

    A timestamp rather than a flag: the rest of this file is level-triggered, Control
    fires once per new value, and nothing here has to clear it afterwards.
    """
    client.post("/control/modes/wallbox/activate", headers=AUTH)
    body = client.post("/control/modes/wallbox/reset", headers=AUTH).get_json()
    assert body["modes"] == ["wallbox"]
    assert "wallbox" in body["resets"]

    first = body["resets"]["wallbox"]
    again = client.post("/control/modes/wallbox/reset", headers=AUTH).get_json()
    assert again["resets"]["wallbox"] != first

    # An unrelated edit must not drop a reset Control has not read yet.
    after = client.post("/control/modes/cooling/activate", headers=AUTH).get_json()
    assert after["resets"]["wallbox"] == again["resets"]["wallbox"]


def test_an_unknown_mode_is_refused_once_control_has_published(client, runtime_dirs):
    runtime_dirs.MODES_STATUS_PATH.write_text(json.dumps({"modes": {"wallbox": {}}}))

    assert client.post("/control/modes/wallbox/activate", headers=AUTH).status_code == 200
    resp = client.post("/control/modes/nosuch/activate", headers=AUTH)
    assert resp.status_code == 404
    assert resp.get_json()["known"] == ["wallbox"]


def test_mode_status_says_who_is_missing(client, runtime_dirs):
    """503 naming Control, never 404 — the same distinction the actuator routes make
    between "no such thing" and "the thing that publishes it is not running"."""
    resp = client.get("/control/modes", headers=AUTH)
    assert resp.status_code == 503
    assert "Control" in resp.get_json()["error"]

    runtime_dirs.MODES_STATUS_PATH.write_text(
        json.dumps({"modes": {"wallbox": {"state": "active"}}}))
    assert client.get("/control/modes", headers=AUTH).get_json()["modes"]["wallbox"][
        "state"] == "active"


def test_a_user_can_book_a_mode_for_an_interval(client):
    from ecowhen_power_system.control.config import now
    start = now() + timedelta(hours=1)
    end = start + timedelta(hours=2)

    body = client.post("/control/modes/wallbox/activate", headers=AUTH,
                       json={"from": start.isoformat(), "until": end.isoformat(),
                             "reason": "leaving at 18:00"}).get_json()

    booking, = body["bookings"]
    assert booking["mode"] == "wallbox"
    assert booking["reason"] == "leaving at 18:00"
    assert booking["id"]
    # A booking is not a standing want: it must not also switch the mode on now.
    assert body["modes"] == []


def test_a_booking_without_an_interval_is_still_a_standing_want(client):
    body = client.post("/control/modes/wallbox/activate", headers=AUTH).get_json()
    assert body["modes"] == ["wallbox"]
    assert body["bookings"] == []


@pytest.mark.parametrize("payload, expected", [
    ({"from": "not-a-date", "until": "2030-01-01T12:00"}, "ISO 8601"),
    ({"from": "2030-01-01T12:00", "until": "2030-01-01T10:00"}, "after"),
    ({"from": "2020-01-01T10:00", "until": "2020-01-01T12:00"}, "past"),
    ({"from": 12345, "until": "2030-01-01T12:00"}, "ISO 8601 string"),
])
def test_a_bad_interval_is_refused_at_the_boundary(client, payload, expected):
    resp = client.post("/control/modes/wallbox/activate", headers=AUTH, json=payload)
    assert resp.status_code == 400
    assert expected in resp.get_json()["error"]


def test_a_naive_timestamp_is_taken_as_local_wall_clock(client):
    """The user means their own clock. An aware value is the only comparable kind."""
    from ecowhen_power_system.control.config import TZ, now
    start = (now() + timedelta(hours=1)).replace(tzinfo=None)
    end = start + timedelta(hours=1)

    booking, = client.post("/control/modes/wallbox/activate", headers=AUTH,
                           json={"from": start.isoformat(),
                                 "until": end.isoformat()}).get_json()["bookings"]
    assert datetime.fromisoformat(booking["start"]) == TZ.localize(start)


def test_one_booking_can_be_cancelled_without_touching_the_others(client):
    from ecowhen_power_system.control.config import now
    t = now()
    ids = []
    for hours in (1, 5):
        body = client.post("/control/modes/wallbox/activate", headers=AUTH,
                           json={"from": (t + timedelta(hours=hours)).isoformat(),
                                 "until": (t + timedelta(hours=hours + 1)).isoformat()})
        ids.append(body.get_json()["bookings"][-1]["id"])

    body = client.delete(f"/control/modes/bookings/{ids[0]}", headers=AUTH).get_json()
    assert [b["id"] for b in body["bookings"]] == [ids[1]]

    assert client.delete(f"/control/modes/bookings/{ids[0]}",
                         headers=AUTH).status_code == 404


def test_deactivating_a_mode_also_drops_its_bookings(client):
    """Switching a mode off must not leave it to come back from a forgotten booking."""
    from ecowhen_power_system.control.config import now
    t = now()
    client.post("/control/modes/wallbox/activate", headers=AUTH)
    client.post("/control/modes/wallbox/activate", headers=AUTH,
                json={"from": (t + timedelta(hours=3)).isoformat(),
                      "until": (t + timedelta(hours=4)).isoformat()})

    body = client.post("/control/modes/wallbox/deactivate", headers=AUTH).get_json()
    assert body["modes"] == []
    assert body["bookings"] == []


def test_ended_bookings_are_pruned_on_the_next_edit(client, runtime_dirs):
    from ecowhen_power_system.control.config import now
    t = now()
    runtime_dirs.MODE_REQUESTS_PATH.write_text(json.dumps({
        "modes": [],
        "bookings": [{"id": "old", "mode": "wallbox",
                      "start": (t - timedelta(hours=3)).isoformat(),
                      "end": (t - timedelta(hours=1)).isoformat()}],
    }))

    body = client.post("/control/modes/wallbox/activate", headers=AUTH).get_json()
    assert body["bookings"] == []


def test_the_daily_aggregate_is_listed_not_just_servable(client, runtime_dirs):
    """A client that syncs from the listing never learns about a file the listing
    omits, so serving it on request is not enough."""
    aggregations = runtime_dirs.DATA_DIR / "aggregations"
    aggregations.mkdir(parents=True, exist_ok=True)
    (aggregations / "daily.csv").write_text("date,solar_total\n26-08-03,1.5\n")
    listed = client.get("/files/data/", headers=AUTH).get_json()["files"]
    assert "aggregations/daily.csv" in [f["name"] for f in listed]

    resp = client.get("/files/data/aggregations/daily.csv", headers=AUTH)
    assert resp.status_code == 200


def test_the_agent_list_comes_from_the_config_not_a_literal(client, runtime_dirs):
    """The dashboard's per-agent cards read this. Adding an agent to ControlConfig
    must be the only edit needed to make it appear."""
    runtime_dirs.DECISION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    runtime_dirs.DECISION_LOG_PATH.write_text(
        json.dumps({"agent": "system_safety", "rationale": "OK"}) + "\n")

    agents = client.get("/control/agents", headers=AUTH).get_json()
    by_name = {a["name"]: a for a in agents}
    
    assert set(by_name) == {"system_safety", "soc_wallbox_charge",
                            "wallbox_optimal_charge",
                            "forecast_ac_solar", "interval_agent"}
    assert by_name["system_safety"]["last_result"]["rationale"] == "OK"
    assert by_name["soc_wallbox_charge"]["last_result"] is None
    assert by_name["system_safety"]["enabled"] is True


def test_each_agent_publishes_its_knobs_with_units_and_defaults(client):
    """The dashboard's gear panel renders from this, so it needs the three things
    `asdict` drops: the declared type (a null value carries none), the dataclass
    default (what "reset this field" means) and the unit."""
    by_name = {a["name"]: a for a in
               client.get("/control/agents", headers=AUTH).get_json()}

    schema = {f["name"]: f for f in by_name["forecast_ac_solar"]["schema"]}
    assert schema["min_yield_w"]["unit"] == "W"
    # The default is published, not what it happens to be — tuning that number is
    # the whole point of the knob, and a test pinning it would fail on a tuning.
    assert "default" in schema["min_yield_w"]
    assert schema["min_yield_w"]["help"]
    # The one field whose value is null: its type can only come from the dataclass.
    assert by_name["forecast_ac_solar"]["config"]["interval_seconds"] is None
    assert schema["interval_seconds"]["type"] == "int"

    # A field carrying no knob() metadata still appears, just bare, and does not
    # become editable by omission — the fallback, not anybody's choice of knob.
    # Which knobs are editable is a decision, so no test pins it.
    safety = {f["name"]: f for f in by_name["system_safety"]["schema"]}
    assert safety["confirmed_disable"]["unit"] == ""
    assert safety["confirmed_disable"]["editable"] is False


def test_the_schedule_is_served_and_says_who_is_missing(client, runtime_dirs):
    """The calendar a UI renders. Same 503-not-404 rule as every other status file."""
    resp = client.get("/control/schedule", headers=AUTH)
    assert resp.status_code == 503
    assert "Control" in resp.get_json()["error"]

    runtime_dirs.MODE_SCHEDULE_PATH.write_text(json.dumps({
        "now": "2026-08-03T12:00:00+00:00",
        "inhibited": False,
        "bookings": [{"mode": "wallbox", "start": "2026-08-03T13:00:00+00:00",
                      "end": "2026-08-03T15:00:00+00:00", "reason": "solar",
                      "source": "forecast_wallbox",
                      "generated_at": "2026-08-03T11:55:00+00:00"}],
    }))
    booking, = client.get("/control/schedule", headers=AUTH).get_json()["bookings"]
    assert booking["mode"] == "wallbox"
    assert booking["source"] == "forecast_wallbox"


def test_disabling_safety_takes_two_deliberate_flags(client):
    """Bug #2's other half. The predecessor documented this protection; the code
    returned None from `is_enabled` and the runner never called it."""
    resp = client.put("/control/config", headers=AUTH,
                      json={"agents": {"system_safety": {"enabled": False}}})
    assert resp.status_code == 400

    resp = client.put("/control/config", headers=AUTH,
                      json={"agents": {"system_safety": {"enabled": False,
                                                         "confirmed_disable": True}}})
    assert resp.status_code == 200
    assert resp.get_json()["agents"]["system_safety"]["enabled"] is False


def test_enabling_one_wallbox_agent_disables_the_others(client):
    body = client.put("/control/config", headers=AUTH,
                      json={"agents": {"soc_wallbox_charge": {"enabled": True}}}).get_json()
    agents = body["agents"]
    # assert agents["forecast_wallbox"]["enabled"] is True
    assert agents["soc_wallbox_charge"]["enabled"] is True
    assert agents["wallbox_optimal_charge"]["enabled"] is False


def test_a_config_edit_survives_the_round_trip(client, runtime_dirs):
    client.put("/control/config", headers=AUTH, json={"estimated_load_w": 35.0})
    assert client.get("/control/config", headers=AUTH).get_json()["estimated_load_w"] == 35.0


def test_the_solar_deadband_is_tunable_over_rest(client, runtime_dirs):
    """`warn_max_voltage` is where the veto on ac_solar releases, so it has to be a
    knob rather than a literal — the deadband is calibration, not a design fact."""
    resp = client.put("/control/config", headers=AUTH,
                      json={"battery": {"warn_max_voltage": 28.0}})

    assert resp.status_code == 200
    assert resp.get_json()["battery"]["warn_max_voltage"] == 28.0


def test_a_warn_threshold_past_its_limit_is_refused(client, runtime_dirs):
    """A warn_max above its limit arms nothing and reads as configured. 400, and
    say which one — the config surface is the only place this can be caught."""
    resp = client.put("/control/config", headers=AUTH,
                      json={"battery": {"warn_max_voltage": 29.5}})

    assert resp.status_code == 400
    assert "max voltage" in resp.get_json()["error"]
    assert client.get("/control/config",
                      headers=AUTH).get_json()["battery"]["warn_max_voltage"] == 28.4


def test_the_control_mode_switch(client, runtime_dirs):
    """The dashboard's auto/manual button: one key, and it must not take the rest
    of the config with it."""
    assert client.get("/control/control_mode",
                      headers=AUTH).get_json()["control_mode"] == "auto"

    client.put("/control/config", headers=AUTH, json={"estimated_load_w": 35.0})
    resp = client.put("/control/control_mode", headers=AUTH,
                      json={"control_mode": "manual"})

    assert resp.status_code == 200
    assert resp.get_json()["control_mode"] == "manual"
    config = client.get("/control/config", headers=AUTH).get_json()
    assert config["control_mode"] == "manual"
    assert config["estimated_load_w"] == 35.0, "the rest of the file is untouched"

    bad = client.put("/control/control_mode", headers=AUTH,
                     json={"control_mode": "semi"})
    assert bad.status_code == 400
    assert "control_mode" in bad.get_json()["error"]
    assert client.get("/control/control_mode",
                      headers=AUTH).get_json()["control_mode"] == "manual"


def test_read_only_refuses_mode_and_config_changes(fake_bus, system_config_file,
                                                   runtime_dirs, monkeypatch):
    """Same interlock as the actuators (A19): while the predecessor is still live,
    nothing this process serves may cause a write."""
    monkeypatch.setenv("ECOPS_API_KEY", API_KEY)
    app = create_app(bus=fake_bus, system_config_path=system_config_file, read_only=True)
    app.config["TESTING"] = True
    client = app.test_client()

    assert client.post("/control/modes/wallbox/activate", headers=AUTH).status_code == 403
    assert client.delete("/control/modes/bookings/anything",
                         headers=AUTH).status_code == 403
    assert client.put("/control/config", headers=AUTH, json={}).status_code == 403
    assert client.get("/control/modes/requests", headers=AUTH).status_code == 200


def test_every_command_lands_in_the_days_command_log(client, runtime_dirs):
    """Who switched it, and why — one row per write, accepted or not."""
    import csv
    client.post("/actuators/multiplus_mode", headers=AUTH,
                json={"on": False, "source": "system_safety", "reason": "too hot"})
    client.post("/actuators/no_such_thing", headers=AUTH, json={"on": True})

    [path] = runtime_dirs.DATA_DIR.glob("commands_*.csv")
    rows = list(csv.DictReader(path.open()))
    assert [(r["actuator"], r["on"], r["value_written"], r["source"], r["reason"],
             r["accepted"]) for r in rows[:1]] == [
        ("multiplus_mode", "False", "4", "system_safety", "too hot", "True")]
    assert rows[1]["accepted"] == "False" and rows[1]["result"].startswith("404")
    assert rows[1]["source"].startswith("http:"), "a caller that names nobody is its address"


# --- alerts ------------------------------------------------------------------

def _ticket(paths_mod, n, status="active", snaps=0, started="2026-11-28T11:56:55+01:00"):
    tid = f"A261128-{n}"
    header = {"id": tid, "rule": "r", "status": status, "started_at": started,
              "fields": ["mppt150/DC_0_voltage"], "snapshot_count": snaps}
    (paths_mod.ALERTS_DIR / f"{tid}.json").write_text(json.dumps(header))
    (paths_mod.ALERTS_DIR / f"{tid}.jsonl").write_text("".join(
        json.dumps({"t": f"t{i}", "over": i % 2 == 0,
                    "state": {"mppt150/DC_0_voltage": 26.0 + i}}) + "\n"
        for i in range(snaps)))
    return tid


def test_alert_list_merges_acks_and_applies_the_visibility_rule(client, runtime_dirs):
    a = _ticket(runtime_dirs, 1, "active", started="2026-11-28T10:00:00+01:00")
    b = _ticket(runtime_dirs, 2, "cleared", started="2026-11-28T11:00:00+01:00")
    c = _ticket(runtime_dirs, 3, "cleared", started="2026-11-28T12:00:00+01:00")
    (runtime_dirs.ALERTS_DIR / "A261128-9.json").write_text("{not json")
    client.post(f"/control/alerts/{a}/ack", json={"by": "me"}, headers=AUTH)   # active+acked
    client.post(f"/control/alerts/{b}/ack", headers=AUTH)                      # cleared+acked

    body = client.get("/control/alerts", headers=AUTH).get_json()
    assert [r["id"] for r in body["alerts"]] == [c, a]          # b hidden, newest first
    assert body["visible_count"] == 2 and body["unacked_count"] == 1
    assert body["safe_mode"] == {"active": False}
    assert body["alerts"][1]["acked_by"] == "me"

    everything = client.get("/control/alerts?state=all", headers=AUTH).get_json()
    assert [r["id"] for r in everything["alerts"]] == [c, b, a]
    assert client.get("/control/alerts?state=bogus", headers=AUTH).status_code == 400


def test_alert_list_reports_safe_mode(client, runtime_dirs):
    runtime_dirs.SAFE_MODE_PATH.write_text(json.dumps({"active": True}))
    body = client.get("/control/alerts", headers=AUTH).get_json()
    assert body["safe_mode"] == {"active": True}


def test_alert_series_is_decimated_and_keeps_first_and_last(client, runtime_dirs):
    tid = _ticket(runtime_dirs, 1, snaps=10)
    body = client.get(f"/control/alerts/{tid}?max_points=3", headers=AUTH).get_json()
    s = body["series"]
    assert s["t"][0] == "t0" and s["t"][-1] == "t9"
    assert body["points"] == len(s["t"]) <= 4 and body["total"] == 10
    assert s["mppt150/DC_0_voltage"][0] == 26.0 and s["over"][0] is True

    body = client.get(f"/control/alerts/{tid}?fields=nope", headers=AUTH).get_json()
    assert body["series"]["nope"] == [None] * 10
    for bad in ("0", "2001", "x"):
        r = client.get(f"/control/alerts/{tid}?max_points={bad}", headers=AUTH)
        assert r.status_code == 400


def test_alert_series_falls_back_to_the_rules_values(client, runtime_dirs):
    """R-8: `spread` is computed by the rule, so it lives in the snapshot's `values`,
    not in `state`. A key in `state` still wins; the header default is unchanged."""
    tid = _ticket(runtime_dirs, 1)
    (runtime_dirs.ALERTS_DIR / f"{tid}.jsonl").write_text("".join(
        json.dumps({"t": f"t{i}", "over": True,
                    "values": {"spread": 0.2 + i, "v150": 26.0, "v100": 25.8,
                               "mppt150/DC_0_voltage": -1},
                    "state": {"mppt150/DC_0_voltage": 26.0}}) + "\n" for i in range(2)))

    s = client.get(f"/control/alerts/{tid}?fields=spread,v150,v100,mppt150/DC_0_voltage",
                   headers=AUTH).get_json()["series"]
    assert s["spread"] == [0.2, 1.2] and s["v150"] == [26.0, 26.0]
    assert s["v100"] == [25.8, 25.8]
    assert s["mppt150/DC_0_voltage"] == [26.0, 26.0], "state wins over values"

    default = client.get(f"/control/alerts/{tid}", headers=AUTH).get_json()["series"]
    assert set(default) == {"t", "over", "mppt150/DC_0_voltage"}


def test_alert_id_with_a_trailing_newline_is_refused(client, runtime_dirs):
    """R-12: `$` matches before a final newline; fullmatch does not."""
    from ecowhen_power_system.control.alerts import ticket_paths
    tid = _ticket(runtime_dirs, 1)
    assert client.get(f"/control/alerts/{tid}%0A", headers=AUTH).status_code == 404
    with pytest.raises(ValueError):
        ticket_paths(runtime_dirs.ALERTS_DIR, tid + "\n")


def test_bad_alert_knobs_are_a_400_and_nothing_is_saved(client, runtime_dirs):
    """R-5: these used to save with a 200 and switch alerts off in silence."""
    from test_alerts import BAD_ALERT_KNOBS
    assert client.put("/control/config", headers=AUTH, json={}).status_code == 200
    saved = runtime_dirs.CONTROL_CONFIG_PATH.read_text()
    for alerts, name in BAD_ALERT_KNOBS:
        r = client.put("/control/config", headers=AUTH, json={"alerts": alerts})
        assert r.status_code == 400 and name in r.get_json()["error"], alerts
    assert runtime_dirs.CONTROL_CONFIG_PATH.read_text() == saved


def test_alert_ack_is_idempotent_and_the_first_wins(client, runtime_dirs):
    tid = _ticket(runtime_dirs, 1)
    first = client.post(f"/control/alerts/{tid}/ack", json={"by": "dashboard"},
                        headers=AUTH).get_json()
    again = client.post(f"/control/alerts/{tid}/ack", json={"by": "someone"},
                        headers=AUTH).get_json()
    assert first["acked"] and again["acked_by"] == "dashboard"
    assert again["acked_at"] == first["acked_at"]


def test_alert_delete_refuses_active_and_removes_cleared(client, runtime_dirs):
    live = _ticket(runtime_dirs, 1, "active")
    done = _ticket(runtime_dirs, 2, "cleared")
    client.post(f"/control/alerts/{done}/ack", headers=AUTH)
    assert client.delete(f"/control/alerts/{live}", headers=AUTH).status_code == 409
    assert client.delete(f"/control/alerts/{done}", headers=AUTH).get_json() == {
        "deleted": done}
    assert not list(runtime_dirs.ALERTS_DIR.glob(f"{done}.*"))
    assert done not in json.loads(runtime_dirs.ALERT_ACKS_PATH.read_text())
    assert client.delete(f"/control/alerts/{done}", headers=AUTH).status_code == 404


@pytest.mark.parametrize("bad", ["nope", "A261128-x", "..%2F..%2Fetc", "A26112-1"])
def test_an_unknown_or_malformed_alert_id_is_404(client, bad):
    url = f"/control/alerts/{bad}"
    assert client.get(url, headers=AUTH).status_code == 404
    assert client.post(url + "/ack", headers=AUTH).status_code == 404
    assert client.delete(url, headers=AUTH).status_code == 404


def test_alerts_need_the_key(client):
    assert client.get("/control/alerts").status_code == 401


# --- safe mode ---------------------------------------------------------------

def test_safe_mode_round_trip_and_reentry_keeps_since(client, runtime_dirs):
    assert client.get("/control/safe_mode", headers=AUTH).get_json()["active"] is False
    entered = client.put("/control/safe_mode", json={"active": True, "reason": "storm",
                                                     "source": "dashboard"},
                         headers=AUTH).get_json()
    assert entered["active"] and entered["reason"] == "storm"
    assert entered["source"] == "dashboard" and entered["since"]
    again = client.put("/control/safe_mode", json={"active": True, "reason": "other"},
                       headers=AUTH).get_json()
    assert again["since"] == entered["since"] and again["reason"] == "storm"
    assert client.get("/control/safe_mode", headers=AUTH).get_json()["active"] is True


def test_safe_mode_needs_a_boolean(client):
    for body in ({}, {"active": "yes"}, {"active": 1}):
        assert client.put("/control/safe_mode", json=body, headers=AUTH).status_code == 400


def test_safe_mode_release_clears_the_users_intent_but_keeps_resets(client, runtime_dirs):
    client.put("/control/safe_mode", json={"active": True}, headers=AUTH)
    runtime_dirs.MODE_REQUESTS_PATH.write_text(json.dumps({
        "modes": ["wallbox"], "resets": {"wallbox": "tok"},
        "bookings": [{"id": "b", "mode": "wallbox", "start": "2999-01-01T00:00:00+00:00",
                      "end": "2999-01-02T00:00:00+00:00"}]}))
    body = client.put("/control/safe_mode", json={"active": False}, headers=AUTH).get_json()
    assert body["active"] is False
    intent = json.loads(runtime_dirs.MODE_REQUESTS_PATH.read_text())
    assert intent["modes"] == [] and intent["bookings"] == []
    assert intent["resets"] == {"wallbox": "tok"}
    assert json.loads(runtime_dirs.SAFE_MODE_PATH.read_text())["active"] is False


def test_safe_mode_applied_and_converged_come_from_the_status_files(client, runtime_dirs):
    body = client.get("/control/safe_mode", headers=AUTH).get_json()
    assert body["applied"] is None and body["converged"] is None
    assert body["control"] == "down"

    client.put("/control/safe_mode", json={"active": True}, headers=AUTH)
    status = {"safe_mode": {"active": True, "reason": "x", "chargers_on": True}}
    runtime_dirs.MODES_STATUS_PATH.write_text(json.dumps(status))
    services = {"multiplus_ac": {"phase": "satisfied", "target_on": False},
                "mppt150_charger": {"phase": "satisfied", "target_on": True}}
    runtime_dirs.SERVICES_STATUS_PATH.write_text(json.dumps({"services": services}))
    body = client.get("/control/safe_mode", headers=AUTH).get_json()
    assert body["applied"] is True and body["chargers_on"] is True
    assert body["converged"] is True

    services["multiplus_ac"]["target_on"] = True     # settled — on the wrong target
    runtime_dirs.SERVICES_STATUS_PATH.write_text(json.dumps({"services": services}))
    assert client.get("/control/safe_mode", headers=AUTH).get_json()["converged"] is False
    services["multiplus_ac"]["target_on"] = False

    services["multiplus_ac"]["phase"] = "converging"        # e.g. unreadable
    runtime_dirs.SERVICES_STATUS_PATH.write_text(json.dumps({"services": services}))
    assert client.get("/control/safe_mode", headers=AUTH).get_json()["converged"] is False

    status["safe_mode"]["active"] = False
    runtime_dirs.MODES_STATUS_PATH.write_text(json.dumps(status))
    assert client.get("/control/safe_mode", headers=AUTH).get_json()["applied"] is False


def test_safe_mode_status_survives_status_files_that_are_not_objects(client, runtime_dirs):
    """R-13: a `[]` in either status file is "no status", not a 500."""
    client.put("/control/safe_mode", json={"active": True}, headers=AUTH)
    runtime_dirs.MODES_STATUS_PATH.write_text("[]")
    runtime_dirs.SERVICES_STATUS_PATH.write_text("[]")
    r = client.get("/control/safe_mode", headers=AUTH)
    assert r.status_code == 200 and r.get_json()["applied"] is None

    runtime_dirs.MODES_STATUS_PATH.write_text(json.dumps(
        {"safe_mode": {"active": True, "chargers_on": False}}))
    runtime_dirs.SERVICES_STATUS_PATH.write_text(json.dumps({"services": {"x": []}}))
    body = client.get("/control/safe_mode", headers=AUTH).get_json()
    assert body["converged"] is False


def test_safe_mode_refuses_on_but_allows_off_and_the_chargers(client, runtime_dirs):
    client.put("/control/safe_mode", json={"active": True}, headers=AUTH)
    r = client.post("/actuators/multiplus_mode", json={"on": True}, headers=AUTH)
    assert r.status_code == 409 and "safe mode" in r.get_json()["error"]
    assert client.post("/actuators/multiplus_mode", json={"on": False},
                       headers=AUTH).status_code == 200
    assert client.post("/actuators/mppt150_mode", json={"on": True},
                       headers=AUTH).status_code == 200
    [path] = runtime_dirs.DATA_DIR.glob("commands_*.csv")
    assert any("multiplus_mode" in line and "409" in line
               for line in path.read_text().splitlines())
