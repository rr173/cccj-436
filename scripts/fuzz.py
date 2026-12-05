"""Randomised property test: invariants must hold after every event batch."""

import json
import os
import random
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from railguard.service import RailService
from data.samples import train_a, train_b


def check(doc, plan, derived_floor):
    seat_sets = {}
    wc = {}
    for st in doc["stops"][:-1]:
        seat_sets[st["seq"]] = {tuple(s) for s in st["seat_graph"]["seat_set"]}
        wc[st["seq"]] = st["seat_graph"].get("wheelchair", {})
    problems = []
    occupied = {}
    for jid, per in plan["seatmap"].items():
        pid = jid.split("#")[0]
        for leg, seat in per.items():
            leg, seat = int(leg), tuple(seat)
            if leg < derived_floor:
                problems.append(("planned_past_leg", jid, leg))
            if seat not in seat_sets.get(leg, set()):
                problems.append(("absent", jid, leg, seat))
            if (leg, seat) in occupied:
                problems.append(("double", jid, leg, occupied[(leg, seat)]))
            occupied[(leg, seat)] = jid
    # group adjacency for any group with >=2 riders on a leg
    groups = {}
    for p in doc["passengers"]:
        groups.setdefault(p["group"], set()).add(p["pid"])
    for gid, pids in groups.items():
        for leg in seat_sets:
            riders = [(jid, per[leg]) for jid, per in plan["seatmap"].items()
                      if jid.split("#")[0] in pids and leg in per]
            if len(riders) < 2:
                continue
            seats = sorted(seats for _, seats in riders)
            if len({s[0] for s in seats}) != 1:
                problems.append(("group_car", gid, leg))
            nums = sorted(s[1] for s in seats)
            if nums[-1] - nums[0] != len(riders) - 1:
                problems.append(("group_adj", gid, leg))
    return problems


def run(seed, doc_factory, steps=12):
    rng = random.Random(seed)
    root = tempfile.mkdtemp()
    svc = RailService(root)
    doc = doc_factory()
    svc.create(doc)
    pids = [p["pid"] for p in doc["passengers"]]
    seqs = [s["seq"] for s in doc["stops"]]
    seatsets = {st["seq"]: [tuple(s) for s in st["seat_graph"]["seat_set"]]
                for st in doc["stops"][:-1]}
    for _ in range(steps):
        plan = svc.snapshot(doc["doc_id"])["plan"]
        floor = plan["facts"]["floor"]
        kind = rng.choice(["station_confirm", "absence", "seat_accept",
                           "seat_reject", "repair", "arrive", "connection_consume",
                           "release"])
        ev = {"kind": kind, "pid": rng.choice(pids)}
        future = [s for s in seqs[:-1] if s >= floor]
        ev["stop"] = rng.choice(future) if future else seqs[-1]
        if kind == "repair":
            leg = ev["stop"] if ev["stop"] in seatsets else seqs[0]
            avail = seatsets.get(leg) or [(1, 1)]
            ev["seat"] = list(rng.choice(avail))
        if kind in ("station_confirm", "seat_accept"):
            p = next(x for x in doc["passengers"] if x["pid"] == ev["pid"])
            if not (p["origin"] <= ev["stop"] < p["dest"]):
                continue
        if kind == "connection_consume":
            ev["legs"] = [ev["stop"]] if ev["stop"] in seqs[:-1] else []
            if not ev["legs"]:
                continue
        try:
            svc.submit(doc["doc_id"], [ev])
        except Exception as exc:  # service rejects; not an invariant failure
            if exc.__class__.__name__ not in ("ServiceError",):
                raise
            continue
        plan = svc.snapshot(doc["doc_id"])["plan"]
        problems = check(doc, plan, plan["facts"]["floor"])
        if problems:
            print("seed", seed, "event", ev)
            print("problems", problems[:10])
            return False
        # restart must reproduce the same seatmap
        svc2 = RailService(root)
        p2 = svc2.snapshot(doc["doc_id"])["plan"]
        if p2["seatmap"] != plan["seatmap"]:
            print("seed", seed, "restart mismatch")
            return False
    shutil.rmtree(root, ignore_errors=True)
    return True


if __name__ == "__main__":
    failures = 0
    for seed in range(40):
        factory = train_a if seed % 2 == 0 else train_b
        if not run(seed, factory):
            failures += 1
    print("failures:", failures)
    sys.exit(1 if failures else 0)
