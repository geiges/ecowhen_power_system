"""Process heartbeats: every process states facts, one place does the judging.

A process writes `health_<name>.json` into RUNTIME_DIR at the end of every loop
iteration: when it last completed a cycle, how often it means to, and what went
wrong if anything. It deliberately does **not** publish "I am healthy" — a hung
process would happily keep saying so. Liveness is age, and age can only be judged
by whoever is asking, which is the Gateway (`GET /health`, unauthenticated, the one
endpoint a UI can reach when everything else is broken).

That split is the whole design:

* the writer never lies, because it only records what already happened;
* the reader needs no clock agreement, only the same wall clock the stamps carry;
* a process that dies stops writing, and stops writing is exactly what "down" means.

The Gateway does not have a file here. It answers the request, so answering *is*
its heartbeat, and a UI that cannot reach `/health` at all has learnt the same
thing a stale file would have told it.

Ephemeral on purpose: a heartbeat that survived a reboot would describe the
previous boot. RUNTIME_DIR is tmpfs, so a missing file after a restart correctly
reads as "has not run yet".
"""
import json
from datetime import datetime

from . import paths

# The processes with a file. `gateway` is not one of them — see the module docstring.
PROCESSES = ("power_system", "control", "logger")

# How many missed cycles before a heartbeat reads as stale. Three, because one
# missed cycle is a slow HTTP call and two is a busy box; three in a row is not.
STALE_CYCLES = 3

# ...but never call a process stale sooner than this, or a fast loop (the Logger's
# 5 s) goes red on a single hiccup. ponytail: one grace for every process; give a
# process its own only when one of them actually needs a different one.
STALE_FLOOR_SECONDS = 30.0


def path_for(process: str):
    # RUNTIME_DIR is read per call, not at import: the tests reload `paths`.
    return paths.RUNTIME_DIR / f"health_{process}.json"


def beat(process: str, interval_seconds: float, t_now: datetime,
         ok: bool = True, detail: str = "") -> None:
    """Record one completed cycle. Never raises — it must not kill the loop it watches."""
    payload = {
        "process": process,
        "timestamp": t_now.isoformat(),
        "interval_seconds": interval_seconds,
        "ok": ok,
        "detail": detail,
    }
    path = path_for(process)
    try:
        tmp = path.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump(payload, f)
        tmp.replace(path)          # atomic: a reader never sees half a heartbeat
    except OSError as exc:
        print(f"[{process}] could not write {path}: {exc}")


def read(process: str, t_now: datetime) -> dict:
    """One process's health, judged against now.

    status is one of:
      down   — no heartbeat at all: never started, or restarted since boot
      stale  — the loop stopped turning (hung, killed, or blocked on something)
      error  — the loop is turning but the last cycle raised; `detail` says what
      ok     — turning, and the last cycle finished
    """
    try:
        with open(path_for(process)) as f:
            beat_data = json.load(f)
        stamp = datetime.fromisoformat(beat_data["timestamp"])
        interval = float(beat_data["interval_seconds"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {"status": "down", "age_seconds": None, "interval_seconds": None,
                "detail": f"no usable heartbeat ({exc})"}

    age = (t_now - stamp).total_seconds()
    limit = max(STALE_CYCLES * interval, STALE_FLOOR_SECONDS)
    if age > limit:
        status, detail = "stale", (f"last cycle {age:.0f}s ago, expected one every "
                                   f"{interval:.0f}s")
    elif not beat_data.get("ok", True):
        status, detail = "error", beat_data.get("detail", "")
    else:
        status, detail = "ok", beat_data.get("detail", "")

    return {"status": status, "age_seconds": round(age, 1),
            "interval_seconds": interval, "detail": detail}


def snapshot(t_now: datetime = None) -> dict:
    """Every process at once, plus one top-level word for a UI's single dot.

    `degraded` rather than a 5xx: the body is the answer, and a UI polling this
    wants to render three green dots and one red one, not an exception.
    """
    t_now = t_now or datetime.now().astimezone()
    processes = {name: read(name, t_now) for name in PROCESSES}
    return {
        "status": ("ok" if all(p["status"] == "ok" for p in processes.values())
                   else "degraded"),
        "timestamp": t_now.isoformat(),
        "processes": processes,
    }
