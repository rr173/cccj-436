"""Priority-ordered journey seat planner.

``seatmap`` output: ``jid -> {leg: [car, number]}`` over protectable legs only.

Lexicographic objective, highest first:
    boarded-complete, connection-complete, ticketed-complete,
    fewer seat changes (a move counts once per continuous run boundary that
    changes seat), more legs seated.

Hard constraints:
* one occupant per seat per leg; seats must exist on the effective graph;
* wheelchair passengers need an adapted seat on every leg;
* group members sharing a leg: one car, consecutive numbers;
* changes only at allowed change points (first leg, accepted re-seats, and
  forced hand-overs where a pinned seat disappears);
* a locked boarded seat is pinned until the first allowed change point;
* members not riding a leg reserve nothing.
"""

from __future__ import annotations

import itertools
import time

from .model import adapted_seats, sequence, stop_by_seq
from .problem import build_problem, group_units
from .solver_types import SolverError


def seat_tuple(seat):
    return (int(seat[0]), int(seat[1]))


class Planner:
    def __init__(self, doc, derived, budget=5.0, max_nodes=250000,
                 branch_cap=8, domain_cap=10):
        self.doc = doc
        self.derived = derived
        self.seqs = sequence(doc)
        self.graphs = derived["graphs"]
        self.seat_sets = {s: set(g["seat_set"]) for s, g in self.graphs.items()}
        self.adapted = {s: adapted_seats({"seat_set": sorted(v),
                                          "wheelchair": self.graphs[s]["wheelchair"]})
                        for s, v in self.seat_sets.items()}
        self.problem = build_problem(doc, derived)
        self.journeys = {j["jid"]: j for j in self.problem["journeys"]}
        self.units = group_units(self.problem)
        groups = doc.get("groups", {})
        for j in self.journeys.values():
            meta = groups.get(j["group"], {})
            j["adjacent"] = bool(meta.get("adjacent", True)) or j["wheelchair"]
        self._segs = {}
        for j in self.journeys.values():
            j["pin_until"] = self._pin_release_leg(j)
        self.tier_of = {jid: j["tier"] for jid, j in self.journeys.items()}
        # Reserved pins: a boarded/committed passenger's held seat on every
        # leg of its pinned segment cannot be given to any other unit, even
        # when this unit is another boarded passenger.  This is the
        # "commitments are never silently replaced by someone else's reshuffle"
        # guarantee, enforced independently of the search order.
        self.reserved = {}
        for jid, j in self.journeys.items():
            if j["pin"] is None:
                continue
            for (a, b, pinned) in self.segments(j):
                if not pinned:
                    continue
                for leg in range(a, b):
                    self.reserved[(leg, j["pin"])] = jid
        self.budget = budget
        self.max_nodes = max_nodes
        self.branch_cap = branch_cap
        self.domain_cap = domain_cap
        self.nodes = 0
        self.truncated = False
        self.start = time.monotonic()
        self._inter = {}
        self._adapt_inter = {}

    # --- geometry ---------------------------------------------------------
    def seat_sets_range(self, a, b):
        if b <= a + 1:
            return self.seat_sets.get(a, set())
        key = (a, b)
        if key not in self._inter:
            s = set(self.seat_sets[a])
            for leg in range(a + 1, b):
                s &= self.seat_sets[leg]
            self._inter[key] = s
        return self._inter[key]

    def adapted_range(self, a, b):
        if b <= a + 1:
            return self.adapted.get(a, set())
        key = (a, b)
        if key not in self._adapt_inter:
            s = set(self.adapted[a])
            for leg in range(a + 1, b):
                s &= self.adapted[leg]
            self._adapt_inter[key] = s
        return self._adapt_inter[key]

    def seat_ok_everywhere(self, seat, a, b, wheelchair=False):
        if wheelchair and seat not in self.adapted_range(a, b):
            return False
        for leg in range(a, b):
            if seat not in self.seat_sets[leg]:
                return False
        return True

    def segments(self, j):
        """[(start_leg, end_leg_exclusive, pinned)] for one journey."""
        jid = j["jid"]
        if jid in self._segs:
            return self._segs[jid]
        first, end = j["first"], j["end"]
        pin = j["pin"]
        if pin is not None and pin not in self.seat_sets[first]:
            pin = None
            j["pin"] = None
        pin_until = self._pin_release_leg(j)
        bounds = sorted({first, end} | set(j["allowed_changes"]) |
                        ({pin_until} if pin is not None else set()))
        out = []
        a = first
        for b in bounds:
            if b <= a:
                continue
            out.append((a, b, pin is not None and a < pin_until))
            a = b
        segs = out or [(first, end, False)]
        self._segs[jid] = segs
        return segs

    def _segment_of(self, j, leg):
        for seg in self.segments(j):
            if seg[0] <= leg < seg[1]:
                return seg
        raise KeyError((j["jid"], leg))

    def _pin_release_leg(self, j):
        """First leg at which the hard pin may move (``end`` = never)."""
        pin = j["pin"]
        if pin is None:
            return j["first"]
        until = j["end"]
        for leg in j["legs"]:
            if leg not in self.seat_sets or pin not in self.seat_sets[leg]:
                until = leg
                break
        for leg in j["allowed_changes"] + j.get("refused_changes", []):
            if leg > j["first"]:
                until = min(until, leg)
        return until

    def _blocked(self, jid, leg, seat, used):
        owner = self.reserved.get((leg, tuple(seat)))
        if owner is not None and owner != jid:
            return True
        return seat in used.get(leg, ())

    def _blocked_for_unit(self, unit_jids, leg, seat, used):
        """A seat is unavailable if another unit holds it (pin or plan)."""
        owner = self.reserved.get((leg, tuple(seat)))
        if owner is not None and owner not in unit_jids:
            return True
        return seat in used.get(leg, ())

    def _domain(self, j, a, b, pinned, used):
        if pinned:
            seat = tuple(j["pin"])
            if not self.seat_ok_everywhere(seat, a, b, j["wheelchair"]):
                return []
            if any(seat in used.get(leg, ()) for leg in range(a, b)):
                return []
            return [seat]
        base = set(self.seat_sets_range(a, b))
        if j["wheelchair"]:
            base &= self.adapted_range(a, b)
        prev = j["prev"].get(a)
        out = []
        for seat in base:
            if any(self._blocked(j["jid"], leg, seat, used) for leg in range(a, b)):
                continue
            pref = 0 if (prev is not None and tuple(prev) == seat) else 1
            out.append((pref, seat))
        out.sort(key=lambda x: (x[0], x[1][0], x[1][1]))
        return [s for _, s in out]

    # --- journey options --------------------------------------------------
    def _runs(self, j, used):
        segs = self.segments(j)
        doms = []
        for (a, b, pinned) in segs:
            d = self._domain(j, a, b, pinned, used)
            if not d:
                return []
            doms.append(d if pinned else d[: self.domain_cap])
        results = []

        def rec(i, chosen):
            if len(results) >= self.branch_cap:
                return
            if i == len(doms):
                results.append(list(chosen))
                return
            prev = chosen[-1] if chosen else None
            local = doms[i]
            ordered = ([prev] if prev in local else []) + \
                      [s for s in local if s != prev]
            for seat in ordered:
                chosen.append(seat)
                rec(i + 1, chosen)
                chosen.pop()

        rec(0, [])
        return results

    @staticmethod
    def _changes(run):
        return sum(1 for x, y in zip(run, run[1:]) if x != y)

    def _assign(self, j, run):
        out = {}
        for (a, b, _p), seat in zip(self.segments(j), run):
            for leg in range(a, b):
                out[leg] = seat
        return out

    @staticmethod
    def _span(assign_map):
        out = []
        for per in assign_map.values():
            if isinstance(per, dict):
                if all(isinstance(k, int) for k in per):
                    out.extend(per.values())
                else:
                    out.extend(per.values())
            else:
                out.append(per)
        return tuple(sorted(out))

    def journey_options(self, j, used, cap=None):
        prev = j["prev"].get(j["first"])
        out = []
        for run in self._runs(j, used):
            assign = self._assign(j, run)
            changes = self._changes(run)
            seat = assign.get(j["first"])
            if prev is not None and seat is not None and tuple(seat) != tuple(prev):
                changes += 1
            out.append({"assign": assign, "changes": changes})
        out.sort(key=lambda c: (c["changes"], self._span({j["jid"]: c["assign"]})))
        return out[:cap] if cap else out

    # --- unit options -----------------------------------------------------
    def _clash(self, assign, used, assign_map):
        for leg, seat in assign.items():
            if seat in used.get(leg, ()):
                return True
            for per in assign_map.values():
                if per.get(leg) == seat:
                    return True
        return False

    def _unit_options_independent(self, js, used, cap):
        options = [self.journey_options(j, used) for j in js]
        order = sorted(range(len(js)), key=lambda i: (len(options[i]), js[i]["jid"]))
        results = []

        def rec(pos, assign_map, changes):
            if len(results) >= cap or self._out_of_budget():
                return
            if pos == len(order):
                results.append({"assign": dict(assign_map), "changes": changes})
                return
            i = order[pos]
            j = js[i]
            for opt in options[i]:
                if self._clash(opt["assign"], used, assign_map):
                    continue
                assign_map[j["jid"]] = opt["assign"]
                rec(pos + 1, assign_map, changes + opt["changes"])
                del assign_map[j["jid"]]

        rec(0, {}, 0)
        results.sort(key=lambda c: (c["changes"], self._span(c["assign"])))
        return results

    def _unit_options_adjacent(self, js, used, cap):
        """Place an adjacent group segment by segment as consecutive blocks.

        The group's legs are cut into *runs* at every leg where any member may
        change seat (first leg or an accepted stop), or where the journey
        begins/ends.  Inside a run every rider keeps one seat and the riders
        form a single car / consecutive block that exists on every leg of the
        run; a seat taken by another unit, or reserved as a commitment pin, is
        never reused.
        """
        all_legs = {leg for j in js for leg in j["legs"]}
        boundaries = sorted({j["first"] for j in js} | {j["end"] for j in js} |
                            {leg for j in js for leg in j["allowed_changes"]} |
                            {j["pin_until"] for j in js if j.get("pin_until")} |
                            {max(all_legs) + 1})
        runs = []
        for a, b in zip(boundaries, boundaries[1:]):
            if any(leg in all_legs for leg in range(a, b)):
                runs.append((a, b))
        if not runs:
            return []

        def valid_seats(a, b):
            s = set(self.seat_sets.get(a, ()))
            for leg in range(a + 1, b):
                s &= self.seat_sets.get(leg, set())
            return s

        def riders_of(a, b):
            return [j for j in js
                    if any(leg in j["legs"] for leg in range(a, b))]

        def find_block(riders, a, b, fixed, valid):
            ordered = sorted(riders, key=lambda x: x["jid"])
            jids = {j["jid"] for j in ordered}
            for car in sorted({s[0] for s in valid}):
                nums = sorted({s[1] for s in valid if s[0] == car})
                if not nums:
                    continue
                for start in range(nums[0], nums[-1] - len(ordered) + 2):
                    block = [(car, start + k) for k in range(len(ordered))]
                    if any(s not in valid for s in block):
                        continue
                    if any(s not in block for s in fixed.values()):
                        continue
                    if any(self._blocked_for_unit(jids, leg, s, used)
                           for leg in range(a, b) for s in block):
                        continue
                    if any(s in used.get(leg, ()) for leg in range(a, b)
                           for s in block):
                        continue
                    if any(j["wheelchair"] and
                           any(s not in self.adapted.get(leg, set())
                               for leg in range(a, b))
                           for j, s in zip(ordered, block)):
                        continue
                    return ordered, block
            return None, None

        results = []

        def rec(i, seats_prev, assign, changes):
            if len(results) >= cap or self._out_of_budget():
                return
            if i == len(runs):
                results.append({"assign": {jid: dict(per) for jid, per in assign.items()},
                                "changes": changes})
                return
            a, b = runs[i]
            riders = riders_of(a, b)
            valid = valid_seats(a, b)
            if not valid:
                return
            fixed = {}
            for j in riders:
                jid = j["jid"]
                if j["pin"] is not None:
                    (pa, pb, pinned) = self._segment_of(j, a)
                    if pinned:
                        if j["pin"] not in valid:
                            return
                        fixed[jid] = j["pin"]
                        continue
                if jid in seats_prev and a not in j["allowed_changes"] \
                        and seats_prev[jid] in valid:
                    fixed[jid] = seats_prev[jid]
            ordered, block = find_block(riders, a, b, fixed, valid)
            if block is None:
                return
            remaining = [s for s in block if s not in fixed.values()]
            new = [j for j in ordered if j["jid"] not in fixed]
            perms = list(itertools.permutations(remaining)) if new else [()]
            if len(perms) > 24:
                perms = perms[:24]
            for perm in perms:
                mapping = dict(fixed)
                for j, seat in zip(new, perm):
                    mapping[j["jid"]] = seat
                delta = sum(1 for jid, seat in mapping.items()
                            if jid in seats_prev and
                            tuple(seats_prev[jid]) != tuple(seat))
                nxt = {jid: dict(per) for jid, per in assign.items()}
                for jid, seat in mapping.items():
                    for leg in range(a, b):
                        if leg in self.journeys[jid]["legs"]:
                            nxt.setdefault(jid, {})[leg] = seat
                rec(i + 1, mapping, nxt, changes + delta)

        rec(0, {}, {}, 0)
        results.sort(key=lambda c: (c["changes"],
                                    self._span({j: {l: s for l, s in c["assign"][j].items()}
                                                for j in c["assign"]})))
        return results[:cap]

    def unit_options(self, unit, used, cap=None):
        js = [self.journeys[jid] for jid in unit]
        cap = cap or max(self.branch_cap, 12)
        if len(js) == 1:
            return [{"assign": {js[0]["jid"]: o["assign"]}, "changes": o["changes"]}
                    for o in self.journey_options(js[0], used, cap=cap)]
        need_adjacent = any(j["adjacent"] for j in js) and \
            any(len(set(j["legs"]) & set(k["legs"])) > 0
                for j in js for k in js if j is not k)
        if need_adjacent:
            return self._unit_options_adjacent(js, used, cap)
        return self._unit_options_independent(js, used, cap)

    # --- search -----------------------------------------------------------
    def _out_of_budget(self):
        if self.nodes >= self.max_nodes:
            self.truncated = True
            return True
        if time.monotonic() - self.start > self.budget:
            self.truncated = True
            return True
        return False

    def _apply(self, opt, used, plan):
        for jid, per in opt["assign"].items():
            plan[jid] = per
            for leg, seat in per.items():
                used.setdefault(leg, set()).add(seat)

    def _undo(self, opt, used, plan):
        for jid, per in opt["assign"].items():
            plan.pop(jid, None)
            for leg, seat in per.items():
                used.setdefault(leg, set()).discard(seat)

    def _journey_changes(self, j, per):
        changes = 0
        prev = None
        for leg in j["legs"]:
            seat = per.get(leg)
            if seat is not None and prev is not None and seat != prev:
                changes += 1
            if seat is not None:
                prev = seat
        old = j["prev"].get(j["first"])
        if old is not None and per.get(j["first"]) is not None and \
                tuple(per[j["first"]]) != tuple(old):
            changes += 1
        return changes

    def _plan_key(self, plan):
        comp = {0: 0, 1: 0, 2: 0}
        legs = changes = 0
        for jid, per in plan.items():
            j = self.journeys[jid]
            if len(per) == len(j["legs"]):
                comp[j["tier"]] += 1
            legs += len(per)
            changes += self._journey_changes(j, per)
        return (comp[0], comp[1], comp[2], -changes, legs)

    def _bound_remaining(self, plan, start):
        comp = {0: 0, 1: 0, 2: 0}
        legs = changes = 0
        for jid, per in plan.items():
            j = self.journeys[jid]
            if len(per) == len(j["legs"]):
                comp[j["tier"]] += 1
            legs += len(per)
            changes += self._journey_changes(j, per)
        for unit in self.units[start:]:
            for jid in unit:
                if jid in plan:
                    continue
                j = self.journeys[jid]
                comp[j["tier"]] += 1
                legs += len(j["legs"])
        return (comp[0], comp[1], comp[2], -changes, legs)

    def _unit_key(self, unit, idx):
        tier = min(self.tier_of[jid] for jid in unit)
        pinned = any(jid in self.journeys and self.journeys[jid]["pin"] is not None
                     and self.journeys[jid]["tier"] <= 1 for jid in unit)
        legs = sum(len(self.journeys[jid]["legs"]) for jid in unit)
        return (0 if pinned else 1, tier, -len(unit), -legs, idx)

    def greedy(self, cap=6):
        used, plan = {}, {}
        for unit in self.ordered_units:
            opts = self.unit_options(unit, used, cap=cap)
            if opts:
                self._apply(opts[0], used, plan)
        return plan, used

    def search(self, initial):
        used, plan = {}, {}
        if initial:
            for jid, per in initial[0].items():
                self._apply({"assign": {jid: per}}, used, plan)
        best = {jid: dict(per) for jid, per in plan.items()} if plan else {}
        best_key = self._plan_key(best) if best else (-1, -1, -1, 0, 0)
        # reset the live plan for the DFS
        used, plan = {}, {}

        def rec(i):
            nonlocal best, best_key
            if self._out_of_budget():
                return
            if i == len(self.units):
                key = self._plan_key(plan)
                if key > best_key:
                    best_key = key
                    best = {jid: dict(per) for jid, per in plan.items()}
                return
            if self._bound_remaining(plan, i) < best_key:
                return
            unit = self.units[i]
            opts = self.unit_options(unit, used)
            for opt in opts:
                self.nodes += 1
                self._apply(opt, used, plan)
                rec(i + 1)
                self._undo(opt, used, plan)
            rec(i + 1)

        rec(0)
        return best

    # --- fill / repair ----------------------------------------------------
    def fill(self, plan):
        used = {}
        for jid, per in plan.items():
            for leg, seat in per.items():
                used.setdefault(leg, set()).add(seat)
        for unit in self.units:
            if all(jid in plan and len(plan[jid]) == len(self.journeys[jid]["legs"])
                   for jid in unit):
                continue
            opts = self.unit_options(unit, used)
            if opts:
                self._apply(opts[0], used, plan)
                continue
            for jid in unit:
                if jid in plan:
                    continue
                per = self._partial(jid, used)
                if per:
                    plan[jid] = per
                    for leg, seat in per.items():
                        used.setdefault(leg, set()).add(seat)
        return plan

    def _partial(self, jid, used):
        j = self.journeys[jid]
        per = {}
        for (a, b, pinned) in self.segments(j):
            dom = self._domain(j, a, b, pinned, used)
            if not dom:
                continue
            seat = dom[0]
            for leg in range(a, b):
                per[leg] = seat
                used.setdefault(leg, set()).add(seat)
        return per

    def violations(self, plan):
        issues = []
        occupied = {}
        for jid in sorted(plan):
            j = self.journeys[jid]
            for leg, seat in sorted(plan[jid].items()):
                seat = tuple(seat)
                if seat not in self.seat_sets.get(leg, set()):
                    issues.append(["seat_absent", jid, leg])
                elif j["wheelchair"] and seat not in self.adapted.get(leg, set()):
                    issues.append(["wheelchair_seat", jid, leg])
                elif (leg, seat) in occupied:
                    issues.append(["double_booked", jid, leg, occupied[(leg, seat)]])
                else:
                    occupied[(leg, seat)] = jid
        groups = self.doc.get("groups", {})
        by_group = {}
        for j in self.journeys.values():
            by_group.setdefault(j["group"], []).append(j)
        for gid, js in by_group.items():
            if len(js) < 2:
                continue
            need = groups.get(gid, {}).get("adjacent", True) or \
                any(j["wheelchair"] for j in js)
            if not need:
                continue
            for leg in self.seqs[:-1]:
                riding = [j["jid"] for j in js
                          if j["jid"] in plan and leg in plan[j["jid"]]]
                if len(riding) < 2:
                    continue
                seats = [tuple(plan[jid][leg]) for jid in riding]
                if len({s[0] for s in seats}) != 1:
                    issues.append(["group_not_same_car", gid, leg, riding])
                else:
                    nums = sorted(s[1] for s in seats)
                    if nums[-1] - nums[0] != len(riding) - 1:
                        issues.append(["group_not_adjacent", gid, leg, riding])
        for jid, per in plan.items():
            j = self.journeys[jid]
            allowed = set(j["allowed_changes"])
            prev = None
            for leg in j["legs"]:
                seat = per.get(leg)
                if seat is None:
                    prev = None
                    continue
                if prev is not None and seat != prev and leg not in allowed:
                    issues.append(["unaccepted_change", jid, leg])
                prev = seat
            if j["pin"] is not None:
                later_allowed = [c for c in allowed if c > j["first"]]
                hold_until = min(later_allowed) if later_allowed else j["end"]
                for leg in j["legs"]:
                    if leg >= hold_until:
                        break
                    if leg in per and tuple(per[leg]) != j["pin"]:
                        issues.append(["pin_replaced", jid, leg])
        return issues

    def repair(self, plan):
        for issue in self.violations(plan):
            kind, who, leg = issue[0], issue[1], issue[2]
            if kind in ("seat_absent", "wheelchair_seat", "double_booked",
                        "unaccepted_change", "pin_replaced"):
                plan[who].pop(leg, None)
            elif kind in ("group_not_same_car", "group_not_adjacent"):
                for jid in issue[3]:
                    plan.get(jid, {}).pop(leg, None)
        for jid in list(plan):
            if not plan[jid]:
                del plan[jid]
        return plan

    def reasons(self, plan):
        out = []
        for j in sorted(self.journeys.values(), key=lambda x: (x["tier"], x["pid"])):
            per = plan.get(j["jid"], {})
            missing = [l for l in j["legs"] if l not in per]
            if not missing:
                continue
            out.append({"pid": j["pid"], "journey": j["jid"],
                        "tier": j["tier"], "journey_legs": j["legs"],
                        "unprotected_legs": missing,
                        "earliest_unprotected_leg": missing[0],
                        "boarded": j["boarded"],
                        "connection": j["connection"]})
        return out

    def metrics(self, plan):
        comp = {0: 0, 1: 0, 2: 0}
        changes = legs = 0
        for jid, per in plan.items():
            j = self.journeys[jid]
            if len(per) == len(j["legs"]):
                comp[j["tier"]] += 1
            legs += len(per)
            changes += self._journey_changes(j, per)
        return {"boarded_complete": comp[0], "connection_complete": comp[1],
                "ticketed_complete": comp[2], "journeys_seated": len(plan),
                "legs_seated": legs, "seat_changes": changes,
                "search_nodes": self.nodes, "search_truncated": self.truncated}

    def run(self):
        if not self.journeys:
            return {"seatmap": {}, "metrics": self.metrics({}), "reasons": []}
        self.ordered_units = [u for _, u in sorted(
            ((self._unit_key(u, i), u) for i, u in enumerate(self.units)),
            key=lambda x: x[0])]
        initial = self.greedy()
        plan = self.search(initial)
        plan = self.repair(plan)
        plan = self.fill(plan)
        plan = self.repair(plan)
        seatmap = {}
        for jid, per in plan.items():
            if not per:
                continue
            seatmap[jid] = {int(l): list(s) for l, s in sorted(per.items())}
        return {"seatmap": seatmap,
                "metrics": self.metrics({jid: {int(l): tuple(s) for l, s in per.items()}
                                         for jid, per in seatmap.items()}),
                "reasons": self.reasons({jid: {int(l): tuple(s) for l, s in per.items()}
                                         for jid, per in seatmap.items()})}
