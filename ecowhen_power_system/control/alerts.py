"""Alert tickets: the hold logic, the files, and the push to the masterbot.

`AlertEngine.evaluate` runs once per Control cycle, after `Coordinator.tick`, in
every control mode. It never actuates — it holds no gateway handle and returns
nothing. A rule (`alert_rules.py`) only says whether one reading is over; whether
that is a ticket is decided here, once, for every rule:

* a ticket **opens** after `raise_after_seconds` of uninterrupted over readings,
  and its first snapshot is the first over reading of that run (they are
  buffered until the raise);
* it **clears** once the readings have stayed at or below the threshold for
  `clear_after_seconds`, counted from the first reading under; `ended_at` is the
  last over reading, not the clearing one;
* a `None` finding (an input missing) moves no clock and writes nothing;
* one episode per rule at a time.

Files, all under `alerts_dir` and all written by Control only:

    <id>.json      header, rewritten atomically on every evaluation while active
    <id>.jsonl     one snapshot per evaluation, appended
    seq.json       the last ticket number issued per day, so a deleted ticket's
                   number is never reused (Telegram has already shown it)
    notified.json  which "<id>:raised|cleared" messages the masterbot accepted

The Gateway reads the headers and snapshots and deletes *cleared* tickets; Control
never writes a cleared ticket again, so that is not a second writer. All times come
from the `state.json` timestamp, not the tick clock, which is what makes
`tools/replay_alerts.py` deterministic.

Delivery is at-least-once: the outbox is rebuilt at startup from the headers minus
`notified.json`, and a crash between a send and its record resends the same `id`,
which the masterbot drops. Nothing here writes `control_log.jsonl` — that would push
agent results out of the window `GET /control/agents` scans.
"""
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import requests

from .config import TZ, AlertsConfig
from .coordinator import Coordinator

ID_RE = re.compile(r"^A\d{6}-\d+$")
MAX_SENDS_PER_FLUSH = 5


@dataclass
class AlertContext:
    """What a rule sees. Grows by adding fields; rules read what they need."""
    t: datetime       # the state.json timestamp
    raw: dict         # state.json verbatim
    control: dict     # the compact control block a snapshot carries


@dataclass
class Finding:
    over: bool
    values: dict      # JSON-serialisable


def ticket_paths(alerts_dir, ticket_id: str) -> tuple:
    """`(<id>.json, <id>.jsonl)`. Refuses anything that is not a ticket id, so an id
    from a URL can never name a path outside `alerts_dir`."""
    if not ID_RE.fullmatch(ticket_id):
        raise ValueError(f"not a ticket id: {ticket_id!r}")
    d = Path(alerts_dir)
    return d / f"{ticket_id}.json", d / f"{ticket_id}.jsonl"


def read_header(alerts_dir, ticket_id: str):
    """The header as a dict, or None if it is missing, malformed or the id is bad."""
    try:
        with open(ticket_paths(alerts_dir, ticket_id)[0]) as f:
            header = json.load(f)
    except (OSError, ValueError):
        return None
    return header if isinstance(header, dict) and header.get("id") == ticket_id else None


def _iso(t: datetime) -> str:
    return t.isoformat()


def _parse(s):
    return datetime.fromisoformat(s) if s else None


@dataclass
class _Episode:
    """One rule's hold state. `ticket` is the open header, or None.

    `last_over` is only the raise's: once a ticket is open, `last_over_at` in the
    header is the one clock, which is why a resumed ticket needs nothing else."""
    ticket: dict = None
    first_over: datetime = None
    last_over: datetime = None
    first_under: datetime = None
    buffer: list = field(default_factory=list)


class AlertEngine:
    def __init__(self, rules, alerts_dir, post=requests.post):
        self.rules = {r.name: r for r in rules}
        self.dir = Path(alerts_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._post = post
        self._episodes = {name: _Episode() for name in self.rules}
        self._last_t = None
        # Rule knobs, for rendering a message at send time. The last ones evaluate()
        # saw; the defaults until then (a restart that only ever sees a stale state).
        self._cfg = AlertsConfig()
        self._last_failure = None
        self._notified = {}
        self._outbox = []
        self._startup()

    # --- startup ------------------------------------------------------------

    def _headers(self) -> list:
        headers = []
        for p in self.dir.glob("A*.json"):
            h = read_header(self.dir, p.stem) if ID_RE.fullmatch(p.stem) else None
            if h is not None:
                headers.append(h)
        return headers

    def _startup(self) -> None:
        headers = self._headers()

        # Resume the newest active ticket per rule; clear the rest at once. A header
        # the rule cannot render is closed with a fallback message, never fatal:
        # Control must start, and left active it could never be deleted.
        active = sorted((h for h in headers if h.get("status") == "active"),
                        key=lambda h: str(h.get("started_at") or ""), reverse=True)
        for h in active:
            try:
                ep = self._episodes.get(h.get("rule"))
                if ep is not None and ep.ticket is None:
                    # Render once now, so a header the rule cannot read fails here
                    # instead of on every evaluation from now on.
                    rule = self.rules[h["rule"]]
                    rule.message("active", h, getattr(self._cfg, rule.name))
                    ep.ticket = h
                    continue
                why = ("superseded by a newer ticket" if ep is not None
                       else "rule no longer exists")
                self._close(h, _parse(h.get("updated_at")), why)
            except Exception as exc:
                print(f"[alerts] closing unreadable ticket {h['id']}: {exc!r}")
                try:
                    self._close(h, None, f"unreadable: {exc!r}")
                except Exception as exc2:
                    print(f"[alerts] skipping unreadable ticket {h['id']}: {exc2!r}")

        # The outbox: every header's raised, and cleared if cleared, minus what the
        # masterbot already accepted. notified.json is pruned to existing tickets.
        try:
            notified = json.loads((self.dir / "notified.json").read_text())
            notified = notified if isinstance(notified, dict) else {}
        except (OSError, ValueError):
            notified = {}
        ids = {h["id"] for h in headers}
        self._notified = {k: v for k, v in notified.items() if k.rsplit(":", 1)[0] in ids}
        if self._notified != notified:
            self._write_notified()

        pending = []
        for h in headers:
            pending.append((str(h.get("raised_at") or ""), f"{h['id']}:raised"))
            if h.get("status") == "cleared":
                pending.append((str(h.get("cleared_at") or ""), f"{h['id']}:cleared"))
        self._outbox = [k for _, k in sorted(pending) if k not in self._notified]

    # --- evaluation -----------------------------------------------------------

    def evaluate(self, t: datetime, raw: dict, control: dict, alerts_cfg) -> None:
        if t == self._last_t:
            return          # the same state.json as last time: nothing new happened
        self._last_t = t
        self._cfg = alerts_cfg
        ctx = AlertContext(t=t, raw=raw, control=control)
        for name, rule in self.rules.items():
            try:
                self._step(rule, getattr(alerts_cfg, name), ctx)
            except Exception as exc:
                print(f"[alerts] rule {name} failed: {exc}")

    def _step(self, rule, cfg, ctx) -> None:
        ep = self._episodes[rule.name]
        t = ctx.t
        if not cfg.enabled:
            if ep.ticket is not None:
                self._close(ep.ticket, t, "rule disabled")
            self._episodes[rule.name] = _Episode()
            return

        finding = rule.evaluate(ctx, cfg)
        if finding is None:
            return
        snap = {"t": _iso(t), "over": bool(finding.over), "values": finding.values,
                "state": ctx.raw, "control": ctx.control}

        if ep.ticket is None:
            if not finding.over:
                # The raise needs an uninterrupted run.
                ep.first_over, ep.buffer = None, []
                return
            if ep.first_over is None:
                ep.first_over, ep.buffer = t, []
            ep.buffer.append(snap)
            ep.last_over = t
            if (t - ep.first_over).total_seconds() >= cfg.raise_after_seconds:
                self._open(rule, cfg, ep, t, finding)
            return

        h = ep.ticket
        self._append(h["id"], [snap])
        h["snapshot_count"] += 1
        h["values"] = finding.values
        h["updated_at"] = _iso(t)
        if finding.over:
            ep.first_under = None
            h["last_over_at"] = _iso(t)
        else:
            ep.first_under = ep.first_under or t
            if (t - ep.first_under).total_seconds() >= cfg.clear_after_seconds:
                h["status"] = "cleared"
                h["cleared_at"] = _iso(t)
                h["ended_at"] = h["last_over_at"]
                h["message"] = rule.message("cleared", h, cfg)
                self._write_header(h)
                self._outbox.append(f"{h['id']}:cleared")
                self._episodes[rule.name] = _Episode()
                return
        h["message"] = rule.message("active", h, cfg)
        self._write_header(h)

    def _open(self, rule, cfg, ep, t, finding) -> None:
        ticket_id = self._next_id(ep.first_over)
        h = {"id": ticket_id, "rule": rule.name, "title": rule.title,
             "status": "active",
             "started_at": _iso(ep.first_over), "raised_at": _iso(t),
             "last_over_at": _iso(ep.last_over),
             "cleared_at": None, "ended_at": None, "updated_at": _iso(t),
             "snapshot_count": len(ep.buffer), "fields": list(rule.fields),
             "values": finding.values}
        h["message"] = rule.message("active", h, cfg)
        # Snapshots before the header, so a header never counts lines that are not
        # there yet. seq.json was written in _next_id, before either.
        self._append(ticket_id, ep.buffer)
        self._write_header(h)
        ep.ticket, ep.buffer, ep.first_over, ep.first_under = h, [], None, None
        self._outbox.append(f"{ticket_id}:raised")

    def _close(self, h, t, why: str) -> None:
        """Clear a ticket without a clearing reading: rule disabled, superseded, gone."""
        h["status"] = "cleared"
        h["cleared_at"] = _iso(t) if t else h.get("updated_at")
        h["ended_at"] = h.get("last_over_at")
        rule = self.rules.get(h.get("rule"))
        try:
            msg = rule.message("cleared", h, getattr(self._cfg, rule.name))
        except Exception:       # no rule, or a header it cannot render
            msg = {"title": f"CLEARED {h['id']}",
                   "text": f"CLEARED {h['id']} {h.get('title', '')}"}
        msg["text"] = f"{msg['text']}\n({why})"
        h["message"] = msg
        self._write_header(h)
        self._outbox.append(f"{h['id']}:cleared")

    # --- files ----------------------------------------------------------------

    def _next_id(self, started_at: datetime) -> str:
        day = started_at.astimezone(TZ).strftime("%y%m%d")
        seq_path = self.dir / "seq.json"
        try:
            seq = json.loads(seq_path.read_text())
            n = seq["n"] if seq.get("day") == day else 0
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            n = 0
        # A lost seq.json must not reuse a number either.
        for p in self.dir.glob(f"A{day}-*.json"):
            if ID_RE.fullmatch(p.stem):
                n = max(n, int(p.stem.split("-")[1]))
        n += 1
        Coordinator._write(seq_path, {"day": day, "n": n})
        return f"A{day}-{n}"

    def _write_header(self, h) -> None:
        Coordinator._write(ticket_paths(self.dir, h["id"])[0], h)

    def _append(self, ticket_id, snaps) -> None:
        with open(ticket_paths(self.dir, ticket_id)[1], "a") as f:
            for s in snaps:
                f.write(json.dumps(s) + "\n")

    def _write_notified(self) -> None:
        Coordinator._write(self.dir / "notified.json", self._notified)

    # --- notification ---------------------------------------------------------

    def flush(self, t_now: datetime, notify_cfg) -> None:
        """Send pending messages, oldest first, at most 5, stopping at a failure."""
        if not notify_cfg.enabled:
            return
        if (self._last_failure is not None and
                (t_now - self._last_failure).total_seconds() < notify_cfg.retry_seconds):
            return
        sent = 0
        while self._outbox and sent < MAX_SENDS_PER_FLUSH:
            key = self._outbox[0]
            ticket_id, event = key.rsplit(":", 1)
            h = read_header(self.dir, ticket_id)
            if h is None:
                self._outbox.pop(0)     # deleted before it went out: drop it
                continue
            try:
                text = self._text(h, event)
            except Exception as exc:
                # Not a failed send: retrying cannot help, and it would block
                # every later message behind it.
                print(f"[alerts] cannot render {key}, not sending it: {exc!r}")
                self._outbox.pop(0)
                continue
            try:
                r = self._post(f"{notify_cfg.masterbot_url.rstrip('/')}/message",
                               json={"message": text,
                                     "to": notify_cfg.to, "id": key},
                               # From .env, read per send. Never in control_config.yaml:
                               # DATA_DIR is served to dashboards by GET /files/data/*.yaml.
                               headers={"X-Masterbot-Secret":
                                        os.environ.get("MASTERBOT_SECRET", "")},
                               timeout=notify_cfg.timeout_seconds)
                ok = 200 <= r.status_code < 300
                why = f"HTTP {r.status_code}"
            except Exception as exc:
                ok, why = False, str(exc)
            if not ok:
                print(f"[alerts] notify {key} failed ({why}) — retry in "
                      f"{notify_cfg.retry_seconds:.0f}s")
                self._last_failure = t_now
                return
            self._last_failure = None
            self._notified[key] = _iso(t_now)
            self._write_notified()
            self._outbox.pop(0)
            sent += 1

    def _text(self, h, event) -> str:
        # A cleared header is final, so its stored message is exactly what to send.
        # The raised text is rendered from the header: its values are the latest
        # ones, which equal the raise's unless the send was delayed.
        rule = self.rules.get(h.get("rule"))
        if event == "raised" and rule is not None:
            return rule.message("raised", h, getattr(self._cfg, rule.name))["text"]
        return (h.get("message") or {}).get("text") or f"{event.upper()} {h['id']}"
