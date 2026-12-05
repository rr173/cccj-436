"""Document schema, seat-graph helpers, and small shared utilities.

Conventions
-----------
* ``stops`` are ordered by consecutive integer ``seq`` (may start at any
  value).  A stop's ``seat_graph`` describes the seats physically present on
  the leg *departing from* that stop.
* leg k runs from stop k to the next stop.  A ticket (origin, dest) is aboard
  on legs origin .. dest-1 only, never on other segments.  Group members on
  different segments therefore occupy nothing together.
* a seat is ``[car, number]`` with integer number.  Companion adjacency means
  same car and consecutive seat numbers.
* ``seat_graph.wheelchair`` maps seat number -> true when the seat is adapted
  for a wheelchair user travelling with a companion.
* ``groups[gid].adjacent`` (default true) says whether the group requires
  adjacent seats on every shared leg.  A group containing a wheelchair
  passenger always requires adjacency.
"""

from __future__ import annotations

import copy

EVENT_KINDS = {
    "arrive",             # train reached a stop (earlier legs become history)
    "station_confirm",    # crew confirmed the passenger onboard at a stop
    "absence",            # passenger did not present at a stop
    "seat_accept",        # passenger accepted a re-seat at a stop
    "seat_reject",        # passenger refused a re-seat at a stop
    "repair",             # seat withdrawn from service from a stop onward
    "consist_change",     # cars coupled/uncoupled from a stop onward
    "rebook",             # replacement ticket map for unexecuted legs
    "terminate",          # train terminates here (rest may get vouchers)
    "connection_confirm", # voucher holder confirmed onto a connecting train
    "connection_consume", # voucher actually used on a connecting train
    "release",            # staff override: drop a voucher / passenger
}


class DocError(ValueError):
    def __init__(self, message, path=""):
        super().__init__(message)
        self.path = path
        self.message = message

    def as_dict(self):
        return {"code": "INVALID_DOCUMENT", "path": self.path,
                "message": self.message}


def _fail(msg, path):
    raise DocError(msg, path)


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _norm_seat_graph(sg, path):
    if not isinstance(sg, dict):
        _fail("seat_graph must be an object", path)
    seats = sg.get("seat_set")
    if not isinstance(seats, list):
        _fail("seat_graph.seat_set must be a list", path + ".seat_set")
    out, seen = [], set()
    for j, seat in enumerate(seats):
        sp = "%s.seat_set[%d]" % (path, j)
        if (not isinstance(seat, list) or len(seat) != 2
                or not is_int(seat[0]) or not is_int(seat[1])):
            _fail("seat must be [car:int, number:int]", sp)
        key = (seat[0], seat[1])
        if key in seen:
            _fail("duplicate seat %r" % (seat,), sp)
        seen.add(key)
        out.append(key)
    wc = sg.get("wheelchair", {})
    if not isinstance(wc, dict):
        _fail("seat_graph.wheelchair must be an object", path + ".wheelchair")
    wc_norm = {}
    for k, v in wc.items():
        if not isinstance(v, bool):
            _fail("wheelchair values must be booleans", path + ".wheelchair")
        ks = str(k)
        try:
            if ":" in ks:
                car_s, num_s = ks.split(":", 1)
                if not car_s.strip().lstrip("-").isdigit() or \
                        not num_s.strip().lstrip("-").isdigit():
                    raise ValueError
                wc_norm["%d:%d" % (int(car_s), int(num_s))] = v
            elif ks.isdigit() or (ks.startswith("-") and ks[1:].isdigit()):
                # plain seat number: adapted in every car
                wc_norm[ks] = v
            else:
                raise ValueError
        except ValueError:
            _fail("wheelchair keys must be seat numbers or 'car:number'",
                  path + ".wheelchair")
    return {"seat_set": out, "wheelchair": wc_norm}


def normalize_seat_graph(raw):
    return _norm_seat_graph(raw, "$.seat_graph")


def validate_doc(doc):
    if not isinstance(doc, dict):
        _fail("document must be an object", "$")
    if not isinstance(doc.get("doc_id"), str) or not doc["doc_id"]:
        _fail("doc_id must be a non-empty string", "$.doc_id")
    raw_stops = doc.get("stops")
    if not isinstance(raw_stops, list) or len(raw_stops) < 2:
        _fail("need at least two stops", "$.stops")
    stops = []
    for i, st in enumerate(raw_stops):
        path = "$.stops[%d]" % i
        if not isinstance(st, dict):
            _fail("stop must be an object", path)
        if not is_int(st.get("seq")):
            _fail("seq must be an integer", path + ".seq")
        if not isinstance(st.get("name"), str) or not st["name"]:
            _fail("name must be a non-empty string", path + ".name")
        stops.append({"seq": st["seq"], "name": st["name"],
                      "seat_graph": _norm_seat_graph(st.get("seat_graph"),
                                                     path + ".seat_graph")})
    seqs = [s["seq"] for s in stops]
    if len(set(seqs)) != len(seqs):
        _fail("duplicate stop seq", "$.stops")
    start = min(seqs)
    if sorted(seqs) != list(range(start, start + len(seqs))):
        _fail("stop seqs must be consecutive integers", "$.stops")
    stops.sort(key=lambda s: s["seq"])
    seq_set = set(seqs)

    q = {"doc_id": doc["doc_id"],
         "label": doc.get("label", doc["doc_id"]),
         "stops": stops,
         "passengers": [],
         "seat_accepts": {},
         "groups": {},
         "current_stop": doc.get("current_stop", start),
         "connection": doc.get("connection")}

    raw_pax = doc.get("passengers", [])
    if not isinstance(raw_pax, list):
        _fail("passengers must be a list", "$.passengers")
    pids = []
    for i, p in enumerate(raw_pax):
        path = "$.passengers[%d]" % i
        if not isinstance(p, dict):
            _fail("passenger must be an object", path)
        pid = p.get("pid")
        if not isinstance(pid, str) or not pid:
            _fail("pid must be a non-empty string", path + ".pid")
        origin, dest = p.get("origin"), p.get("dest")
        if not is_int(origin) or not is_int(dest):
            _fail("origin and dest must be integers", path)
        if origin >= dest:
            _fail("origin must be before dest", path)
        if origin not in seq_set or dest not in seq_set:
            _fail("origin/dest must reference existing stops", path)
        group = p.get("group", pid)
        if not isinstance(group, str) or not group:
            _fail("group must be a non-empty string", path + ".group")
        wheelchair = p.get("wheelchair", False)
        if not isinstance(wheelchair, bool):
            _fail("wheelchair must be a boolean", path + ".wheelchair")
        q["passengers"].append({"pid": pid, "origin": origin, "dest": dest,
                                "group": group, "wheelchair": wheelchair})
        pids.append(pid)
    if len(set(pids)) != len(pids):
        _fail("duplicate pid", "$.passengers")

    accepts = doc.get("seat_accepts", {})
    if not isinstance(accepts, dict):
        _fail("seat_accepts must be an object", "$.seat_accepts")
    for pid, vals in accepts.items():
        if pid not in pids:
            _fail("seat_accepts references unknown pid %r" % (pid,),
                  "$.seat_accepts")
        if not isinstance(vals, list) or not all(is_int(x) for x in vals):
            _fail("seat_accepts values must be lists of stop seqs",
                  "$.seat_accepts")
        for s in vals:
            if s not in seq_set:
                _fail("seat_accepts references unknown stop %r" % (s,),
                      "$.seat_accepts")
        q["seat_accepts"][pid] = sorted(set(vals))

    groups = doc.get("groups", {})
    if not isinstance(groups, dict):
        _fail("groups must be an object", "$.groups")
    for gid, meta in groups.items():
        if not isinstance(meta, dict):
            _fail("group metadata must be an object", "$.groups.%s" % gid)
        if "adjacent" in meta and not isinstance(meta["adjacent"], bool):
            _fail("groups.adjacent must be a boolean", "$.groups.%s.adjacent" % gid)
        q["groups"][gid] = {"adjacent": meta.get("adjacent", True)}

    if not is_int(q["current_stop"]) or q["current_stop"] not in seq_set:
        _fail("current_stop must be a known stop seq", "$.current_stop")

    conn = q["connection"]
    if conn is not None:
        if (not isinstance(conn, dict) or not isinstance(conn.get("train"), str)
                or not conn["train"]):
            _fail("connection.train must be a non-empty string", "$.connection")
        q["connection"] = {"train": conn["train"],
                           "note": conn.get("note", "next available departure")}
    return q


def stops_sorted(doc):
    return sorted(doc["stops"], key=lambda s: s["seq"])


def sequence(doc):
    return [s["seq"] for s in stops_sorted(doc)]


def first_stop(doc):
    return sequence(doc)[0]


def last_stop(doc):
    return sequence(doc)[-1]


def stop_by_seq(doc, seq):
    for s in doc["stops"]:
        if s["seq"] == seq:
            return s
    raise KeyError(seq)


def legs_of(p):
    return list(range(p["origin"], p["dest"]))


def passenger(doc, pid):
    for p in doc["passengers"]:
        if p["pid"] == pid:
            return p
    raise KeyError(pid)


def group_members(doc, gid):
    return [p for p in sorted(doc["passengers"], key=lambda x: x["pid"])
            if p["group"] == gid]


def is_adapted(graph, seat):
    """Wheelchair flag for a (car, number) seat; accepts per-car and global keys."""
    wc = graph.get("wheelchair", {})
    return bool(wc.get("%d:%d" % (seat[0], seat[1])) or wc.get(str(seat[1])) or
                wc.get(seat[1]))


def adapted_seats(graph):
    return {tuple(s) for s in graph["seat_set"] if is_adapted(graph, s)}


def deep_copy(x):
    return copy.deepcopy(x)


def ensure_groups(doc, derived_tickets=None):
    """Group metadata used by the solver (adjacency requirement)."""
    groups = dict(doc.get("groups", {}))
    for p in doc["passengers"]:
        groups.setdefault(p["group"], {"adjacent": True})
    return groups
