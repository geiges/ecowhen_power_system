"""Safe mode: everything off, the chargers only while the battery needs them.

The flag is `safe_mode.json`, written only by the Gateway. Control reads it every
tick (`ControlUnit._apply_safe_mode`) and turns it into a coordinator override —
`Coordinator.set_safe_mode` — that outranks manual mode, the mode graph, failed
modes holding services and burnt retry budgets. The Gateway reads it on every
actuator write and refuses `on` to everything but the chargers.

The knobs are in `control_config.yaml` (`SafeModeConfig`); the flag is not, because
Control writes that file and a deep-merge PUT would carry the flag along.
"""
import json

UNREADABLE = "safe_mode.json unreadable"


def read(path):
    """The reason when safe mode is active, else None.

    Fail closed: a file that exists but cannot be understood means *active*. The
    only way to be out of safe mode is a file that says so, or no file at all.
    """
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return UNREADABLE
    if not isinstance(data, dict) or not isinstance(data.get("active"), bool):
        return UNREADABLE
    if not data["active"]:
        return None
    return f"{data.get('source') or 'unknown'}: {data.get('reason') or ''}"


def chargers_on(prev: bool, soc, cfg, voltage=None, min_voltage=None) -> bool:
    """The chargers' hysteresis while safe: on below `charge_below_soc`, off again
    at `charge_until_soc`, otherwise whatever they were.

    Unknown SOC means on. Charging is the recoverable direction — the MPPT's own
    algorithm and the BMS bound it — and a battery drained flat with the chargers
    forced off is not.

    `voltage` below `min_voltage` (the battery's `warn_min_voltage`) also means on,
    whatever the SOC says: `SOC_counted` is path-dependent and can read high while
    the battery drains. It only switches on.

    Once on, the chargers stay on until `voltage` reaches `cfg.charge_until_voltage`;
    only then do the SOC thresholds release them. Without that the floor has no
    hysteresis of its own: under PV the terminal voltage jumps over the floor the
    moment the chargers start, and with SOC reading high they toggle every tick.
    Unknown voltage changes nothing.
    """
    if soc is None or soc < cfg.charge_below_soc:
        return True
    if voltage is not None and min_voltage is not None and voltage < min_voltage:
        return True
    if prev and voltage is not None and voltage < cfg.charge_until_voltage:
        return True
    if soc >= cfg.charge_until_soc:
        return False
    return prev
