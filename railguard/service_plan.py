"""Assemble the issued plan document from derived facts and planner output."""

from __future__ import annotations

import time

from .model import legs_of, passenger, stop_by_seq
from .solver import seat_tuple


def _stop_name(doc, seq):
    try:
        return stop_by_seq(doc, seq)["name"]
    except KeyError:
        return None


def contiguous(legs):
    runs = []
    for leg in sorted(set(legs)):
        if runs and runs[-1][-1] == leg - 1:
            runs[-1].append(leg)
        else:
            runs.append([leg])
    return runs


def tier_of(derived, pid):
    """0 boarded, 1 confirmed continuation, 2 other ticketed."""
    if pid in derived["boarded"]:
        return 0
    if pid in derived["connections"]:
        return 1
    return 2


def build_plan(doc, derived, planner, result, previous=None, version=None):
    seatmap = result["seatmap"]
    previous = previous or {}
    if version is None:
        version = 0
    floor = derived["floor"]

    boards = {}
    per_stop = {}
    pid_legs = {}
    for jid, per in sorted(seatmap.items()):
        pid = jid.split("#")[0]
        if not per:
            continue
        for leg, seat in per.items():
            per_stop.setdefault(int(leg), []).append(
                {"pid": pid, "journey": jid, "seat": list(seat)})
            pid_legs.setdefault(pid, set()).add(int(leg))
    for pid, legs in pid_legs.items():
        first = min(legs)
        seat = None
        for item in per_stop[first]:
            if item["pid"] == pid:
                seat = item["seat"]
                break
        p = passenger(doc, pid)
        boards.setdefault(first, {"stop": first, "stop_name": _stop_name(doc, first),
                                  "passengers": []})
        boards[first]["passengers"].append({
            "pid": pid, "seat": seat, "tier": tier_of(derived, pid),
            "ticket": [p["origin"], p["dest"]],
            "boarded": pid in derived["boarded"],
            "connection": pid in derived["connections"],
            "group": p["group"],
        })

    history = []
    for (pid, leg), rec in sorted(derived["history"].items()):
        history.append({"pid": pid, "leg": int(leg), "seat": rec["seat"],
                        "source": rec["source"]})

    rows, vouchers = [], []
    for r in result["reasons"]:
        p = passenger(doc, r["pid"])
        start = r["earliest_unprotected_leg"]
        rows.append({
            "pid": r["pid"], "tier": r["tier"],
            "ticket": [p["origin"], p["dest"]],
            "journey": r["journey"],
            "journey_legs": r["journey_legs"],
            "unprotected_legs": r["unprotected_legs"],
            "earliest_unprotected_stop_seq": start,
            "earliest_unprotected_stop": _stop_name(doc, start),
            "boarded": r["boarded"],
        })
        for block in contiguous(r["unprotected_legs"]):
            vouchers.append({
                "voucher_id": "v-%s-%d-%d" % (r["pid"], block[0], block[-1]),
                "pid": r["pid"], "tier": r["tier"],
                "legs": block,
                "from_stop": block[0], "from_stop_name": _stop_name(doc, block[0]),
                "to_stop": block[-1] + 1,
                "to_stop_name": _stop_name(doc, block[-1] + 1),
                "connection_train": (doc.get("connection") or {}).get("train"),
                "unfulfilled": True,
                "status": "issued",
                "note": "standby for the remainder; present at %s"
                        % _stop_name(doc, block[0]),
            })

    # Continuations: legs the train will not operate (termination, absence
    # gap) but the passenger still needs.  These yield vouchers even though
    # they are not seated here.
    for pid, legs in sorted(derived.get("continuation", {}).items()):
        for block in contiguous(legs):
            vouchers.append({
                "voucher_id": "v-%s-%d-%d" % (pid, block[0], block[-1]),
                "pid": pid, "tier": tier_of(derived, pid),
                "legs": block,
                "from_stop": block[0], "from_stop_name": _stop_name(doc, block[0]),
                "to_stop": block[-1] + 1,
                "to_stop_name": _stop_name(doc, block[-1] + 1),
                "connection_train": (doc.get("connection") or {}).get("train"),
                "unfulfilled": True,
                "status": "issued",
                "reason": ("train terminates here" if derived.get("terminate_stop")
                           is not None and block[0] >= derived["terminate_stop"]
                           else "not travelling on this train"),
                "note": "standby for the remainder; present at %s"
                        % _stop_name(doc, block[0]),
            })

    prev_ledger = derived.get("vouchers") or {}
    for v in vouchers:
        old = prev_ledger.get(v["voucher_id"])
        if old:
            v["status"] = old.get("status", "issued")
            if old.get("voucher_state_at"):
                v["voucher_state_at"] = old["voucher_state_at"]

    protection = []
    reasons_by_pid = {r["pid"]: r for r in result["reasons"]}
    for p in doc["passengers"]:
        pid = p["pid"]
        legs = derived["protectable"].get(pid, [])
        if not legs:
            continue
        missing = [l for l in legs if l not in pid_legs.get(pid, set())]
        protection.append({
            "pid": pid,
            "tier": tier_of(derived, pid),
            "ticket": [p["origin"], p["dest"]],
            "protectable_legs": legs,
            "seated_legs": sorted(pid_legs.get(pid, set())),
            "complete": not missing,
            "unprotected_legs": missing,
            "already_run_legs": [l for l in range(p["origin"], p["dest"])
                                 if l < floor and l not in derived["gaps"].get(pid, [])],
        })

    handovers = []
    prev_map = {pid: {int(l): tuple(s) for l, s in per.items() if s is not None}
                for pid, per in derived.get("prev_seat", {}).items()}
    hist_map = {}
    for (pid, leg), rec in derived.get("history", {}).items():
        if rec.get("seat"):
            hist_map.setdefault(pid, {})[int(leg)] = tuple(rec["seat"])
    current = {}
    for jid, per in seatmap.items():
        pid = jid.split("#")[0]
        current.setdefault(pid, {}).update(
            {int(l): tuple(s) for l, s in per.items()})
    for pid in sorted(set(prev_map) | set(current)):
        if pid not in derived["boarded"] and pid not in derived["connections"]:
            continue
        if pid not in derived.get("protectable", {}):
            continue
        now = current.get(pid, {})
        held = dict(hist_map.get(pid, {}))
        held.update(prev_map.get(pid, {}))
        legs = sorted(l for l in set(held) | set(now) if l >= floor)
        last_held = None
        for leg in legs:
            actual = now.get(leg)
            promised = held.get(leg)
            if actual is None:
                continue
            old = last_held if last_held is not None else promised
            if old is None:
                last_held = actual
                continue
            if old == actual:
                last_held = actual
                continue
            graphs = derived["graphs"].get(leg, {})
            reason = "re-seat"
            if tuple(old) not in set(graphs.get("seat_set", ())):
                reason = "seat_withdrawn"
            accepted = leg in derived.get("accepted_stops", {}).get(pid, [])
            handovers.append({
                "pid": pid, "stop": leg, "stop_name": _stop_name(doc, leg),
                "old_seat": list(old), "new_seat": list(actual),
                "reason": reason,
                "boarded": pid in derived["boarded"],
                "status": "pending",
                "requires_acceptance_at": leg,
                "accepted": accepted,
            })
            last_held = actual
    handovers.sort(key=lambda h: (h["stop"], h["pid"]))
    # connection coverage: a used voucher's legs must not appear in any new
    # voucher or protected seat
    used_legs = {pid: set(v) for pid, v in derived.get("excluded_legs", {}).items()}
    duplicate_guards = []
    for v in vouchers:
        overlap = set(v["legs"]) & used_legs.get(v["pid"], set())
        if overlap:
            duplicate_guards.append({"voucher_id": v["voucher_id"],
                                     "pid": v["pid"],
                                     "overlap_used_legs": sorted(overlap)})
    vouchers = [v for v in vouchers
                if not (set(v["legs"]) & used_legs.get(v["pid"], set()))]

    facts = {
        "floor": floor,
        "boarded": sorted(derived["boarded"]),
        "connections": sorted(derived["connections"]),
        "no_ride": sorted(derived["no_ride"]),
        "tickets": {pid: list(v) for pid, v in derived["tickets"].items()},
        "protectable": {pid: v for pid, v in derived["protectable"].items()},
        "gaps": {pid: v for pid, v in derived["gaps"].items()},
        "accepted_stops": derived["accepted_stops"],
        "rejected_stops": derived["rejected_stops"],
        "excluded_legs": derived["excluded_legs"],
        "pins": derived["pinned"],
        "terminate_stop": derived["terminate_stop"],
        "conflicts": derived["conflicts"],
        "duplicate_protection_guards": duplicate_guards,
        "events_applied": derived["events_applied"],
    }

    return {
        "version": version,
        "issued_at": time.time(),
        "based_on_stop": floor,
        "seatmap": {jid: {int(l): list(s) for l, s in per.items()}
                    for jid, per in seatmap.items()},
        "boards": {str(k): v for k, v in boards.items()},
        "per_stop": {str(k): v for k, v in per_stop.items()},
        "history": history,
        "unprotected": rows,
        "vouchers": vouchers,
        "protection": protection,
        "handovers": handovers,
        "metrics": result["metrics"],
        "facts": facts,
        "conflicts": derived["conflicts"],
    }
