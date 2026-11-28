"""The alert rules. A rule is one class here, one entry in `RULES` and one config
dataclass in `AlertsConfig` whose field name is the rule's `name`.

The interface is duck-typed: `name`, `title`, `fields` (the state keys the
dashboard plots) and two methods —

    evaluate(ctx, cfg) -> Finding | None    None = an input is missing, nothing moves
    message(event, ticket, cfg) -> {"title", "text"}   event "raised"|"active"|"cleared"

A rule judges one reading; holding, raising and clearing is `AlertEngine`'s job.
A rule may keep its own history on `self`. Texts are plain (no parse_mode).
"""
import math
from datetime import datetime

from .alerts import Finding
from .config import TZ


def _num(value):
    if isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _hms(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(TZ).strftime("%H:%M:%S")


def _duration(start_iso: str, end_iso: str) -> str:
    minutes = int((datetime.fromisoformat(end_iso) -
                   datetime.fromisoformat(start_iso)).total_seconds() // 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def _f(x, fmt) -> str:
    return "?" if x is None else format(x, fmt)


class MpptVoltageDeviation:
    """The two MPPTs measure the same battery; a spread between them is a cable,
    a connector or a meter going bad."""
    name = "mppt_voltage_deviation"
    title = "MPPT voltage deviation"
    fields = ("mppt150/DC_0_voltage", "mppt100/DC_0_voltage",
              "mppt150/DC_0_current", "mppt100/DC_0_current")

    def evaluate(self, ctx, cfg):
        v150, v100, i150, i100 = (_num(ctx.raw.get(k)) for k in self.fields)
        if v150 is None or v100 is None:
            return None
        # Rounded to 1 mV, and that is load-bearing: 26.12 - 26.02 is a hair above
        # 0.1 in IEEE floats, and "at or below max_deviation" must mean 0.10 V is under.
        spread = round(abs(v150 - v100), 3)
        return Finding(over=spread > cfg.max_deviation,
                       values={"v150": v150, "v100": v100, "spread": spread,
                               "i150": i150, "i100": i100})

    def message(self, event, ticket, cfg) -> dict:
        v = ticket["values"]
        tid = ticket["id"]
        if event == "cleared":
            title = f"CLEARED {tid} {self.title}"
            text = (f"{title}\n"
                    f"{_hms(ticket['started_at'])}–{_hms(ticket['ended_at'])} "
                    f"({_duration(ticket['started_at'], ticket['ended_at'])}), "
                    f"last spread {_f(v.get('spread'), '.2f')} V")
            return {"title": title, "text": text}
        until = ticket["raised_at"] if event == "raised" else ticket["updated_at"]
        title = f"ALERT {tid} {self.title}"
        limit = f" (limit {cfg.max_deviation:.2f} V)" if cfg is not None else ""
        text = (f"{title}\n"
                f"MPPT150 {_f(v.get('v150'), '.2f')} V / MPPT100 {_f(v.get('v100'), '.2f')} V, "
                f"spread {_f(v.get('spread'), '.2f')} V{limit}\n"
                f"Currents {_f(v.get('i150'), '.1f')} A / {_f(v.get('i100'), '.1f')} A\n"
                f"Since {_hms(ticket['started_at'])} "
                f"({_duration(ticket['started_at'], until)})")
        return {"title": title, "text": text}


RULES = [MpptVoltageDeviation()]
