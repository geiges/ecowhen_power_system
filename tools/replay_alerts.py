"""Replay a recorded log_*.csv through the real AlertEngine and list the tickets.

    uv run python tools/replay_alerts.py data/log_26-11-28.csv [--phase P | --sweep]
                                         [--every-row] [--config data/control_config.yaml]

Reproduces Control's evaluation: a tick every 10 s at `first_row + P + 10·k`, each
taking the latest row at or before it (a row already evaluated is skipped by the
engine's unchanged-timestamp rule). `--every-row` evaluates every row instead.
The real `AlertEngine` and `RULES` run against a temporary alerts dir with notify
disabled — `post` raises if it is ever called. A tool run, not a CI test: `data/`
is gitignored.
"""
import argparse
import csv
import pathlib
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from ecowhen_power_system.control.alert_rules import RULES
from ecowhen_power_system.control.alerts import AlertEngine
from ecowhen_power_system.control.config import TZ, ControlConfig

TICK_SECONDS = 10


def load_rows(path):
    """[(t, raw)], t localised from the filename's date (log_YY-MM-DD.csv)."""
    day = datetime.strptime(pathlib.Path(path).stem[-8:], "%y-%m-%d").date()
    rows = []
    with open(path) as f:
        for row in csv.DictReader(f):
            t = TZ.localize(datetime.combine(
                day, datetime.strptime(row.pop("time"), "%H:%M:%S").time()))
            raw = {}
            for k, v in row.items():
                try:
                    raw[k] = float(v)
                except (TypeError, ValueError):
                    raw[k] = v if v != "" else None
            raw["timestamp"] = t.isoformat()
            rows.append((t, raw))
    return rows


def _no_post(*a, **kw):
    raise AssertionError("replay must never notify")


def replay(rows, alerts_cfg, phase=0, every_row=False):
    alerts_cfg.notify.enabled = False
    with tempfile.TemporaryDirectory() as d:
        engine = AlertEngine(RULES, d, post=_no_post)
        if every_row:
            for t, raw in rows:
                engine.evaluate(t, raw, {}, alerts_cfg)
                engine.flush(t, alerts_cfg.notify)
        else:
            tick, i, end = rows[0][0] + timedelta(seconds=phase), 0, rows[-1][0]
            while tick <= end + timedelta(seconds=TICK_SECONDS):
                while i + 1 < len(rows) and rows[i + 1][0] <= tick:
                    i += 1
                if rows[i][0] <= tick:
                    t, raw = rows[i]
                    engine.evaluate(t, raw, {}, alerts_cfg)
                engine.flush(tick, alerts_cfg.notify)
                tick += timedelta(seconds=TICK_SECONDS)
        return sorted((h for h in engine._headers()), key=lambda h: h["started_at"])


def _hms(iso):
    return datetime.fromisoformat(iso).strftime("%H:%M:%S") if iso else "ongoing"


def print_tickets(label, tickets):
    print(f"{label}: {len(tickets)} ticket(s)")
    for h in tickets:
        print(f"  {h['id']:<12} {_hms(h['started_at'])}–{_hms(h['ended_at'])}  "
              f"{h['snapshot_count']:>4} snapshots  {h['status']}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("csv")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--phase", type=int, default=0, help="tick phase in seconds, 0..9")
    g.add_argument("--sweep", action="store_true", help="all ten phases")
    p.add_argument("--every-row", action="store_true", help="evaluate every CSV row")
    p.add_argument("--config", help="control_config.yaml to take the alert knobs from")
    args = p.parse_args(argv)

    def alerts_cfg():
        cfg = ControlConfig.load(args.config) if args.config else ControlConfig()
        return cfg.alerts

    rows = load_rows(args.csv)
    c = alerts_cfg().mppt_voltage_deviation
    print(f"{args.csv}: {len(rows)} rows; max_deviation {c.max_deviation} V, "
          f"raise_after {c.raise_after_seconds} s, clear_after {c.clear_after_seconds} s")
    if args.every_row:
        print_tickets("every row", replay(rows, alerts_cfg(), every_row=True))
    for phase in (range(TICK_SECONDS) if args.sweep else [args.phase]):
        print_tickets(f"phase {phase}", replay(rows, alerts_cfg(), phase=phase))
    return 0


if __name__ == "__main__":
    sys.exit(main())
