"""Alert tickets: the hold logic, the files, the outbox.

Times are explicit and the knobs are set explicitly (5 s raise, 60 s clear), so no
test depends on the shipped default.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ecowhen_power_system.control.alert_rules import RULES, MpptVoltageDeviation
from ecowhen_power_system.control.alerts import AlertEngine, Finding, read_header
from ecowhen_power_system.control.config import TZ, ControlConfig

T0 = TZ.localize(datetime(2026, 11, 28, 11, 56, 55))


def at(s):
    return T0 + timedelta(seconds=s)


def raw(v150, v100, i150=0, i100=0):
    return {"mppt150/DC_0_voltage": v150, "mppt100/DC_0_voltage": v100,
            "mppt150/DC_0_current": i150, "mppt100/DC_0_current": i100}


OVER, UNDER = raw(26.00, 26.12, 3.9, 2.1), raw(26.00, 26.04)


def alerts_cfg(enabled=True, notify=None, **rule):
    return ControlConfig.from_dict({"alerts": {
        "notify": notify or {"enabled": True, "retry_seconds": 60},
        "mppt_voltage_deviation": {"enabled": enabled, "raise_after_seconds": 5,
                                   "clear_after_seconds": 60, **rule},
    }}).alerts


class Post:
    def __init__(self):
        self.calls, self.headers, self.fail, self.status = [], [], False, 200

    def __call__(self, url, json, headers, timeout):
        if self.fail:
            raise ConnectionError("masterbot down")
        self.headers.append(headers)
        if 200 <= self.status < 300:
            self.calls.append(json)
        return SimpleNamespace(status_code=self.status)


@pytest.fixture
def post():
    return Post()


@pytest.fixture
def engine(runtime_dirs, post):
    return AlertEngine(RULES, runtime_dirs.ALERTS_DIR, post=post)


def feed(engine, cfg, readings):
    """readings: [(seconds, raw)]"""
    for s, r in readings:
        engine.evaluate(at(s), r, {"control_mode": "auto"}, cfg)


def headers(engine):
    return sorted(engine._headers(), key=lambda h: h["id"])


def lines(engine, ticket_id):
    return (engine.dir / f"{ticket_id}.jsonl").read_text().splitlines()


# --- hold logic ---------------------------------------------------------------

def test_one_over_reading_does_not_raise(engine):
    feed(engine, alerts_cfg(), [(0, OVER)])
    assert headers(engine) == []


def test_two_over_readings_5s_apart_raise_from_the_first(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER)])
    (h,) = headers(engine)
    assert h["id"] == "A261128-1" and h["status"] == "active"
    assert h["started_at"] == at(0).isoformat() and h["raised_at"] == at(5).isoformat()
    snaps = [json.loads(l) for l in lines(engine, h["id"])]
    assert [s["t"] for s in snaps] == [at(0).isoformat(), at(5).isoformat()]
    assert snaps[0]["state"] == OVER and snaps[0]["control"] == {"control_mode": "auto"}


def test_an_under_reading_resets_the_raise_clock(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (3, UNDER), (6, OVER), (10, OVER)])
    assert headers(engine) == []
    feed(engine, alerts_cfg(), [(11, OVER)])
    assert headers(engine)[0]["started_at"] == at(6).isoformat()


def test_a_short_dip_keeps_the_ticket_open(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER), (10, UNDER), (69, UNDER), (70, OVER)])
    assert headers(engine)[0]["status"] == "active"


def test_60s_under_clears_counted_from_the_first_under_reading(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER), (20, OVER), (30, UNDER), (40, UNDER),
                                (89, UNDER)])
    assert headers(engine)[0]["status"] == "active"
    feed(engine, alerts_cfg(), [(90, UNDER)])
    (h,) = headers(engine)
    assert h["status"] == "cleared"
    assert h["cleared_at"] == at(90).isoformat()
    assert h["ended_at"] == h["last_over_at"] == at(20).isoformat()


def test_an_over_reading_during_the_clear_countdown_restarts_it(engine):
    """R2: "stayed at or below for clear_after". One over in the countdown puts the
    clock back to the next under reading, not to the first dip."""
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)]
         + [(s, UNDER) for s in range(10, 61, 10)]       # 50 s under
         + [(70, OVER)]
         + [(s, UNDER) for s in range(80, 131, 10)])     # 50 s under again
    assert headers(engine)[0]["status"] == "active"
    feed(engine, cfg, [(140, UNDER)])                     # 60 s since 80
    (h,) = headers(engine)
    assert h["status"] == "cleared" and h["ended_at"] == at(70).isoformat()


def test_a_recurrence_gets_a_new_id(engine):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER), (10, UNDER), (70, UNDER),
                       (100, OVER), (105, OVER)])
    assert [h["id"] for h in headers(engine)] == ["A261128-1", "A261128-2"]


def test_the_seq_survives_deleting_the_last_ticket(engine):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER), (10, UNDER), (70, UNDER)])
    for p in engine.dir.glob("A261128-1.*"):
        p.unlink()
    feed(engine, cfg, [(100, OVER), (105, OVER)])
    assert [h["id"] for h in headers(engine)] == ["A261128-2"]


def test_one_line_per_evaluation_and_the_count_matches(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER), (10, OVER), (15, UNDER), (20, OVER)])
    (h,) = headers(engine)
    assert h["snapshot_count"] == len(lines(engine, h["id"])) == 5


def test_an_unchanged_timestamp_is_not_evaluated(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER), (5, OVER), (5, UNDER)])
    (h,) = headers(engine)
    assert h["snapshot_count"] == 2


def test_a_missing_voltage_moves_no_clock(engine):
    missing = raw(None, 26.1)
    feed(engine, alerts_cfg(), [(0, OVER), (3, missing), (5, OVER)])
    (h,) = headers(engine)
    assert h["started_at"] == at(0).isoformat() and h["snapshot_count"] == 2
    feed(engine, alerts_cfg(), [(10, UNDER), (50, missing), (69, UNDER)])
    assert headers(engine)[0]["status"] == "active"
    assert headers(engine)[0]["snapshot_count"] == 4


def test_a_raising_rule_is_skipped_and_the_others_run(runtime_dirs, post):
    class Boom:
        name, title, fields = "boom", "Boom", ()

        def evaluate(self, ctx, cfg):
            raise RuntimeError("bug")

    cfg = alerts_cfg()
    cfg.boom = cfg.mppt_voltage_deviation
    engine = AlertEngine([Boom(), MpptVoltageDeviation()], runtime_dirs.ALERTS_DIR, post=post)
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    assert [h["rule"] for h in headers(engine)] == ["mppt_voltage_deviation"]


def test_a_disabled_rule_closes_its_open_ticket(engine):
    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER)])
    feed(engine, alerts_cfg(enabled=False), [(10, OVER)])
    (h,) = headers(engine)
    assert h["status"] == "cleared" and h["ended_at"] == at(5).isoformat()
    assert "rule disabled" in h["message"]["text"]


def test_a_restart_resumes_the_active_ticket_and_clears_it_later(engine, runtime_dirs, post):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER), (10, OVER)])
    again = AlertEngine(RULES, runtime_dirs.ALERTS_DIR, post=post)
    feed(again, cfg, [(20, UNDER), (79, UNDER)])
    assert headers(again)[0]["status"] == "active"
    feed(again, cfg, [(80, UNDER)])
    (h,) = headers(again)
    assert h["status"] == "cleared" and h["ended_at"] == at(10).isoformat()
    assert h["snapshot_count"] == len(lines(again, h["id"])) == 6


def test_a_restart_clears_older_active_tickets_of_the_same_rule(engine, runtime_dirs, post):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    (old,) = headers(engine)
    stale = {**old, "id": "A261127-1", "started_at": (T0 - timedelta(days=1)).isoformat()}
    (engine.dir / "A261127-1.json").write_text(json.dumps(stale))
    again = AlertEngine(RULES, runtime_dirs.ALERTS_DIR, post=post)
    status = {h["id"]: h["status"] for h in headers(again)}
    assert status == {"A261127-1": "cleared", "A261128-1": "active"}


def test_float_noise_at_the_threshold_is_not_over():
    assert 26.12 - 26.02 > 0.1          # the trap
    f = MpptVoltageDeviation().evaluate(
        SimpleNamespace(raw=raw(26.12, 26.02)), alerts_cfg().mppt_voltage_deviation)
    assert f == Finding(over=False, values={"v150": 26.12, "v100": 26.02, "spread": 0.1,
                                            "i150": 0.0, "i100": 0.0})


def test_the_knobs_come_from_the_config_and_are_validated():
    c = ControlConfig.from_dict({"alerts": {"mppt_voltage_deviation": {
        "raise_after_seconds": 7, "max_deviation": 0.2}}}).alerts.mppt_voltage_deviation
    assert (c.raise_after_seconds, c.clear_after_seconds, c.max_deviation) == (7, 120, 0.2)
    with pytest.raises(ValueError, match="clear_after_seconds"):
        ControlConfig.from_dict({"alerts": {"mppt_voltage_deviation": {
            "clear_after_seconds": -1}}})


# --- notify -------------------------------------------------------------------

def run_episode(engine, cfg):
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)
    feed(engine, cfg, [(10, UNDER), (70, UNDER)])
    engine.flush(at(70), cfg.notify)


BAD_ALERT_KNOBS = [
    ({"mppt_voltage_deviation": {"max_deviation": "abc"}}, "max_deviation"),
    ({"mppt_voltage_deviation": {"max_deviation": -1}}, "max_deviation"),
    ({"mppt_voltage_deviation": {"max_deviation": 0}}, "max_deviation"),
    ({"mppt_voltage_deviation": {"clear_after_seconds": "x"}}, "clear_after_seconds"),
    ({"mppt_voltage_deviation": {"enabled": "false"}}, "enabled"),
    ({"notify": {"retry_seconds": "x"}}, "retry_seconds"),
    ({"notify": {"timeout_seconds": -1}}, "timeout_seconds"),
    ({"notify": {"enabled": "false"}}, "enabled"),
]


@pytest.mark.parametrize("alerts,name", BAD_ALERT_KNOBS)
def test_bad_alert_knobs_are_refused_at_load(alerts, name):
    """R-5: each of these was saved with a 200 and then disabled alerts silently."""
    with pytest.raises(ValueError, match=name):
        ControlConfig.from_dict({"alerts": alerts})


def test_every_bool_knob_must_be_a_bool():
    with pytest.raises(ValueError, match="enabled"):
        ControlConfig.from_dict({"agents": {"system_safety": {"enabled": "false"}}})
    assert ControlConfig.from_dict({"agents": {"system_safety": {
        "enabled": False, "confirmed_disable": True}}}).agents.system_safety.enabled is False


def test_raised_and_cleared_are_each_sent_once_with_an_id(engine, post):
    cfg = alerts_cfg()
    run_episode(engine, cfg)
    engine.flush(at(200), cfg.notify)
    assert [c["id"] for c in post.calls] == ["A261128-1:raised", "A261128-1:cleared"]
    assert all(c["to"] == "andreas" for c in post.calls)


def test_a_failure_stays_pending_and_backs_off(engine, post):
    cfg = alerts_cfg()
    post.fail = True
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)
    post.fail = False
    engine.flush(at(64), cfg.notify)
    assert post.calls == []
    engine.flush(at(65), cfg.notify)
    assert [c["id"] for c in post.calls] == ["A261128-1:raised"]


def test_the_secret_header_is_sent_from_the_env(engine, post, monkeypatch):
    monkeypatch.setenv("MASTERBOT_SECRET", "s3cret")
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)
    assert post.headers == [{"X-Masterbot-Secret": "s3cret"}]


def test_an_unset_secret_sends_an_empty_header(engine, post, monkeypatch):
    monkeypatch.delenv("MASTERBOT_SECRET", raising=False)
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)
    assert post.headers == [{"X-Masterbot-Secret": ""}]


def test_a_401_stays_pending_and_backs_off(engine, post):
    cfg = alerts_cfg()
    post.status = 401
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)
    assert engine._outbox == ["A261128-1:raised"] and engine._last_failure == at(5)
    post.status = 200
    engine.flush(at(64), cfg.notify)
    assert post.calls == []
    engine.flush(at(65), cfg.notify)
    assert [c["id"] for c in post.calls] == ["A261128-1:raised"]


def test_a_new_engine_resends_only_what_notified_lacks(engine, runtime_dirs, post):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    engine.flush(at(5), cfg.notify)                  # raised goes out
    post.fail = True
    feed(engine, cfg, [(10, UNDER), (70, UNDER)])
    engine.flush(at(70), cfg.notify)                 # cleared does not
    post.fail = False
    again = AlertEngine(RULES, runtime_dirs.ALERTS_DIR, post=post)
    again.flush(at(80), cfg.notify)
    assert [c["id"] for c in post.calls] == ["A261128-1:raised", "A261128-1:cleared"]


def test_a_deleted_ticket_drops_its_pending_message(engine, post):
    cfg = alerts_cfg()
    feed(engine, cfg, [(0, OVER), (5, OVER)])
    for p in engine.dir.glob("A261128-1.*"):
        p.unlink()
    engine.flush(at(5), cfg.notify)
    assert post.calls == [] and engine._outbox == []


def test_notify_disabled_sends_nothing(engine, post):
    run_episode(engine, alerts_cfg(notify={"enabled": False}))
    assert post.calls == []


def test_the_texts_carry_id_voltages_spread_and_currents(engine, post):
    cfg = alerts_cfg()
    run_episode(engine, cfg)
    raised, cleared = (c["message"] for c in post.calls)
    for s in ("A261128-1", "26.00 V", "26.12 V", "spread 0.12 V", "limit 0.10 V",
              "3.9 A", "2.1 A", "Since 11:56:55"):
        assert s in raised
    assert cleared.startswith("CLEARED A261128-1")
    assert "11:56:55–11:57:00" in cleared and "last spread 0.04 V" in cleared


# --- in the process ---------------------------------------------------------

@pytest.fixture
def unit(runtime_dirs):
    from test_control import FakeGateway
    from ecowhen_power_system.control_main import ControlUnit

    unit = ControlUnit(ControlConfig(), gateway=FakeGateway())
    unit.forecast_provider = SimpleNamespace(get=lambda: None)
    unit.alerts._post = Post()
    return unit


def test_the_engine_runs_in_manual_mode(unit, runtime_dirs):
    from test_control import write_state
    from ecowhen_power_system.control.config import now

    unit.config.control_mode = "manual"
    unit.reload_config = lambda: None
    t = now()
    for s in (0, 5):
        write_state(runtime_dirs, timestamp=(t + timedelta(seconds=s)).isoformat(),
                    **OVER)
        unit.cycle(t_now=t + timedelta(seconds=s))
    (h,) = unit.alerts._headers()
    snap = json.loads(lines(unit.alerts, h["id"])[0])
    assert snap["control"]["control_mode"] == "manual"
    assert snap["state"]["mppt150/DC_0_voltage"] == 26.00
    assert set(snap["control"]["services"]["multiplus_ac"]) == {"target_on", "phase"}


def test_an_alert_engine_error_does_not_break_the_cycle(unit, runtime_dirs):
    from test_control import write_state

    def boom(*a, **kw):
        raise RuntimeError("alert bug")

    unit.alerts.evaluate = unit.alerts.flush = boom
    write_state(runtime_dirs)
    assert "modes" in unit.cycle()


def test_a_malformed_header_is_closed_and_the_engine_starts(runtime_dirs, post, capsys):
    """R-4: an active header without `values` (hand-edited, a future schema) used to
    raise in the rule's message, and the engine — and with it Control — never
    started.

    R-19: skipping it was not enough — it stayed `active` (the Gateway refuses to
    delete it) and its raised message, which cannot be rendered, sat at the head of
    the outbox and blocked every later one. Now it is closed with a fallback message
    naming why, so it is deletable, and `flush` skips what it cannot render."""
    d = runtime_dirs.ALERTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    for n, started in ((1, "2026-11-28T09:00:00+01:00"), (2, "2026-11-28T10:00:00+01:00")):
        (d / f"A261128-{n}.json").write_text(json.dumps(
            {"id": f"A261128-{n}", "rule": "mppt_voltage_deviation", "status": "active",
             "started_at": started, "raised_at": started, "snapshot_count": 0}))

    engine = AlertEngine(RULES, d, post=post)
    out = capsys.readouterr().out
    assert "closing unreadable ticket A261128-2" in out    # would have been resumed
    assert engine._episodes["mppt_voltage_deviation"].ticket is None
    for n in (1, 2):
        h = read_header(d, f"A261128-{n}")
        assert h["status"] == "cleared", "cleared, so the Gateway lets it be deleted"
        assert f"CLEARED A261128-{n}" in h["message"]["text"]

    feed(engine, alerts_cfg(), [(0, OVER), (5, OVER)])
    assert [h["status"] for h in headers(engine)] == ["cleared", "cleared", "active"]
    assert read_header(d, "A261128-3")["raised_at"] == at(5).isoformat()

    engine.flush(at(6), alerts_cfg().notify)
    sent = [c["id"] for c in post.calls]
    assert "A261128-3:raised" in sent, "the new ticket is not blocked"
    assert {"A261128-1:cleared", "A261128-2:cleared"} <= set(sent)
    assert engine._outbox == []
    assert capsys.readouterr().out.count("cannot render A261128-1:raised") == 1
    engine.flush(at(200), alerts_cfg().notify)
    assert "cannot render" not in capsys.readouterr().out, "printed once"


def test_the_gateway_deletes_a_header_control_could_not_render(runtime_dirs, post):
    """R-19, end to end: the closed header is a normal cleared ticket to the Gateway."""
    from ecowhen_power_system.gateway import alerts as gw_alerts

    d = runtime_dirs.ALERTS_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "A261128-1.json").write_text(json.dumps(
        {"id": "A261128-1", "rule": "mppt_voltage_deviation", "status": "active",
         "started_at": "2026-11-28T09:00:00+01:00", "snapshot_count": 0}))
    AlertEngine(RULES, d, post=post)
    assert gw_alerts._header_or_none("A261128-1")["status"] == "cleared"


def test_control_starts_when_the_alert_engine_cannot(runtime_dirs, monkeypatch, capsys):
    """R-4: safety and safe mode run in Control; an alert engine that cannot start
    (a directory it cannot create, a bug) must not take them down with it."""
    from test_control import FakeGateway, write_state
    from ecowhen_power_system import control_main

    def boom(*a, **kw):
        raise PermissionError("data/alerts not writable")

    monkeypatch.setattr(control_main, "AlertEngine", boom)
    unit = control_main.ControlUnit(ControlConfig(), gateway=FakeGateway())
    unit.forecast_provider = SimpleNamespace(get=lambda: None)
    assert "alerts are OFF" in capsys.readouterr().out
    write_state(runtime_dirs)
    assert "modes" in unit.cycle()
