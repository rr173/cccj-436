"""Shape derived facts into a seating problem of *journeys*.

A journey is one contiguous run of a passenger's still-protectable legs.  A
gap (a seat failure with no accepted change point, an absence, a segment
already covered by a used standby voucher) splits a ticket into several
journeys that are planned independently.

Journeys of the same group sharing any leg are a connected *unit*: their seats
are co-located on every leg they actually ride together.  Journeys that never
share a leg are independent units -- members riding different segments never
occupy together, so they reserve nothing for each other.

Allowed seat-change points for a journey:
* its first unexecuted leg (the recomputed portion may reassign seats there);
* every stop where the passenger explicitly accepted a re-seat;
and a *forced* change at the leg where the pinned seat stops existing (a
repair or consist change), whether or not it was accepted -- the crew has no
alternative but to hand the passenger over there.
"""

from __future__ import annotations

from .model import legs_of, passenger, sequence, stop_by_seq

TIER_BOARDED = 0      # physically confirmed aboard: remaining complete journey
TIER_CONNECTION = 1   # confirmed continuation promise: complete journey, and
                      # its committed seat is additionally pinned
TIER_TICKETED = 2     # every other ticketed passenger


def contiguous(legs):
    runs = []
    for leg in sorted(set(legs)):
        if runs and runs[-1][-1] == leg - 1:
            runs[-1].append(leg)
        else:
            runs.append([leg])
    return runs


def build_problem(doc, derived):
    seqs = sequence(doc)
    last = seqs[-1]
    floor = derived["floor"]
    boarded = set(derived.get("boarded", ()))
    connections = set(derived.get("connections", ()))
    pinned = derived.get("pinned", {})
    pin_locked = set(derived.get("pin_locked", ()))
    accepted_stops = {pid: set(v) for pid, v in
                      derived.get("accepted_stops", {}).items()}
    rejected_stops = {pid: set(v) for pid, v in
                      derived.get("rejected_stops", {}).items()}
    prev_seat = {pid: {int(l): tuple(s) for l, s in per.items() if s is not None}
                 for pid, per in derived.get("prev_seat", {}).items()}
    protectable = {pid: list(v) for pid, v in derived["protectable"].items()}

    journeys = []
    for p in doc["passengers"]:
        pid = p["pid"]
        legs = [l for l in protectable.get(pid, []) if l < last]
        if not legs:
            continue
        if pid in connections:
            tier = TIER_CONNECTION
        elif pid in boarded:
            tier = TIER_BOARDED
        else:
            tier = TIER_TICKETED
        pin = tuple(pinned[pid]) if pid in pinned else None
        locked = pin is not None and pid in pin_locked
        for index, run in enumerate(contiguous(legs)):
            first, stop_end = run[0], run[-1] + 1
            allowed = {leg for leg in range(first + 1, stop_end)
                       if leg in accepted_stops.get(pid, set())}
            allowed -= rejected_stops.get(pid, set())
            forced = set()
            refused = set()
            if locked and pin is not None:
                missing = next((l for l in run
                                if pin not in set(derived["graphs"][l]["seat_set"])),
                               None)
                if missing is not None and missing > first:
                    if missing in rejected_stops.get(pid, set()):
                        # the passenger refused the replacement at the only
                        # stop where the hand-over was possible: no move there
                        refused.add(missing)
                    else:
                        allowed.add(missing)
                        forced.add(missing)
            journeys.append({
                "jid": pid if index == 0 and len(contiguous(legs)) == 1
                else "%s#%d" % (pid, index),
                "pid": pid,
                "group": p["group"],
                "wheelchair": p["wheelchair"],
                "legs": run,
                "first": first,
                "end": stop_end,
                "tier": tier,
                "boarded": pid in boarded,
                "connection": pid in connections,
                "allowed_changes": sorted({first} | allowed),
                "forced_changes": sorted(forced),
                "refused_changes": sorted(refused),
                "pin": pin if locked else None,
                "prev": prev_seat.get(pid, {}),
                "origin": p["origin"],
                "dest": p["dest"],
            })
    return {"journeys": journeys, "floor": floor}


def group_units(problem):
    """Connected components of journeys sharing at least one leg."""
    by_group = {}
    for j in problem["journeys"]:
        by_group.setdefault(j["group"], []).append(j)
    units = []
    for gid in sorted(by_group):
        js = by_group[gid]
        parent = {j["jid"]: j["jid"] for j in js}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        legsets = {j["jid"]: set(j["legs"]) for j in js}
        for i, a in enumerate(js):
            for b in js[i + 1:]:
                if legsets[a["jid"]] & legsets[b["jid"]]:
                    ra, rb = find(a["jid"]), find(b["jid"])
                    if ra != rb:
                        parent[ra] = rb
        comps = {}
        for j in js:
            comps.setdefault(find(j["jid"]), []).append(j["jid"])
        for key in sorted(comps):
            units.append(sorted(comps[key]))
    return units
