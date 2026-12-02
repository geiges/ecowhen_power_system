# ecowhen_power_system

Four processes monitoring and controlling a solar / inverter / battery installation on a
Venus OS box. One package, four entrypoints.

*This file describes the system as it is now. `docs/soc_estimator_diagnostic.md` holds the
estimator's calibration evidence, and `deploy/README.md` the deployment procedure.*

## The four processes

| # | Entrypoint | Concern | Hardware I/O |
|---|---|---|---|
| ① | `ecops-power-system` | The system model: discover topology, poll every source, derive battery clamp values, estimate SOC. Produces both contracts. | D-Bus **read**, aux HTTP read |
| ② | `ecops-gateway` | REST, and the **sole writer** of hardware. Resolves logical actuator names from the topology contract. | D-Bus / VE.Direct / Tasmota **write** + read |
| ③ | `ecops-logger` | Persist the time series. Nothing reads it. | none |
| ④ | `ecops-control` | Agents, modes, services, arbitration. Pure brain. | none |

Start order **① → ② and ③ → ④**. ② and ③ are independent; ④ needs ②'s REST and ①'s
`state.json`, never ③.

## Invariants

1. **Exactly one process writes hardware** — the Gateway. The one exception is bounded and
   deliberate: `discovery.startup_sequence()` writes `/Mode` to wake the Multiplus so its DC
   measurements exist, at startup only, restoring what it found — and never while safe mode
   is active. `--no-startup-sequence` disables it. Nothing else in the Power System may write. Safe mode and the alert
   engine hold this: safe mode acts through services and the Gateway, and the engine has
   no gateway handle at all.
2. **The brain holds no hardware I/O and no magic numbers.** Control says
   `command("multiplus_mode", on=True)`; the Gateway resolves that to `/Mode` = 3.
   `grep -rn "dbus-send\|pydbus" ecowhen_power_system/control/` must return no code.
   Still true with alerts: Control's only new I/O is HTTP to the masterbot, and every
   threshold (`max_deviation`, the hold times, the SOC hysteresis) is config.
3. **The Logger is a pure sink.** If something needs to read a logged value, that value
   belongs in `state.json` instead. Alert snapshots copy `state.json`, never the CSVs.
4. **Ordering is declarative.** A Mode declares required Services; Services are
   reference-counted and own their own actuation, verification and retry.
5. **A component class carries everything needed to reach the hardware it describes** —
   transport, register, on/off values, in `component_actuators`. `config_default` declares
   no actuators. The exception is `connector_R0` / `voltage_offset`: those describe the
   *cable between a source and the battery clamps*, so they live on `Generic_Battery`.
6. **There is one `system_components` list**, bus and HTTP devices alike. An HTTP device
   is a component with `hardware = None`, which every bus walk already skips, and it is
   identified by being able to `get_labeled_data()` — `psystem.http_components()`, the
   only place that asks. Adding a plug is one entry in `config_default`; discovery,
   polling, the CSV split and the actuator registry all follow from it.

## Files

```
paths.py                RUNTIME_DIR (tmpfs, ephemeral) vs DATA_DIR (durable). Both env-overridable.
health.py               Process heartbeats: `beat()` in each loop, `snapshot()` for GET /health.
config_default.py       THE calibration for this installation. Physical measurements — never retype.
                        One `system_components` list; `aggregation.AUX_POWER_COLUMNS` is the
                        one thing a new plug does not get for free.
specifications.py       Cell chemistry incl. the OCV curve; safety limits derive from n_cells x spec.
components.py           Composition layer over manufacturer/.
manufacturer/victron.py DBusComponent (bus primitives, get_bus, read_number/write_number) + Victron classes.
manufacturer/__init__.py ActuatorType and HttpComponent — the vocabulary more than one maker needs.
manufacturer/tasmota.py Tasmota smart plugs.  manufacturer/deye.py  Deye Sun inverter.
discovery.py            startup sequence → bus walk → system_configuration.yaml + actuator registry + calibration guard.
poll.py                 D-Bus + aux → estimator → state.json. SocTracker, durable SOC persistence.
battery_simulation.py   The battery: Thevenin model, clamp derivation, coulomb counting, EKF. One class.
kalman.py               Harvested EKF. np.matrix on purpose — see below.
logger.py               split_state, CsvLogger (rotation, dedup, growable columns), StateLogger.
aggregation.py          daily.csv — time-weighted energies, per-day max/min, idempotent per date.
gateway/                app (auth, mtime-reloading registry), transports, actuators, control, files.
gateway/alerts.py       The four alert routes: list, detail + series, ack, delete.
control/                config, state, forecast, projection, gateway_client, service/mode/coordinator
                        (Booking + Plan live in coordinator.py; it imports nothing from the
                        package, so the spike tests carry no hardware in their import graph),
                        actuation (this installation's services + modes), agents/, decision_log.
control/alerts.py       AlertEngine: hold logic, tickets, outbox. `read_header`/`ticket_paths` are
                        shared with the Gateway.
control/alert_rules.py  One class per rule, and `RULES`.
control/safe_mode.py    `read(path)` (fail closed) and the charger hysteresis `chargers_on`.
tools/replay.py         Score estimator changes against recorded CSVs. Use this, not argument.
tools/replay_alerts.py  Run the real AlertEngine over a recorded CSV at a given tick phase.
deploy/                 push / install / start / doctor. README.md is the procedure
                        and the reasoning behind the deployment's shape.
```

## The two contracts

Both produced by the Power System, in `RUNTIME_DIR`.

- **`system_configuration.yaml`** — topology: components, variable/state poll maps, and the
  actuator registry (logical name → transport + address + on/off, separate `write` and `read`
  endpoints; a `read` may carry a `confirm` naming a variable and a threshold that must also
  hold for `on`).
- **`state.json`** — raw bus readings verbatim, plus derived `battery/voltage`,
  `battery/current`, `battery/voltage_spread`, `SOC_Kf`, `SOC_counted`,
  `time_to_low_battery`, `soc_above_threshold_since`, aux power keys, and a tz-aware ISO
  `timestamp`. Every plain `<component>/temperature` key (the DS18B20 probes) is collected
  by name into `CurrentState.sensor_temps`, and the safety agent watches each one on the
  battery's own limits — one compartment, one rating — so a probe added to
  `system_components` is supervised with no second edit, and one that stops reporting
  drops out rather than reading as 0 °C.

**`system/battery_voltage` and every `mppt*/DC_0_voltage` are raw terminal readings.** The
derived clamp values are `battery/*`. Anything wanting the number the estimator uses reads
`battery/voltage`.

**`data/commands_YY-MM-DD.csv` is the record of every write**, one row per POST that got
as far as a target — `time, actuator, on, value_written, source, reason, accepted, result`
— written, simulated (`DISABLED`) or refused. The **Gateway** writes it, not Control,
because it is the one writer: a dashboard click in manual mode lands in the same file as
the coordinator, with `source` = `http:<addr>`. Control names itself in the POST body:
safety as `system_safety` + its reason, a service as the chain
`wallbox_charger ← wallbox ← wallbox_optimal_charge` with the mode's `last_change` as
reason. The write people ask about follows a *release*, when nobody holds the service any
more, so a service remembers who last let go and a mode remembers what each requester last
said: `released by wallbox_optimal_charge (booking 10:00–12:00 …)`. Those reason strings
feed only this log; nothing decides on them. Unbounded, and it only grows on a write.

Durable: `soc_state.json`, `mode_requests.json`, `control_config.yaml`, `control_log.jsonl`,
`safe_mode.json`, `alert_acks.json`, `alerts/`, the CSVs. Everything else is regenerated at startup. `control_log.jsonl` is the one durable
file that is *bounded* rather than kept — `log_max_entries` (200), trimmed amortised, so it
holds between N and 2N lines. It is a scrollback, not an archive; the time series is in the
CSVs.

## Actuators, services, modes

Seven actuators, resolved from the component classes onto the bus: `multiplus_mode`,
`mppt150_mode`, `mppt100_mode`, `mppt100_load`, `wallbox_relay`, `ac_inverter_relay`,
`ac_other_relay`.

**Every actuator is a service, and a mode is a set of services.** The two layers are still
deliberately named differently, and the rule is now explicit: a **service is named for the
hardware it switches**, a **mode for what the user wants**. Actuator names are the Gateway's
and are left alone — `ac_inverter_relay` is the Tasmota that feeds mains to the Deye, which
is exactly why the service on top of it is called `deye_inverter`.

| service | actuator | hardware |
|---|---|---|
| `multiplus_ac` | `multiplus_mode` | the Multiplus II inverter |
| `mppt100_dc_load` | `mppt100_load` | the MPPT's DC load output — the compartment fans |
| `mppt150_charger` | `mppt150_mode` | the MPPT 150/35 solar charger |
| `mppt100_charger` | `mppt100_mode` | the MPPT 100/20 solar charger |
| `wallbox_charger` | `wallbox_relay` | the wallbox charging plug |
| `deye_inverter` | `ac_inverter_relay` | mains to the Deye (the plug has no function of its own) |
| `other_ac_supply` | `ac_other_relay` | the spare AC socket |

| mode | primary service | prerequisites |
|---|---|---|
| `wallbox` | `wallbox_charger` | `multiplus_ac` |
| `ac_solar` | `deye_inverter` | `multiplus_ac` |
| `ac_other` | `other_ac_supply` | `multiplus_ac` (and `blocked_by` `wallbox`) |
| `cooling` | — | `mppt100_dc_load` |
| `dc_solar` | — | `mppt150_charger`, `mppt100_charger` |

**Temporary:** the MPPT's load switch is broken, so cooling is wired to run off the AC
inverter instead. `wallbox` therefore no longer requires `mppt100_dc_load` — it gets
cooling for free via `multiplus_ac`. Put the prerequisite back when the switch works.
Safety still requests the `cooling` mode; it never blocked on it. The actuator itself is
now **simulated by the Gateway** — `mppt100_load` is in `gateway/actuators.py`'s `DISABLED`,
so a POST records the target and a GET replays it without touching VE.Direct or the bus.
Nothing above the Gateway changes: safety still commands it, `mppt100_dc_load` still
converges instead of burning its retries. Empty `DISABLED` when the switch works.
| `main_ac` | — | `multiplus_ac` — the user's "I want mains" |

A mode's **primary** service is the one it holds only once its prerequisites are satisfied,
and lets go of first on the way down. That is the two-level ordering, and it is why a plug is
not simply another prerequisite: parallel convergence would switch the wallbox on before the
inverter had mains. The primary is required and released in the **declare pass**, not in the
mode reconcile — the tick order is declare → services → modes, so a release deferred to the
reconcile would come one pass too late, and the tick where safety cuts the Deye plug by
direct command would find the service still targeting `on` with the hardware off and drive it
straight back on. There is a test for exactly that.

The plugs gained what commanding them from the mode never had: a retry budget, a `failed`
phase and readback verification. The cost is one extra tick each way — the primary is
required in the declare pass and driven by the service pass, instead of being POSTed inline.

`deye_inverter` has exactly one owner, the `ac_solar` mode, so its reference count never
exceeds one; safety still cuts it as a direct command. **When the breach clears and the mode
is still wanted, the mode switches the plug back on** — it used to take a human. The plug
does not cycle on the limit, because safety *also* blocks the mode, and that block releases
on `warn_max` rather than on the limit (see below).

Only `multiplus_ac`, `mppt100_dc_load` and the two chargers carry a `services.*_default_on`
knob. The three plugs do not: a socket nobody asked for is off, and a setting saying otherwise
is a setting that switches the wallbox on by accident.

**`mppt_charger_default_on` is the one that defaults `true`**, and both chargers share it: a
solar charger nobody has an opinion about should be charging. The consequence is that
`dc_solar` can only ever switch them *on* — including back on after somebody switched one off
at the device — and letting go of the mode changes nothing. Set it `false` and `dc_solar`
becomes what decides whether the array charges at all. Nothing requests the mode today; it is
the user's switch and the hook a future "battery full, stop charging" agent would use.

### Auto and manual

`control_mode` (top level in `control_config.yaml`, `"auto"` | `"manual"`, default `auto`)
is the one switch over the whole brain. **`manual` pauses the mode graph; it does not tear
it down.** Only the safety agent runs — its direct commands and its inhibit still apply,
because those are the things that must not be switchable off — every planning agent is
skipped, and `Coordinator.tick` returns the status without reconciling anything. Nothing is
driven, so actuators are whatever the person at the box last POSTed to `/actuators/<name>`.
The exception is safe mode, which reconciles and forces even in manual (see "Safe mode").

It is deliberately **not** an inhibit. An inhibit releases every requester, which lets each
service revert to its `default_on` — and that revert *is* a write, generally to off. Someone
switching to manual asked for control to stop touching the hardware, not for it to switch
the hardware off on the way out. So the requesters, the mode states and the plans are all
left standing: back in `auto`, the graph resumes from where it was, and the first tick
re-reads every actuator, so a plug moved by hand meanwhile is driven back to what the modes
want. Anything not wanted at that point stands down through the ordinary path.

`control_mode` is in `GET /control/modes` (and `modes_status.json`) as its own key, because
a frozen graph reads as a bug without it. A value that is neither is refused at load with a
400 naming it — `ControlConfig.__post_init__` validates, so `PUT /control/config` and
`PUT /control/control_mode` are both covered by the one check.

`GET`/`PUT /control/control_mode` is the dashboard's switch: one key, so a button cannot
carry the rest of the config with it, and everything else in the file is preserved.
Named for the config key rather than `/control/mode`, which sits one character from
`/control/modes/<name>` and means something else entirely. Control picks the change up on
its next tick — `reload_config` runs every cycle.

### Saying no

A mode is wanted by requesters and forbidden by **blockers**, and one blocker outvotes every
requester. Blocking is not releasing: the requesters stay, so the want takes effect again by
itself when the block lifts. A blocked mode stands down through the ordinary DEACTIVATING
path — effect first, then the services — so nothing new happens on the way out. Both sets are
in `GET /control/modes` (`requesters`, `blockers`) and the detail line names who.

Two sources block, both recomputed every tick like everything else here (silence permits):

- **`ModeBlock(mode, agent, reason)`** — an agent saying "not this one, not now". Its own type
  rather than `ModeRequest(active=False)`, which means something weaker and already taken: that
  is *one agent withdrawing its own want*, and the mode stays up if somebody else still asks.
  Safety uses it for `ac_solar` — the direct command cuts the plug, the block stops the mode
  putting it back on. It arms at the metric's **`warn_max`, not its limit**, and that asymmetry
  is the deadband: cutting solar lowers the voltage, which clears the breach, which would
  re-arm the solar. Nothing latches; the hysteresis is entirely in the two thresholds, and
  both live in `battery` (`warn_max_voltage` 28.4 V under a 28.8 V limit, `warn_max_temp`
  40 °C under 45 °C) so tuning it is a `PUT /control/config`, not a deploy. A warn threshold
  on the wrong side of its limit is refused at load with a 400 naming it — it would otherwise
  read as configured and arm nothing.
- **`blocked_by`** on the mode class — one mode excluding another, declared **one-sidedly, and
  that declaration is the priority rule**: the mode that gives way is the one that says so.
  `ac_other` declares `blocked_by=["wallbox"]` (one AC budget, and the charger wins); `wallbox`
  knows nothing about it. It holds from the moment the wallbox is *wanted* until it is all the
  way back to `inactive`, both edges, so the two never overlap across a tick boundary. It is an
  exclusion, not a hardware interlock — within a single tick both can move.

There is deliberately **no way to forbid a service** — with one exception, safe mode (below),
whose global `force()` is owned by the coordinator and applied to every service at once,
never to one. Services are reference-counted precisely because several modes may legitimately
hold one; forcing one off would pull the inverter out from under a mode still using it.
Block the mode, and the service falls away by its own count.

**Actuators are declared explicitly in `component_actuators`; never auto-derive them from
`component_states`.** That list *is* the allowlist of what may be written. Deriving would also
break on the first non-binary state — `mppt_mode` maps `{0: "ideal", 1: "working", 4: "off"}`
with no `"on"` label, so `_on_off_from_mapping` raises. Where a mapping does carry on/off
labels, on/off are derived from it rather than restated; where it does not, the *actuator*
names the pair (`on=1, off=4` for `mppt_mode`) rather than the mapping being relabelled,
which would rewrite the logged state series and the dashboard that decodes it. `0` has never
appeared in the recorded data and would read as unknown — see `on: null` below. A VE.Direct
register carries no labels at all, which is why the fan declares them too.

Agents name modes and nothing else — no actuator, no value, no ordering. There are two ways
to want a mode, and both are resolved level-triggered on every tick:

- **`ModeRequest(mode, active, agent, reason)`** — "now". Recomputed wholesale every time its
  agent *runs*, so **silence is release** — measured from that agent's own last run, not from
  the tick. An agent that did not run this tick has not fallen silent: `control_main` latches
  each agent's last `(requests, blocks)` and answers for it, which is what makes a per-agent
  interval safe. Without that latch a five-minute agent would release the wallbox on the
  twenty-nine ticks between its runs and re-request it on the thirtieth.
- **`Booking(mode, start, end, reason)`** — an interval, `end` exclusive. An agent publishes
  its whole plan at once via `coordinator.set_plan(agent, bookings)`, and the coordinator asks
  each tick which bookings cover *now*.

The user is a requester like any other (source `user`), and wants a mode in two ways, both in
the durable `mode_requests.json`: `modes` is a standing want with no end, `bookings` is their
calendar. User bookings resolve through the same code as an agent's plan — the differences are
that they are durable, that the **Gateway** writes that file and Control only reads it, and
that Control re-reads it every tick rather than holding it.

Bookings detach planning cadence from execution: **an agent that runs republishes its plan;
one that does not keeps the plan it last published.** So a planning agent may run every hour
(or every day) and the boundary it planned is still honoured to within one tick.

Three bounds stop a plan outliving its author: a booking ends at its own `end` (pruned each
tick), an agent that **raises** has its plan dropped, and an agent that becomes **disabled**
has its plan dropped. The last two are explicit in `control_main._forget` — nothing else would
do it — and they drop the latched requests along with the plan, because both are how an agent
speaks. Dropping half would leave a switched-off agent still holding the wallbox on.

An **inhibit suppresses the calendar, it does not delete it.** Requesters are released, the
plans stay; when the inhibit clears, bookings still covering now take effect again.

Every plan — agents' and the user's — is published to `mode_schedule.json` (ephemeral) and
served at `GET /control/schedule`: a flat list sorted by `start`, each row carrying its
`source` and that source's `generated_at`, because a booking computed against a stale forecast
must not render as fact. A user's `generated_at` is when they last edited their calendar; an
agent's is when it last planned.
A booking is a *request*, not a guarantee of hardware state at that instant: the mode starts
activating at `start` and its services converge over the next tick or two.

Any agent may also publish `blocks` (see "Saying no"). Safety additionally carries `commands`
(immediate writes) and `inhibit`, both synchronous and neither a booking — and an inhibit
clears the blocks along with the requesters, since nothing is running to forbid.

### Giving up, and coming back

A service that burns its retry budget goes `failed` and stops driving; a mode whose
prerequisite failed goes `failed` and **keeps holding it** — a fault is something to look
at, not a reason to start tearing the system down. That is a genuine dead end and is meant
to be: nothing clears it on a timer.

**`POST /control/modes/<name>/reset` is the only way out.** Re-requesting the mode is not
one — the mode never released the service, so `require()` is a no-op on a name already in
the set and the burnt `_attempts` stays burnt. `Mode.reset` *releases*, and
`SystemService.release` zeroes the budget; that release is the whole feature. The standing
want is left in place, so a mode still wanted converges again from the next tick. Reset
means "try again", not "and stop wanting it" — that is `deactivate`.

Note the two states that are *not* dead ends and need no reset: a mode is only `failed` on
a **prerequisite**, never on its primary, so a mode whose primary service gave up sits in
`activating` and is recovered by an ordinary `deactivate` (the release happens on the way
down). And an *unknown* readback burns no budget at all — that one waits forever instead,
which is why an actuator that cannot answer needs a `confirm`.

`resets` is a third key in `mode_requests.json`, and the **one edge in an otherwise
level-triggered file**: mode name → timestamp. The Gateway writes a new token, Control
fires once per new value and remembers what it acted on in memory. A flag would have to be
cleared, and clearing it would mean two writers on a file that has exactly one. A restart
replays every token against modes that are all `inactive`, where `reset` is a no-op — so
nothing is persisted. `_load_requests` carries `resets` through every other edit, or a
calendar change would drop a reset Control had not read yet.

### Cadence

**The tick is 10 s** (`safety_interval_seconds`), and it is the only clock that decides how
fast the mode graph converges: bringing the wallbox up costs four ticks — declare,
prerequisites satisfied, primary required, plug confirmed — which was four minutes at 60 s and
is forty seconds now. `state.json` is republished every 5 s, so every tick sees fresh
measurements.

**Every agent runs on its own `interval_seconds`**, declared on the agent class (0 = every
tick) and overridable per agent in `control_config.yaml`, where `null` means "the agent's
own" so the default is written down once. The clock lives in `ControlUnit`, not on the agent —
`run` stays a pure function of `(projection, config)`, which is why an agent test needs no
fixtures. **Safety is the exception and is not configurable**: it runs every tick outside the
agent loop, because its `commands` and `inhibit` are applied synchronously.
`control_interval_seconds` now gates only the projection CSV and its printed summary.

Two things this changed that are easy to miss: a service's `max_attempts = 5` counts *ticks*,
so the retry budget is a 50 s window rather than a 5 min one (it only burns on a successful
read that disagrees — an unknown read costs nothing); and the loop is
`sleep(interval - elapsed)`, so an overrun degrades to back-to-back rather than queueing.

**`log_max_entries` and the agent intervals are coupled**, which is why it is 200 and not a
rounder number. The log fills at roughly two entries a tick (the cycle line plus safety), so
200 is ~16 minutes — comfortably past the 300 s planning interval. `GET /control/agents` finds
each agent's last result by scanning that file, so anything under ~60 makes the planners
intermittently read as `last_result: null`. Shortening an agent's interval is free here;
lengthening one past ~8 minutes means raising this too.

## Alerts and tickets

An alert is a rule noticing something wrong and a **ticket** recording it. The engine
(`control/alerts.py`) lives in Control and is called once per cycle after `coordinator.tick`,
in auto, manual and safe mode alike. It is not an agent: `AgentResult` has no alert channel,
agents are skipped in manual, and agents are stateless where the hold logic is not. It gets no
gateway handle and returns nothing, so it cannot actuate. It sits in Control rather than the
5 s poll because it needs the modes and services, and the poll cannot see those without
reading Control's output. An exception in a rule, in the engine call or in the flush is
printed and the tick carries on.

**Hold logic**, per rule, one episode at a time. A reading is *over* or not; `None` (inputs
missing) moves nothing. The ticket opens once readings have been over, uninterrupted, for
`raise_after_seconds` (5), and the buffered snapshots are written with it, so `started_at` is
the first over reading. It clears once readings have been *not over* for
`clear_after_seconds` (120), counted from the first one under; `ended_at` is `last_over_at`.
The 120 s is deliberate: at 60 s a quiet gap of ~110 s split the 2026-11-28 event into two
tickets at some tick phases; at 120 s it is two tickets at every phase (the short 09:45 one
and the main one), which `tools/replay_alerts.py --sweep` shows. All times are the
`state.json` timestamp, not the tick clock, and a state whose timestamp was already evaluated
is skipped. A disabled rule closes its open ticket at once; at startup the newest active
ticket per rule resumes and older or orphaned ones are closed. An active header the rule
cannot render (hand-edited, another schema) is printed and **closed** with a fallback
`CLEARED <id>` message naming why — left active it could never be deleted — and if the
engine cannot start at all Control runs without alerts: Control is where safety and safe
mode live.

**Files**, in `data/alerts/`, **written only by Control** (header `<id>.json` rewritten
atomically on every evaluation, `<id>.jsonl` one snapshot appended per evaluation, `seq.json`,
`notified.json`). The Gateway reads them, writes `alert_acks.json`, and deletes a ticket only
once it is `cleared` — Control never touches a cleared ticket again, so that is not a second
writer. Ticket id `A<YYMMDD>-<n>`; `seq.json` plus a directory scan means deleting the last
ticket never reuses a number Telegram has already shown. A snapshot is `state.json` verbatim
plus a compact control block (control mode, safe mode, mode states, service targets/phases).
~3 KB each, ~2.5 MB for a two-hour event, kept until deleted. **A condition that never
ends is a ticket that never closes and keeps growing** — ~2.6 KB per 10 s, ~22 MB a day, no
cap (decided at triage). An active ticket cannot be deleted (409); disabling the rule, or
raising `max_deviation` above the spread, closes it. A persistent fault — a degrading
connector — is exactly what this rule catches, so watch for it when away. `alerts/` is deliberately not
in `files.py`'s allow-list: the 60 s file sync would re-download non-CSV files in full every
time. The dashboard reads tickets over REST, as headers plus a decimated series. Alerts never
write `control_log.jsonl`, which would push agent results out of the window `/control/agents`
scans.

**Visible** (computed by the Gateway) means `active`, or not yet acked: acking a cleared
ticket hides it from the default list, acking an active one does not. Deleting counts as
having seen it.

**Notification** is a push from Control to the masterbot's `POST /message`
(`alerts.notify`: `masterbot_url`, `to`, `timeout_seconds`, `retry_seconds`), body
`{"message", "to", "id": "<ticket>:<raised|cleared>"}`, header `X-Masterbot-Secret` from
`MASTERBOT_SECRET` in `.env` (never the yaml: `DATA_DIR` is served; a 401 is a failed send). Delivery is at-least-once: an
in-memory outbox rebuilt at startup from the headers minus `notified.json`, at most five sends
per cycle, a failure backs off `retry_seconds` and stops the flush, and the masterbot drops a
repeated `id`. A message that cannot be *rendered* is not a failed send — retrying cannot
help, and it would block every later one — so the flush prints it once, drops it from the
outbox and goes on. The flush also runs on the stale-state path. The raised text is rendered at
send time from the header, so a delayed send shows the *latest* values, not those at the raise.

**A rule** is a class in `control/alert_rules.py` with `name` (== its `AlertsConfig` field ==
`ticket["rule"]`), `title`, `fields` (the state keys the dashboard plots),
`evaluate(ctx, cfg) -> Finding | None` and `message(event, ticket, cfg)`; add it to `RULES`
and give it a config dataclass in `AlertsConfig`. `MpptVoltageDeviation` compares the two
`mppt*/DC_0_voltage` readings (raw terminal values, which is what it wants): over when the
spread **rounded to 1 mV** exceeds `max_deviation` (0.1 V). The rounding is load-bearing:
`26.12 - 26.02` is slightly above 0.1 in floats, so without it a spread of exactly 0.10 V
counts as over; a test pins it.

## Safe mode

`data/safe_mode.json` (`{"active", "since", "source", "reason"}`) is **written only by the
Gateway** (`PUT /control/safe_mode`) and read by Control every tick and by the Gateway on
every actuator write. It has its own file because Control writes `control_config.yaml` (a
deep-merge PUT would carry the flag along) and `mode_requests.json` is rebuilt key by key.
`control/safe_mode.py:read` **fails closed**: a file that exists but cannot be understood, or
whose `active` is not a bool, means active.

In Control it is a coordinator override (`set_safe_mode`), not the inhibit — the safety run
clears the inhibit every cycle. While safe, the coordinator releases every requester and
blocker, resets `failed` modes, **forces every service's target** (`SystemService.force`:
off, except the two chargers while the hysteresis says on), zeroes the retry budget when a
force changes, and **runs even in manual mode**. Safety's `cooling` request is ignored.
Forced services are re-read within `required_max_age_seconds` like a required one, so a plug
switched on by hand is noticed, and an actuator that cannot answer reads `converging`, never
`idle`. The write's command-log source is `<service> ← safe_mode`, with the reason.

**Chargers**: on below `safe_mode.charge_below_soc` (0.15), off again at
`charge_until_soc` (0.25), in between whatever they were. **Unknown or stale SOC means on** —
charging is the recoverable direction. **`battery/voltage` under `battery.warn_min_voltage`
(25.0 V) also means on**, whatever SOC says — `SOC_counted` is path-dependent and can read
high while the battery drains. The floor only switches on. **Once on, the chargers stay on
until `battery/voltage` reaches `safe_mode.charge_until_voltage` (26.0 V)**; only then do the
SOC thresholds release them. That band is the floor's own hysteresis: under PV the terminal
voltage jumps over 25.0 V the moment the chargers start, and with SOC reading ≥ 0.25 they
used to toggle every tick — two `/Mode` writes each time, MPPTs that never settle, and a
battery still heading for the BMS cut-off. `charge_until_voltage` must be above
`warn_min_voltage` (400 at load otherwise, naming both). Unknown voltage changes nothing:
SOC alone decides. The latch is in memory and starts off, so a Control
restart between the thresholds leaves them off until SOC drops below 0.15.

**The Gateway refuses `on: true` with a 409** to every actuator but `mppt150_mode` and
`mppt100_mode` (`SAFE_MODE_EXEMPT`), logged in `commands_*.csv`; `on: false` always passes.
That covers dashboard clicks and the time Control is down: entering safe mode with Control
stopped refuses every `on` at once, and Control applies the rest on its first tick
(`GET /control/safe_mode` shows `control: down`, `applied: null`). The PUT does not switch
anything off itself — an unreachable Tasmota would block it for seconds. A direct command from
safety bypasses the coordinator, but those are all `on=False` today.

**A Power System start skips the Multiplus wake** while safe mode is active
(`discovery.startup_sequence` reads the flag and prints why): that write bypasses the
Gateway, and safe mode means the inverter stays off. Startup still succeeds — the Multiplus
is discovered, its actuator is available, its DC variables stay in the poll map and the
calibration guard passes — but its `DC_0_voltage`/`DC_0_current` read invalid, so each poll
drops them and `battery/voltage` is averaged over the two MPPTs alone until the inverter
next runs (any mode that needs mains, after release) — the readings then return by
themselves, no restart needed.

**Release** clears the *user's* standing modes and bookings (`resets` kept) and writes the
inactive flag *after*, so Control never sees "released" beside the old intent. The planning
agents are not cleared: in auto they resume and act again (the `ac_solar` scheduler switches
the Deye back on inside its booking), and the chargers return to `default_on`. Re-entering or
re-releasing is a no-op.

`GET /control/safe_mode` adds `control` (health judgement), `applied` (Control's
`modes_status.json["safe_mode"]` agrees with the flag), `chargers_on` and `converged` (every
service idle or satisfied at its forced target; null without the status files). `safe_mode`
is also in `GET /control/modes`.

## Things that will bite you

- **`mppt100_load` is asymmetric, and the two sides are unrelated value spaces.** Write is
  VE.Direct register `0xEDAB`, which takes `0/1/4/5` and where **on is `4`**. Read is D-Bus
  `/Load/State`, which only ever answers `0` or `1` and where **on is `1`**. The bus is *not*
  the register read back — nothing on it represents the register's `4` or `5`. Reading the
  register's numbers off the bus is what jammed the fan on the device: `/Load/State == 1` was
  labelled "off", so a fan that had come up read as still off, mismatched every tick, and
  burned its retry budget. The registry models `write` and `read` separately for this reason.
- **The fan's read declares a `confirm`, and both halves must hold.** `/Load/State == 1` says
  the output is switched on, not that anything is turning, so it is confirmed against
  `/Load/I >= 0.1 A` — the current actually flowing, which is what the predecessor verified
  this step on (`wallbox_on.py`, and where `max_attempts=5` comes from). **0.1 A is exactly
  what the fans draw**, so the comparison is `>=` and the threshold sits on the boundary; it
  is a calibration knob on `VictronSolarMPPTWithDCLoad`, measured, not guessed. A `confirm`
  makes a read *total*: `on` is null only when the bus is unreadable.
- **`on: null` is a real answer**, not `false`, for any read without a `confirm`. The service
  waits rather than driving blind — but note it waits *forever*: unknown burns no retry budget
  and has no timeout, so an actuator whose state cannot answer the question needs a `confirm`
  rather than a shrug. Collapsing null to `false` instead flaps the actuator every tick.
- **A POST never reads back.** It reports what it wrote. Convergence takes two ticks on
  purpose; confirming in the same breath would trust a value the device may not have applied.
- **A GET answers from what the Gateway last read**, and it caches the *reading*, never the
  value a POST wrote — that distinction is what still catches a write the device ignored.
  Nothing expires on its own (`CACHE_MAX_AGE = None` in `gateway/actuators.py`): a periodic
  re-read costs three seconds of blocking per unreachable Tasmota, times two URLs, on a ten
  second tick, which is exactly what the cache is for. **Two things go back to the hardware** —
  a POST to that actuator (it drops the entry, which is why convergence still verifies), and
  `?max_age=<seconds>`. A **failure is remembered like any other answer**, or an unreachable
  plug is retried every tick and nothing is saved. Control passes `max_age` from one place,
  `ActuatorService.read_actual_on`, and only for a service something *requires*: at most
  `services.required_max_age_seconds` (300) old, and `0` when that came back *unknown* —
  nothing else would refresh it, since a service never drives blind. Without the 300 s cap
  a plug switched off behind the Gateway's back (its button, a Tasmota timer, a reboot)
  read "on" from memory until the next write — the wallbox sat dead for 57 min that way on
  2026-11-24. An actuator nobody requires is still never re-read, so the cost of an
  unreachable plug stays off the tick. A cached body carries `cached: true` and
  `age_seconds`.
- **`hardware = None` means "real component, nothing on the bus reports it"** (the battery,
  for one). Anything iterating `psystem.values()` and touching the bus must skip those.
- **Victron reports "invalid" as an empty array**, not an error and not `None`. Reads that
  matter type-check; `read_number()` returns `None` for that case.
- **`kalman.py` uses `np.matrix` deliberately.** Converting to `ndarray` silently changes `*`
  from matrix-multiply to element-wise. Only port it if numpy actually removes the subclass,
  and then audit every `*` into an explicit `@` with the SOC output diffed before and after.
  The EKF is fed **discharge-positive** current (`discharge_positive = -current` at the call
  site); the coulomb counter takes charge-positive. Pinned by a test, because nothing about
  the output looks wrong when it regresses.
- **`ECOPS_API_KEY` must be set** or the Gateway 503s everything — fail-closed, on purpose.
  Control's `GatewayClient` reads the same variable, so an unset key makes every command fail
  and every readback come back unknown. `ECOWHEN_DATA_API_KEY` is a *different* key, for the
  solar forecast; without it the forecast agents just report "inactive".
- **The forecast provider times its *attempts*, not its results.** A success is held for
  `cache_minutes` (60), a failure for `retry_minutes` (5). Without the second clock a failed
  fetch was retried every cycle — three `requests.get` at `timeout=10`, which on a 10 s loop
  means the control loop does nothing else for as long as computepi is down. The cost is that
  a forecast that comes back is picked up up to 5 minutes late.
- **There must be no `.python-version` file.** `uv sync` silently rebuilds `.venv` on the
  interpreter it names, losing `--system-site-packages` and with it `gi`. `install.sh` asserts
  this after syncing. `requires-python = ">=3.12"` is the real constraint.
- **`pydbus` is an optional `device` extra**, not a hard dependency, so the suite installs
  off-device. `uv sync --extra device` on the box; every `uv run` in `start.sh` passes it too.
- **A component on the bus that feeds the battery voltage but has no calibration raises at
  startup**, naming the component. That is correct — a wrong battery voltage feeds the Kalman
  filter and the SOC drifts plausibly. Measure the cable; do not guess a number.

## REST (Gateway, port 5101)

```
GET  /health                         every process's status — no key, always 200
GET  /actuators/                     list
GET  /actuators/<name>               {"value": .., "on": true|false|null}; from memory
                                     unless ?max_age=<s> — see "Things that will bite you"
POST /actuators/<name>               {"on": bool}; 409 for on:true in safe mode (chargers exempt)
GET  /control/modes | /services | /schedule | /modes/requests | /config | /log | /agents
GET  /control/alerts?state=open|all  tickets + ack state + counts + safe_mode.active (no snapshots)
GET  /control/alerts/<id>            ?fields=&max_points=200 — header + decimated series
POST /control/alerts/<id>/ack        {"by"?} idempotent: the first ack wins
DELETE /control/alerts/<id>          cleared tickets only; 409 while active
GET  /control/safe_mode              the flag + control / applied / chargers_on / converged
PUT  /control/safe_mode              {"active": bool, "reason"?, "source"?}
GET  /control/control_mode           {"control_mode": "auto"|"manual"}
PUT  /control/control_mode           the same, one key — the dashboard's switch
POST /control/modes/<name>/activate  {} = standing want; {"from","until"} = a booking
POST /control/modes/<name>/deactivate  drops the standing want AND every booking for it
POST /control/modes/<name>/reset     clears `failed`; the standing want is left alone
DELETE /control/modes/bookings/<id>  cancel one booking
PUT  /control/config                 deep-merge into control_config.yaml
GET  /files/runtime/… | /files/data/…
```

`/control/agents` is each agent with its `enabled` flag, the last thing it said, its `config`
(that agent's slice of the file) and its `schema`, and the agent list comes from
`ControlConfig.agents`' own fields — adding an agent there is the only edit needed. It finds
"the last thing it said" by scanning `control_log.jsonl` backwards, so **`log_max_entries` has
to cover the slowest agent's interval** or a planner reads as `last_result: null` — see below.

`schema` is what a settings form needs and `asdict` drops: per field its declared **type**,
dataclass **default**, **unit**, **help** and whether it is **editable**. It is read off
`dataclasses.fields`, so a knob added to an agent config appears in the dashboard's gear panel
with no second edit. Those come from `knob(default, unit, help, editable=True)` in
`control/config.py` — a thin `field(metadata=…)` wrapper; a field declared plainly still
appears, just bare and **not editable**, because opting a knob into a browser form should be
deliberate. `editable=False` marks what describes the installation rather than how to run it
(`inverter_efficiency`, `interval_seconds`): the dashboard shows it greyed
and never writes it, while `PUT /control/config` still accepts it — the right friction for a
number that changes when the hardware does. The type is published because the
*value* has none when it is null, which `interval_seconds` always is until somebody overrules
the agent. Edits go back through `PUT /control/config`, which validates the whole tree — there
is no per-agent write endpoint and no second validator.

### Health

**Every process writes `health_<name>.json` into RUNTIME_DIR at the end of each loop
iteration; `GET /health` judges them.** The split is the point: a writer only records what
already happened (stamp, its own interval, and the last cycle's error if there was one) and
never claims to be healthy, because a hung process would keep claiming it. Liveness is
*age*, and age is the reader's call. Four statuses, and a boolean "is it up" cannot tell
them apart: `down` (no file — never started, or restarted since boot), `stale` (older than
3 intervals or 30 s, whichever is longer: the loop stopped turning), `error` (turning, but
the last cycle raised — `detail` says what), `ok`.

The **Gateway has no file**: answering the request is its heartbeat, and a client that gets
no answer has learnt the same thing. `/health` is unauthenticated — it is the fallback when
nothing else answers — and always 200, because `status: degraded` in the body is the answer
a dashboard renders, not an exception it has to catch. Ephemeral on purpose: a heartbeat
surviving a reboot would describe the previous boot. `health.py` owns both sides, so a UI
can also read the raw files through `/files/runtime/health_control.json`.

**Two file endpoints, and the split matters to consumers:** `runtime` serves the contracts
(`state.json`, `system_configuration.yaml`, the status files), `data` serves the durable time
series and user intent. A client that wants both — the dashboard does — must sync both.
Subdirectory patterns are listed explicitly in `files.py`'s allow-list (`aggregations/*.csv`
for `daily.csv`) because `list_files` uses `Path.glob`, which does not recurse: a bare `*.csv`
would serve a file on request but never list it, and a client syncing from the listing would
never learn it exists.

A status file Control has not written yet answers **503 naming Control**, never 404. Same for
the registry before the Power System's first publish.

Booking timestamps are ISO 8601; a naive one is taken as the configured local zone, because
that is the clock the user meant. Bad intervals are refused at the boundary (`until` before
`from`, `until` already past, anything that is not a parseable string). Ended bookings are
pruned from `mode_requests.json` whenever the Gateway next writes it — never by Control, which
would break the single-producer rule on that file.

## Working here

```bash
uv run python -m pytest tests/     # 308 tests, green. Keep it that way.
uv run ecops-power-system --once   # single poll; --no-startup-sequence to never write the bus
uv run ecops-control --dry-run     # run every agent, command nothing
uv run ecops-logger --once
```

Never bare `python`. Off-device, the bus is injectable — every D-Bus entry point takes a
`bus`, and `conftest.py`'s `FakeBus` reads *and* writes, so actuation is testable without
hardware. `mock_dbus_service.py` is for on-device integration only.

Build shared test objects through the `conftest.py` factories. The predecessor's suite went
75-red because 46 tests each constructed `CurrentState` inline, and a load-bearing safety bug
sat behind the noise with a failing test nobody read.

## Deployment

`deploy/config.sh` holds the settings; `deploy/README.md` the procedure.
`deploy/start.sh` brings the four processes up in tmux; `--no-control` leaves Control out,
which is the only way to poke an actuator by hand without the coordinator undoing it.
`deploy/doctor.sh` is for venv/`gi` problems.

The predecessor is stopped and must stay stopped — two writers on one actuator is the one
genuinely dangerous failure mode here. The parallel-mode interlock (`ECOPS_PARALLEL`,
`--read-only`, forced `--no-startup-sequence`) is gone from the deploy scripts now that
nothing runs beside this; the process flags themselves remain for manual use.

**Status:** cut over. All four processes run on the device with full control;
the predecessor is stopped. `GET /control/modes`, `/control/services`
and `/control/schedule` say what it thinks it is doing, and `data/control_log.jsonl` says why.
Revert = kill the `ecops` tmux session, restart the old `control_runner.py`.

## Open

- **`R1` is ~4x too large.** The dominant remaining model error. Calibration, not refactoring
  — score a fit with `tools/replay.py`. Worth doing before Control leans on the projection.
- **Capacity is configured at 310 Ah; the recorded data measures ~288 Ah.**
- **`SOC_counted` is path-dependent** and will never match another independently-started
  system. Compare `SOC_Kf`, or compare at a rest anchor.
- **Control switches the Multiplus off when no mode wants it** — confirmed as the wanted
  behaviour for this installation, so `services.multiplus_ac_default_on` stays `false`. It is
  still the one setting that changes what an otherwise idle system does, which is why it is a
  knob rather than a literal in `actuation.py`.
- **The mode graph has never converged against real hardware latency.** Services retry five
  times, then sit in `failed` until someone calls `POST /control/modes/<name>/reset`.
- **The startup sequence has only run against the fake bus.** The 5 s / 10 s waits are a guess;
  they are class attributes on `VictronMultiplusII`, tunable without touching logic.
- **`ecops-control --dry-run` crashes.** `_dry_run` calls every agent as
  `run(projection, config)` (`control_main.py`), but the planners take
  `run(state, projection, config)`.
- **`reload_config` does not refresh `mppt_charger_default_on`**: it updates the Multiplus and
  fan services only, so that knob needs a Control restart.
- **Activating a mode or booking during safe mode returns 200 and does nothing.** At
  release it is wiped without a word, and the dashboard gives no hint. Return a `note`, or
  refuse with 409 (alert-system review R-16, deferred 2026-11-29).
- **There is no process supervision.** `start.sh` opens four tmux windows and holds a crashed
  pane open so the traceback is readable — nothing restarts. Start ordering is a `sleep 3`,
  which is politeness rather than a dependency: the Gateway and Control both recover on their
  own if they start first. Real units are still to be written.
