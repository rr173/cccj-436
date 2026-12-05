"""Derive facts from the event log (pure fold, no solver, no I/O).

Semantics
---------
**Presence.**  ``station_confirm`` (and an actually-used ``connection_consume``)
put the passenger aboard from that stop; ``absence`` takes them off from that
stop; the newest event per (pid, stop) wins, all events stay in history.  Legs
before the first presence event are covered by the ticket (the passenger is
expected).  A passenger absent from stop s until a later confirm is not
protected inside that gap and occupies nothing there.

**Tiers.**  Confirmed aboard at the floor -> tier 0.  Confirmed continuation
promise (``connection_confirm``) -> tier 1.  Everyone else with a ticket ->
tier 2.

**Pins.**  The previous plan's seat for a tier-0/tier-1 passenger is pinned at
the first protectable leg if the seat still exists there (repairs and consist
changes may have removed it).  Pins may only be broken at an allowed change
point (see solver).

**Vouchers.**  Issued for unfulfilled legs; a confirmed voucher locks its
legs against silent reallocation; a *used* voucher removes those legs from
protection here (no double protection of the same segment).

**Rebook** replaces ticket endpoints for unexecuted parts.
"""

from __future__ import annotations

import copy

from .model import legs_of, passenger, sequence, stop_by_seq

PERSON_EVENTS = {"station_confirm", "absence", "seat_accept", "seat_reject",
                 "connection_confirm", "connection_consume"}


def _latest_person_events(events):
    """Newest event per (pid, stop) among presence kinds."""
    latest = {}
    order = 0
    for ev in events:
        order += 1
        if ev["kind"] not in ("station_confirm", "absence"):
            continue
        key = (ev["pid"], ev["stop"])
        latest[key] = {"order": order, "kind": ev["kind"],
                       "event_id": ev["event_id"],
                       "seat": ev.get("seat")}
    return latest


def _presence_facts(doc, events, floor, tickets):
    latest = _latest_person_events(events)
    boarded, no_ride, aboard_from, absent_from = set(), set(), {}, {}
    gaps = {}
    for p in doc["passengers"]:
        pid = p["pid"]
        stops = sorted(s for (q, s) in latest if q == pid)
        segments = []          # (start_stop, aboard?) transitions
        current = None
        for stop in stops:
            kind = latest[(pid, stop)]["kind"]
            aboard = kind == "station_confirm"
            if current is None or current[1] != aboard:
                segments.append([stop, aboard])
                current = segments[-1]
        states = []
        for i, (stop, aboard) in enumerate(segments):
            end = segments[i + 1][0] if i + 1 < len(segments) else None
            states.append((stop, end, aboard))
        origin, dest = tickets[pid]
        # default before any event: expected / protected
        gap_legs = set()
        first_event = segments[0][0] if segments else None
        for stop, end, aboard in states:
            if not aboard:
                lo = max(stop, floor)
                hi = end if end is not None else dest
                for leg in range(lo, min(hi, dest)):
                    if leg >= origin:
                        gap_legs.add(leg)
        if segments:
            last_aboard = segments[-1][1]
            last_stop_event = segments[-1][0]
            if last_aboard:
                if last_stop_event <= floor < dest:
                    boarded.add(pid)
                    aboard_from[pid] = last_stop_event
            elif last_stop_event <= floor:
                no_ride.add(pid)
                absent_from[pid] = last_stop_event
        gaps[pid] = gap_legs
    return boarded, no_ride, aboard_from, absent_from, gaps, latest


def _acceptance_facts(doc, events, seqs):
    state = {}
    for pid, stops in doc.get("seat_accepts", {}).items():
        for s in stops:
            state[(pid, s)] = "accept"
    for ev in events:
        if ev["kind"] in ("seat_accept", "seat_reject"):
            state[(ev["pid"], ev["stop"])] = ev["kind"][5:]
    accepted, rejected = {}, {}
    for (pid, stop), kind in state.items():
        if kind == "accept":
            accepted.setdefault(pid, set()).add(stop)
        else:
            rejected.setdefault(pid, set()).add(stop)
    # a change point must be a real inter-station boundary (< last stop)
    for pid in accepted:
        accepted[pid] = {s for s in accepted[pid] if s in seqs[:-1]}
    for pid in rejected:
        rejected[pid] = set(rejected[pid])
    return accepted, rejected


def normalize_graph(graph):
    """Seats as tuples regardless of whether the graph came from JSON."""
    wc = graph.get("wheelchair", {})
    norm_wc = {}
    for k, v in wc.items():
        ks = str(k)
        if ":" in ks:
            car_s, num_s = ks.split(":", 1)
            norm_wc["%d:%d" % (int(car_s), int(num_s))] = bool(v)
        elif ks.isdigit() or (ks.startswith("-") and ks[1:].isdigit()):
            norm_wc[ks] = bool(v)
    return {"seat_set": [tuple(s) for s in graph["seat_set"]],
            "wheelchair": norm_wc}


def _effective_graphs(doc, events, seqs):
    changes = {}
    repairs = {}
    for ev in events:
        if ev["kind"] == "consist_change":
            changes[ev["stop"]] = normalize_graph(ev["seat_graph"])
        elif ev["kind"] == "repair":
            seat = tuple(ev["seat"])
            repairs[seat] = min(repairs.get(seat, ev["stop"]), ev["stop"])
    graphs = {}
    for stop in seqs[:-1]:
        latest = max((s for s in changes if s <= stop), default=None)
        if latest is not None:
            seat_set = set(changes[latest]["seat_set"])
            wc = dict(changes[latest]["wheelchair"])
        else:
            base = normalize_graph(stop_by_seq(doc, stop)["seat_graph"])
            seat_set = set(base["seat_set"])
            wc = dict(base["wheelchair"])
        for seat, rep_stop in repairs.items():
            if rep_stop <= stop:
                seat_set.discard(seat)
        graphs[stop] = {"seat_set": sorted(seat_set), "wheelchair": wc}
    return graphs


def _rebooked_tickets(doc, events):
    tickets = {p["pid"]: [p["origin"], p["dest"]] for p in doc["passengers"]}
    for ev in events:
        if ev["kind"] == "rebook":
            for t in ev["tickets"]:
                tickets[t["pid"]] = [t["origin"], t["dest"]]
    return tickets


def _voucher_ledger(prev_plan, events):
    """Carry the voucher ledger forward and apply connection events.

    A voucher is created by the plan for each unfulfilled block.  A *confirmed*
    continuation locks that block's commitment; a *used* voucher means the
    passenger actually rode the connecting train, so those legs are no longer
    protected on this train.  Used vouchers stay in the ledger (with status
    ``used``) so the original segment is never silently re-protected.
    """
    vouchers = {}
    for v in (prev_plan or {}).get("vouchers", []):
        vouchers[v["voucher_id"]] = copy.deepcopy(v)
    promise_legs = {}
    used_legs = {}
    for ev in events:
        if ev["kind"] not in ("connection_confirm", "connection_consume",
                              "release"):
            continue
        pid = ev["pid"]
        refs = []
        vid = ev.get("voucher_id")
        if vid and vid in vouchers:
            refs = [vouchers[vid]]
        else:
            for v in vouchers.values():
                if v["pid"] != pid:
                    continue
                if ev.get("legs") and not (set(v["legs"]) & set(ev["legs"])):
                    continue
                refs.append(v)
        explicit = set(ev.get("legs") or ())
        legs = set(explicit)
        covers_explicit = any(explicit & set(v["legs"]) for v in refs) if refs else False
        if ev["kind"] == "connection_confirm" and explicit and not covers_explicit:
            # explicit promise without a voucher: protect these named legs
            promise_legs.setdefault(pid, set()).update(explicit)
        for v in refs:
            legs |= set(v["legs"])
            if ev["kind"] == "connection_confirm" and v["status"] != "used":
                v["status"] = "confirmed"
                v["voucher_state_at"] = ev["event_id"]
            elif ev["kind"] == "connection_consume":
                v["status"] = "used"
                v["voucher_state_at"] = ev["event_id"]
                v["train_used"] = ev.get("train")
            elif ev["kind"] == "release" and v["status"] != "used":
                v["status"] = "released"
        if ev["kind"] == "connection_confirm" and refs:
            promise_legs.setdefault(pid, set()).update(legs)
        elif ev["kind"] == "connection_consume":
            used_legs.setdefault(pid, set()).update(legs)
            for v in vouchers.values():
                if v["pid"] == pid and set(v["legs"]) & explicit:
                    v["status"] = "used"
                    v["voucher_state_at"] = ev["event_id"]
                    v["train_used"] = ev.get("train")
    return vouchers, promise_legs, used_legs


def _current_stop(doc, events, seqs):
    arrivals = [ev["stop"] for ev in events if ev["kind"] == "arrive"]
    if arrivals:
        return min(max(arrivals), seqs[-1])
    return min(max(doc["current_stop"], seqs[0]), seqs[-1])


def _conflicts(events):
    out, seen = [], {}
    code_map = {
        frozenset(["absence", "station_confirm"]): "CONFIRM_ABSENCE_RACE",
        frozenset(["seat_accept", "seat_reject"]): "ACCEPT_REJECT_RACE",
        frozenset(["seat_accept"]): "DUPLICATE_ACCEPT",
        frozenset(["seat_reject"]): "DUPLICATE_REJECT",
        frozenset(["absence"]): "DUPLICATE_ABSENCE",
        frozenset(["station_confirm"]): "DUPLICATE_CONFIRM",
    }
    for ev in events:
        if ev["kind"] not in ("station_confirm", "absence", "seat_accept",
                              "seat_reject"):
            continue
        key = (ev["pid"], ev["stop"])
        if key in seen:
            prev = seen[key]
            code = code_map.get(frozenset([prev["kind"], ev["kind"]]))
            if code:
                out.append({"code": code, "pid": ev["pid"], "stop": ev["stop"],
                            "event_ids": [prev["event_id"], ev["event_id"]],
                            "resolution": "newest_wins_facts_preserved"})
        seen[key] = ev
    return out


def derive(doc, events, prev_plan=None):
    seqs = sequence(doc)
    floor = _current_stop(doc, events, seqs)
    terminates = [ev["stop"] for ev in events if ev["kind"] == "terminate"]
    terminate_stop = min(terminates) if terminates else None

    graphs = _effective_graphs(doc, events, seqs)
    tickets = _rebooked_tickets(doc, events)
    boarded, no_ride, aboard_from, absent_from, gaps, latest = \
        _presence_facts(doc, events, floor, tickets)
    accepted_stops, rejected_stops = _acceptance_facts(doc, events, seqs)

    vouchers, promise_legs, used_legs = _voucher_ledger(prev_plan, events)
    connections = set(promise_legs)
    consume_pids = {ev["pid"] for ev in events
                    if ev["kind"] == "connection_consume"}
    # a passenger who actually consumed a connection is physically aboard here
    for pid in consume_pids & {p["pid"] for p in doc["passengers"]}:
        if pid not in no_ride:
            boarded.add(pid)
            connections.discard(pid)

    # protected legs per passenger
    protectable = {}
    # Legs a passenger still needs but this train will not operate: beyond a
    # termination, or inside an absence gap.  These get continuation vouchers
    # but are not planned here.
    continuation = {}
    for p in doc["passengers"]:
        pid = p["pid"]
        origin, dest = tickets[pid]
        start = max(origin, floor)
        end = min(dest, seqs[-1])
        if terminate_stop is not None:
            end = min(end, terminate_stop)
        legs = [l for l in range(start, end) if l < seqs[-1]]
        legs = [l for l in legs if l not in gaps.get(pid, set())]
        used = set(used_legs.get(pid, set()))
        legs = [l for l in legs if l not in used]
        protectable[pid] = legs
        cont = []
        if pid not in no_ride and dest > floor:
            if terminate_stop is not None:
                cont += [l for l in range(max(terminate_stop, floor),
                                          min(dest, seqs[-1]))]
            cont += [l for l in gaps.get(pid, set())
                     if floor <= l < min(dest, seqs[-1])]
        continuation[pid] = sorted(set(cont) - set(used))

    # connection promise: the passenger joins this train at the promise stop
    # and only the legs from there onward remain its own journey.
    promise_stops = {}
    for ev in events:
        if ev["kind"] == "connection_confirm":
            promise_stops.setdefault(ev["pid"], []).append(ev["stop"])
    for pid, stops in promise_stops.items():
        if pid not in protectable:
            continue
        join = min(stops)
        protectable[pid] = [l for l in protectable[pid] if l >= join]

    prev_plan = prev_plan or {}
    prev_seat = {}
    for jid, per in (prev_plan.get("seatmap") or {}).items():
        pid = jid.split("#")[0]
        dest = prev_seat.setdefault(pid, {})
        for leg, seat in per.items():
            if seat is not None:
                dest[int(leg)] = tuple(seat)

    history = {}
    for pid, per in prev_seat.items():
        for leg, seat in per.items():
            if leg < floor:
                history[(pid, leg)] = {"seat": list(seat),
                                       "source": "previous_plan"}
    for rec in (prev_plan.get("history") or []):
        if rec.get("leg") is not None:
            history[(rec["pid"], int(rec["leg"]))] = {
                "seat": list(rec["seat"]) if rec.get("seat") else None,
                "source": rec.get("source", "prior")}
    for ev in events:
        if ev["kind"] == "station_confirm" and ev["stop"] < floor \
                and ev.get("seat"):
            history[(ev["pid"], ev["stop"])] = {"seat": list(ev["seat"]),
                                                "source": "crew_observed"}

    # Pins: a booked seat a passenger already holds (boarded) or one the
    # confirmed-continuation commitment already reserved must not be silently
    # replaced by another passenger's reshuffle.
    pinned, pin_locked = {}, set()
    for pid in protectable:
        if not protectable[pid]:
            continue
        hold = pid in boarded or pid in connections
        if not hold:
            continue
        first = protectable[pid][0]
        seat = prev_seat.get(pid, {}).get(first)
        if seat is not None and tuple(seat) in set(graphs[first]["seat_set"]):
            pinned[pid] = list(seat)
            pin_locked.add(pid)

    return {
        "floor": floor,
        "current_stop": floor,
        "last_stop": seqs[-1],
        "terminate_stop": terminate_stop,
        "graphs": graphs,
        "tickets": {pid: tuple(v) for pid, v in tickets.items()},
        "boarded": boarded,
        "no_ride": no_ride,
        "aboard_from": aboard_from,
        "absent_from": absent_from,
        "connections": connections,
        "promise_stops": {pid: sorted(set(s)) for pid, s in promise_stops.items()},
        "accepted_stops": {pid: sorted(s) for pid, s in accepted_stops.items()},
        "rejected_stops": {pid: sorted(s) for pid, s in rejected_stops.items()},
        "excluded_legs": {pid: sorted(s) for pid, s in used_legs.items()},
        "protectable": {pid: sorted(v) for pid, v in protectable.items()},
        "continuation": {pid: v for pid, v in continuation.items()},
        "gaps": {pid: sorted(s) for pid, s in gaps.items()},
        "pinned": pinned,
        "pin_locked": pin_locked,
        "prev_seat": prev_seat,
        "history": history,
        "vouchers": vouchers,
        "conflicts": _conflicts(events),
        "events_applied": len(events),
    }
