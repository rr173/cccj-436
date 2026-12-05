"""Public service API: create/load trains, submit events, issue plans.

Every mutating call validates first, appends to the event log, re-derives facts
and re-plans; the resulting snapshot is written atomically.  Events are
append-only, so facts (who is aboard, which seats were actually ridden, which
standby vouchers were used) survive every replan and a restart.
"""

from __future__ import annotations

import copy
import time
import uuid

from . import engine as engine_mod
from . import model as model_mod
from .model import DocError, passenger, sequence, stop_by_seq, validate_doc
from .service_plan import build_plan
from .solver import Planner
from .solver_types import SolverError
from .store import JsonStore, StoreError


class ServiceError(Exception):
    def __init__(self, code, message, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def as_dict(self):
        d = {"code": self.code, "message": self.message}
        if self.detail is not None:
            d["detail"] = self.detail
        return d


def _new_event_id():
    return "ev-" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# Event validation
# ---------------------------------------------------------------------------
PERSON_KINDS = {"station_confirm", "absence", "seat_accept", "seat_reject",
                "connection_confirm", "connection_consume", "release"}


def _norm_seat(raw):
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        car, num = raw
    elif isinstance(raw, dict):
        car, num = raw.get("car"), raw.get("seat", raw.get("number"))
    else:
        raise ServiceError("BAD_SEAT", "seat must be [car, number]")
    if not model_mod.is_int(car) or not model_mod.is_int(num):
        raise ServiceError("BAD_SEAT", "seat car/number must be integers")
    return [car, num]


def _norm_legs(raw, seqs):
    if raw is None:
        return []
    if isinstance(raw, dict) and "from_stop" in raw and "to_stop" in raw:
        raw = list(range(raw["from_stop"], raw["to_stop"]))
    if not isinstance(raw, list) or not all(model_mod.is_int(x) for x in raw):
        raise ServiceError("BAD_LEGS", "legs must be a list of leg ids")
    for leg in raw:
        if leg not in seqs[:-1]:
            raise ServiceError("BAD_LEGS", "unknown leg %r" % (leg,))
    return sorted(set(raw))


def _norm_tickets(raw, pids, seqs):
    if raw is None:
        raise ServiceError("MISSING_FIELD", "rebook needs tickets")
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = []
        for pid, val in raw.items():
            if isinstance(val, (list, tuple)) and len(val) == 2:
                items.append({"pid": pid, "origin": val[0], "dest": val[1]})
            elif isinstance(val, dict):
                items.append({"pid": pid, "origin": val.get("origin"),
                              "dest": val.get("dest")})
            else:
                raise ServiceError("BAD_TICKETS", "bad ticket for %r" % (pid,))
    else:
        raise ServiceError("BAD_TICKETS", "tickets must be a list or object")
    out = []
    for it in items:
        if not isinstance(it, dict) or it.get("pid") not in pids:
            raise ServiceError("BAD_TICKETS", "unknown passenger in rebook")
        o, d = it.get("origin"), it.get("dest")
        if (not model_mod.is_int(o) or not model_mod.is_int(d)
                or o not in seqs or d not in seqs):
            raise ServiceError("BAD_TICKETS",
                               "bad origin/dest for %r" % (it.get("pid"),))
        if o >= d:
            raise ServiceError("BAD_TICKETS", "origin must be before dest")
        out.append({"pid": it["pid"], "origin": o, "dest": d})
    return out


def validate_event(raw, doc, state):
    if not isinstance(raw, dict):
        raise ServiceError("BAD_EVENT", "event must be an object")
    kind = raw.get("kind")
    if kind not in model_mod.EVENT_KINDS:
        raise ServiceError("UNKNOWN_KIND", "unknown event kind %r" % (kind,))
    seqs = sequence(doc)
    pids = {p["pid"] for p in doc["passengers"]}
    floor = engine_mod._current_stop(doc, state["events"], seqs)
    ev = {
        "event_id": raw.get("event_id") or _new_event_id(),
        "kind": kind,
        "pid": raw.get("pid"),
        "stop": raw.get("stop", floor),
        "car": None,
        "seat": None,
        "seat_graph": None,
        "tickets": None,
        "legs": None,
        "voucher_id": raw.get("voucher_id"),
        "train": raw.get("train"),
        "note": raw.get("note", ""),
        "staff": raw.get("staff", ""),
        "client_seq": raw.get("client_seq"),
        "base_version": raw.get("base_version"),
        "recorded_at": raw.get("observed_at", time.time()),
    }
    if not isinstance(ev["event_id"], str) or not ev["event_id"]:
        raise ServiceError("BAD_EVENT", "event_id must be a non-empty string")
    if ev["stop"] is not None and (not model_mod.is_int(ev["stop"])
                                   or ev["stop"] not in seqs):
        raise ServiceError("BAD_STOP", "stop must be a known stop seq")
    if raw.get("seat") is not None:
        ev["seat"] = _norm_seat(raw["seat"])
    elif raw.get("car") is not None and raw.get("number") is not None:
        ev["seat"] = _norm_seat([raw["car"], raw["number"]])

    if kind in PERSON_KINDS:
        if not isinstance(ev["pid"], str) or ev["pid"] not in pids:
            raise ServiceError("UNKNOWN_PID", "unknown passenger %r" % (ev["pid"],))

    if kind in ("station_confirm", "absence", "seat_accept", "seat_reject"):
        if ev["stop"] < floor:
            raise ServiceError("STOP_BEHIND",
                               "platform events cannot reference a stop that "
                               "has already been left")
        p = passenger(doc, ev["pid"])
        if kind in ("station_confirm", "seat_accept") and \
                not (p["origin"] <= ev["stop"] < p["dest"]):
            raise ServiceError("NOT_ON_TICKET",
                               "stop is outside the passenger's ticket span")

    if kind == "arrive":
        if ev["stop"] < floor:
            raise ServiceError("STOP_BEHIND", "cannot arrive at an earlier stop")

    if kind == "repair":
        if ev["seat"] is None:
            raise ServiceError("MISSING_FIELD", "repair needs a seat")
        if ev["stop"] not in seqs[:-1]:
            raise ServiceError("BAD_STOP", "a repair must apply to a leg; "
                               "the final stop has no departing seats")
        graphs = engine_mod._effective_graphs(doc, state["events"], seqs)
        if tuple(ev["seat"]) not in set(graphs[ev["stop"]]["seat_set"]):
            raise ServiceError("BAD_SEAT", "seat %r does not exist at stop %r"
                               % (ev["seat"], ev["stop"]))
        ev["car"] = ev["seat"][0]

    if kind == "consist_change":
        if not isinstance(raw.get("seat_graph"), dict):
            raise ServiceError("MISSING_FIELD", "consist_change needs a seat_graph")
        try:
            ev["seat_graph"] = model_mod.normalize_seat_graph(raw["seat_graph"])
        except DocError as exc:
            raise ServiceError("BAD_SEAT_GRAPH", exc.message, exc.path)

    if kind == "rebook":
        ev["tickets"] = _norm_tickets(raw.get("tickets"), pids, seqs)

    if kind in ("connection_confirm", "connection_consume"):
        ev["legs"] = _norm_legs(raw.get("legs"), seqs)
        if not ev["legs"]:
            raise ServiceError("MISSING_FIELD", "connection event needs legs")
        if ev["voucher_id"] is not None and not isinstance(ev["voucher_id"], str):
            raise ServiceError("BAD_EVENT", "voucher_id must be a string")

    if ev["base_version"] is not None and not model_mod.is_int(ev["base_version"]):
        raise ServiceError("BAD_EVENT", "base_version must be an integer")
    return ev


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------
class RailService:
    def __init__(self, root, budget=5.0):
        self.store = JsonStore(root)
        self.budget = budget

    # --- documents -------------------------------------------------------
    def create(self, raw_doc):
        try:
            doc = validate_doc(raw_doc)
        except DocError as exc:
            raise ServiceError("INVALID_DOCUMENT", exc.message, exc.path)
        if self.store.exists(doc["doc_id"]):
            raise ServiceError("DOC_EXISTS", "a train with that doc_id exists",
                               {"doc_id": doc["doc_id"]})
        state = {"doc": doc, "doc_version": 0, "plan_version": 0,
                 "events": [], "plan": None, "created_at": time.time()}
        self._plan_and_map(state)
        self.store.save(doc["doc_id"], state)
        return self.snapshot(state)

    def get_doc(self, doc_id):
        return copy.deepcopy(self._load(doc_id)["doc"])

    def list_docs(self):
        return self.store.list_ids()

    def snapshot(self, doc_id_or_state):
        state = (doc_id_or_state if isinstance(doc_id_or_state, dict)
                 and "doc" in doc_id_or_state else self._load(doc_id_or_state))
        return {
            "doc_id": state["doc"]["doc_id"],
            "label": state["doc"].get("label"),
            "doc_version": state["doc_version"],
            "plan_version": state.get("plan_version", 0),
            "plan": copy.deepcopy(state["plan"]),
        }

    def plan(self, doc_id):
        return copy.deepcopy(self._load(doc_id)["plan"])

    def history(self, doc_id):
        return copy.deepcopy(self._load(doc_id)["plan"].get("history", []))

    def events(self, doc_id):
        return copy.deepcopy(self._load(doc_id)["events"])

    # --- events ----------------------------------------------------------
    def submit(self, doc_id, events, atomic=False):
        if isinstance(events, dict):
            events = [events]
        if not isinstance(events, list) or not events:
            raise ServiceError("BAD_EVENT", "expected one event or a list")
        state = self._load(doc_id)
        original = copy.deepcopy(state)
        accepted, refused = [], []
        for raw in events:
            try:
                ev = validate_event(raw, state["doc"], state)
            except ServiceError as exc:
                refused.append({"ok": False, "error": exc.as_dict(),
                                "raw": raw})
                if atomic:
                    break
                continue
            base = ev.get("base_version")
            if base is not None and base != state["doc_version"]:
                refused.append({"ok": False, "error": {
                    "code": "STALE_PLAN",
                    "message": "document version moved past the one you saw",
                    "detail": {"base_version": base,
                               "current_version": state["doc_version"]}}})
                if atomic:
                    break
                continue
            if any(e["event_id"] == ev["event_id"] for e in state["events"]):
                accepted.append({"ok": True, "action": "duplicate_ignored",
                                 "event": ev})
                continue
            state["events"].append(ev)
            accepted.append({"ok": True, "action": "accepted", "event": ev})
        if atomic and refused:
            # all-or-nothing: discard everything accepted in this call
            state = original
            accepted = []
        if accepted and any(a["action"] == "accepted" for a in accepted):
            state["doc_version"] += 1
            state["plan_version"] += 1
            self._plan_and_map(state)
            self.store.save(doc_id, state,
                            events=[a["event"] for a in accepted
                                    if a["action"] == "accepted"])
        return {"doc_id": doc_id,
                "doc_version": state["doc_version"],
                "plan_version": state.get("plan_version", 0),
                "accepted": accepted,
                "refused": refused}

    def replan(self, doc_id, force=True):
        state = self._load(doc_id)
        if force and state.get("plan") is not None:
            state["plan_version"] = state.get("plan_version", 0) + 1
            self._plan_and_map(state)
            self.store.save(doc_id, state)
        return self.snapshot(state)

    # --- internals ---------------------------------------------------------
    def _load(self, doc_id):
        state = self.store.load(doc_id)
        if state is None:
            raise ServiceError("NOT_FOUND", "no train with doc_id %r" % doc_id)
        return state

    def _plan_and_map(self, state):
        doc = state["doc"]
        derived = engine_mod.derive(doc, state["events"], state.get("plan"))
        planner = Planner(doc, derived, budget=self.budget)
        result = planner.run()
        state["plan"] = build_plan(doc, derived, planner, result,
                                   previous=state.get("plan"),
                                   version=state.get("plan_version", 0))
