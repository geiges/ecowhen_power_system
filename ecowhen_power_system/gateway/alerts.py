"""Alert tickets, read from Control's files and acknowledged here.

Routes (under /control/alerts)
------------------------------
GET    /control/alerts?state=open|all          the tickets, newest first, with acks merged
GET    /control/alerts/<id>?fields=&max_points  one ticket and its decimated series
POST   /control/alerts/<id>/ack                 {"by": ...}; idempotent, the first ack wins
DELETE /control/alerts/<id>                     a cleared ticket only

Control writes the tickets and never a cleared one again; this process writes only
`alert_acks.json` and deletes cleared tickets, so there is no second writer on anything
Control still touches. The id is checked against `ID_RE` before it reaches a path.
"""
import json
import math

from flask import Blueprint, jsonify, request

from .. import paths
from ..control import safe_mode
from ..control.alerts import ID_RE, read_header, ticket_paths
from ..control.config import now
from .control import _read_json, _refuse_if_read_only, _write_json

alerts_bp = Blueprint("alerts", __name__)


def _acks() -> dict:
    acks = _read_json(paths.ALERT_ACKS_PATH, {})
    return acks if isinstance(acks, dict) else {}


def _with_ack(header: dict, acks: dict) -> dict:
    ack = acks.get(header["id"])
    ack = ack if isinstance(ack, dict) else None
    return {**header, "acked": ack is not None,
            "acked_at": ack and ack.get("at"), "acked_by": ack and ack.get("by"),
            "visible": header.get("status") == "active" or ack is None}


def _headers():
    """Every readable header, newest first; a malformed one is skipped."""
    d = paths.ALERTS_DIR
    if not d.is_dir():
        return []
    out = []
    for p in d.glob("A*.json"):
        header = read_header(d, p.stem) if ID_RE.fullmatch(p.stem) else None
        if header:
            out.append(header)
    return sorted(out, key=lambda h: h.get("started_at") or "", reverse=True)


def _unknown(ticket_id):
    return jsonify({"error": f"no alert {ticket_id!r}"}), 404


def _header_or_none(ticket_id):
    # The regex first: nothing below may see an id that has not passed it.
    return read_header(paths.ALERTS_DIR, ticket_id) if ID_RE.fullmatch(ticket_id) else None


@alerts_bp.get("")
@alerts_bp.get("/")
def list_alerts():
    state = request.args.get("state", "open")
    if state not in ("open", "all"):
        return jsonify({"error": "state must be 'open' or 'all'"}), 400
    acks = _acks()
    rows = [_with_ack(h, acks) for h in _headers()]
    visible = [r for r in rows if r["visible"]]
    return jsonify({
        "now": now().isoformat(),
        "alerts": visible if state == "open" else rows,
        "visible_count": len(visible),
        "unacked_count": sum(not r["acked"] for r in rows),
        "safe_mode": {"active": safe_mode.read(paths.SAFE_MODE_PATH) is not None},
    })


@alerts_bp.get("/<ticket_id>")
def get_alert(ticket_id: str):
    header = _header_or_none(ticket_id)
    if header is None:
        return _unknown(ticket_id)
    try:
        max_points = int(request.args.get("max_points", 200))
    except ValueError:
        max_points = 0
    if not 1 <= max_points <= 2000:
        return jsonify({"error": "max_points must be 1..2000"}), 400
    fields = ([f for f in request.args["fields"].split(",") if f]
              if "fields" in request.args else header.get("fields", []))

    try:
        with open(ticket_paths(paths.ALERTS_DIR, ticket_id)[1]) as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    total = len(lines)
    step = max(1, math.ceil(total / max_points))
    picked = list(range(0, total, step))
    if total and picked[-1] != total - 1:
        picked.append(total - 1)

    series = {"t": [], "over": [], **{k: [] for k in fields}}
    for i in picked:
        try:
            snap = json.loads(lines[i])
        except ValueError:
            continue
        series["t"].append(snap.get("t"))
        series["over"].append(snap.get("over"))
        state = snap.get("state") or {}
        values = snap.get("values") or {}
        for k in fields:
            # A raw state.json key, or else one the rule computed (`spread`).
            v = state[k] if k in state else values.get(k)
            series[k].append(v if isinstance(v, (int, float)) else None)
    return jsonify({"ticket": _with_ack(header, _acks()), "series": series,
                    "total": header.get("snapshot_count", total),
                    "points": len(series["t"])})


@alerts_bp.post("/<ticket_id>/ack")
def ack_alert(ticket_id: str):
    refusal = _refuse_if_read_only()
    if refusal:
        return refusal
    header = _header_or_none(ticket_id)
    if header is None:
        return _unknown(ticket_id)
    acks = _acks()
    if ticket_id not in acks:
        by = (request.get_json(silent=True) or {}).get("by")
        acks[ticket_id] = {"at": now().isoformat(),
                           "by": str(by)[:50] if by else f"http:{request.remote_addr}"}
        _write_json(paths.ALERT_ACKS_PATH, acks)
    return jsonify(_with_ack(header, acks))


@alerts_bp.delete("/<ticket_id>")
def delete_alert(ticket_id: str):
    refusal = _refuse_if_read_only()
    if refusal:
        return refusal
    header = _header_or_none(ticket_id)
    if header is None:
        return _unknown(ticket_id)
    if header.get("status") != "cleared":
        return jsonify({"error": f"ticket {ticket_id} is still active — "
                                 "it can be deleted once it has cleared"}), 409
    for p in ticket_paths(paths.ALERTS_DIR, ticket_id):
        p.unlink(missing_ok=True)
    acks = _acks()
    if acks.pop(ticket_id, None) is not None:
        _write_json(paths.ALERT_ACKS_PATH, acks)
    return jsonify({"deleted": ticket_id})
