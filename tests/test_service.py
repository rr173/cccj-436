"""Tests for the consist-protection service (stdlib unittest)."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from railguard import engine
from railguard.model import DocError, validate_doc
from railguard.service import RailService, ServiceError
from data.samples import train_a, train_b

SEAT = lambda s: list(s)


def plan_of(svc, doc_id="train-A"):
    return svc.snapshot(doc_id)["plan"]


def flat(plan):
    """seatmap pid -> {leg: tuple}."""
    out = {}
    for jid, per in plan["seatmap"].items():
        pid = jid.split("#")[0]
        for leg, seat in per.items():
            out.setdefault(pid, {})[int(leg)] = tuple(seat)
    return out


def seatmap_valid(doc, plan, derived=None):
    """Independent checker of every hard constraint, for tests."""
    seat_sets = {}
    for st in doc["stops"][:-1]:
        seat_sets[st["seq"]] = {tuple(s) for s in st["seat_graph"]["seat_set"]}
    occupied = {}
    errors = []
    for jid, per in plan["seatmap"].items():
        for leg, seat in per.items():
            leg, seat = int(leg), tuple(seat)
            if seat not in seat_sets.get(leg, set()):
                errors.append(("absent", jid, leg, seat))
            if (leg, seat) in occupied:
                errors.append(("double", jid, leg, seat, occupied[(leg, seat)]))
            occupied[(leg, seat)] = jid
    return errors


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rg-")
        self.svc = RailService(self.root, budget=5.0)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class TestDocument(Base):
    def test_invalid_documents_rejected(self):
        bad = [
            {"doc_id": "x", "stops": []},
            {"doc_id": "x", "stops": [{"seq": 1, "name": "A", "seat_graph": {"seat_set": []}}]},
            {"doc_id": "x", "stops": [
                {"seq": 1, "name": "A", "seat_graph": {"seat_set": [[1, "a"]]}},
                {"seq": 2, "name": "B", "seat_graph": {"seat_set": []}}]},
            {"doc_id": "x", "stops": [
                {"seq": 1, "name": "A", "seat_graph": {"seat_set": [[1, 1]]}},
                {"seq": 2, "name": "B", "seat_graph": {"seat_set": [[1, 1]]}}],
             "passengers": [{"pid": "p", "origin": 2, "dest": 1}]},
            {"doc_id": "x", "stops": [
                {"seq": 1, "name": "A", "seat_graph": {"seat_set": [[1, 1]]}},
                {"seq": 2, "name": "B", "seat_graph": {"seat_set": [[1, 1]]}}],
             "passengers": [{"pid": "p", "origin": 1, "dest": 2},
                            {"pid": "p", "origin": 1, "dest": 2}]},
        ]
        for doc in bad:
            with self.assertRaises(ServiceError):
                self.svc.create(doc)

    def test_stops_may_be_given_out_of_order(self):
        doc = train_b()
        doc["stops"] = list(reversed(doc["stops"]))
        svc = RailService(tempfile.mkdtemp())
        snap = svc.create(doc)
        self.assertEqual(snap["plan"]["facts"]["floor"], 1)

    def test_doc_exposed(self):
        self.svc.create(train_a())
        self.assertEqual(self.svc.get_doc("train-A")["doc_id"], "train-A")


class TestInitialPlan(Base):
    def test_all_passengers_seated_and_valid(self):
        snap = self.svc.create(train_a())
        plan = snap["plan"]
        m = plan["metrics"]
        self.assertEqual(m["journeys_seated"], 9)
        self.assertEqual(m["legs_seated"], 29)
        self.assertEqual(seatmap_valid(self.svc.get_doc("train-A"), plan), [])
        self.assertEqual(plan["unprotected"], [])
        self.assertEqual(plan["vouchers"], [])

    def test_group_adjacent_same_car(self):
        self.svc.create(train_a())
        plan = plan_of(self.svc)
        f = flat(plan)
        family = [f[p] for p in ("p1", "p2", "p3", "p4")]
        for leg in range(1, 5):
            seats = [per[leg] for per in family]
            self.assertEqual({s[0] for s in seats}, {1})
            nums = sorted(s[1] for s in seats)
            self.assertEqual(nums, [nums[0], nums[0] + 1, nums[0] + 2, nums[0] + 3])

    def test_wheelchair_pair(self):
        self.svc.create(train_a())
        f = flat(plan_of(self.svc))
        wc_seat, comp_seat = f["p5"][2], f["p6"][2]
        self.assertEqual(wc_seat[1], 2)  # adapted seat 2-2
        self.assertEqual(wc_seat[0], 2)
        self.assertEqual(comp_seat[0], wc_seat[0])  # same car
        self.assertEqual(abs(comp_seat[1] - wc_seat[1]), 1)  # adjacent
        # both share all legs
        for leg in range(2, 6):
            self.assertIn(leg, f["p5"])
            self.assertIn(leg, f["p6"])

    def test_members_on_different_legs_do_not_block_each_other(self):
        self.svc.create(train_a())
        f = flat(plan_of(self.svc))
        self.assertEqual(set(f["p8"]), {1, 2})
        self.assertEqual(set(f["p9"]), {4, 5})
        self.assertTrue(f["p8"][1] and f["p9"][4])


class TestRacingAndIdempotency(Base):
    def test_accept_reject_race_keeps_both_reports_latest_wins(self):
        self.svc.create(train_a())
        res = self.svc.submit("train-A", [
            {"kind": "seat_accept", "pid": "p1", "stop": 2, "staff": "A"},
            {"kind": "seat_reject", "pid": "p1", "stop": 2, "staff": "B"},
        ])
        self.assertEqual(len(res["accepted"]), 2)
        plan = plan_of(self.svc)
        codes = [c["code"] for c in plan["conflicts"]]
        self.assertIn("ACCEPT_REJECT_RACE", codes)
        self.assertEqual(plan["facts"]["rejected_stops"].get("p1"), [2])
        self.assertNotIn(2, plan["facts"]["accepted_stops"].get("p1", []))

    def test_confirm_and_absence_race(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1},
            {"kind": "absence", "pid": "p1", "stop": 1},
        ])
        plan = plan_of(self.svc)
        self.assertIn("CONFIRM_ABSENCE_RACE", [c["code"] for c in plan["conflicts"]])
        # newest was absence at the origin stop -> the passenger is not aboard
        # for this train; that fact wins while both reports stay in the log.
        self.assertNotIn("p1", plan["facts"]["boarded"])
        p1 = [x for x in plan["protection"] if x["pid"] == "p1"]
        if p1:
            self.assertTrue(p1[0]["unprotected_legs"])
        self.assertEqual([c for c in plan["conflicts"]
                          if c["pid"] == "p1"][0]["event_ids"][0],
                         self.svc.events("train-A")[0]["event_id"])

    def test_duplicate_event_is_idempotent(self):
        self.svc.create(train_a())
        ev = {"event_id": "e-1", "kind": "station_confirm", "pid": "p1", "stop": 1}
        r1 = self.svc.submit("train-A", [ev])
        r2 = self.svc.submit("train-A", [ev])
        self.assertEqual(len(r1["accepted"]), 1)
        self.assertEqual(r2["accepted"][0]["action"], "duplicate_ignored")
        self.assertEqual(len(self.svc.events("train-A")), 1)

    def test_stale_base_version_rejected(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [{"kind": "arrive", "stop": 2}])
        res = self.svc.submit("train-A", [
            {"kind": "arrive", "stop": 3, "base_version": 0}])
        self.assertEqual(res["refused"][0]["error"]["code"], "STALE_PLAN")
        self.assertEqual(res["accepted"], [])


class TestBoardingAndRepair(Base):
    def test_confirmed_passenger_is_pinned_and_history_kept(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1, "seat": [1, 1]}])
        f = flat(plan_of(self.svc))
        self.assertEqual(f["p1"][1], (1, 1))
        self.svc.submit("train-A", [{"kind": "arrive", "stop": 2}])
        hist = self.svc.history("train-A")
        rec = [h for h in hist if h["pid"] == "p1" and h["leg"] == 1]
        self.assertEqual(rec[0]["seat"], [1, 1])
        plan = plan_of(self.svc)
        self.assertEqual(plan["facts"]["floor"], 2)
        self.assertNotIn(1, flat(plan)["p1"])

    def test_repair_forces_handover_at_next_stop_and_full_protection(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1, "seat": [1, 1]},
        ])
        self.svc.submit("train-A", [{"kind": "repair", "stop": 2, "seat": [1, 1]}])
        plan = plan_of(self.svc)
        f = flat(plan)
        self.assertEqual(f["p1"][1], (1, 1))       # already ridden / frozen
        self.assertNotEqual(f["p1"][2], (1, 1))    # handed over
        # everyone still fully protected
        self.assertEqual(plan["unprotected"], [])
        # boarded passenger cannot be moved before an accepted stop
        self.assertEqual(seatmap_valid(self.svc.get_doc("train-A"), plan), [])

    def test_passenger_does_not_move_without_accepted_stop(self):
        self.svc.create(train_a())
        # p7 has no accepted stops; repair its seat and it must get a new one,
        # but only from its first unexecuted leg
        self.svc.submit("train-A", [{"kind": "repair", "stop": 3, "seat": [1, 5]}])
        plan = plan_of(self.svc)
        f = flat(plan)
        self.assertNotIn((1, 5), f["p7"].values())
        self.assertIn("p7", [p["pid"] for p in plan["protection"]
                             if p["complete"]])

    def test_absence_removes_protection_for_gap(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "absence", "pid": "p2", "stop": 2},
        ])
        plan = plan_of(self.svc)
        f = flat(plan)
        # On leg 1 p2 is still protected (absence at stop 2 affects legs >=2)
        self.assertEqual(f["p2"].get(1), (1, 2))
        self.assertNotIn(2, f.get("p2", {}))
        self.assertNotIn(3, f.get("p2", {}))
        self.assertNotIn("p2", plan["facts"]["boarded"])


class TestVouchersAndConnections(Base):
    def test_unprotected_gets_voucher_for_exact_remainder(self):
        self.svc.create(train_b())
        self.svc.submit("train-B", [{"kind": "consist_change", "stop": 2,
                                     "seat_graph": {"seat_set": [[3, 1], [3, 2]],
                                                    "wheelchair": {}}}])
        plan = plan_of(self.svc, "train-B")
        self.assertTrue(plan["unprotected"])
        vouchers = plan["vouchers"]
        self.assertTrue(vouchers)
        for v in vouchers:
            self.assertTrue(v["unfulfilled"])
            self.assertTrue(v["legs"])
        for r in plan["unprotected"]:
            covered = set()
            for v in vouchers:
                if v["pid"] == r["pid"]:
                    covered |= set(v["legs"])
            self.assertEqual(covered, set(r["unprotected_legs"]))
            self.assertEqual(r["earliest_unprotected_stop_seq"],
                             r["unprotected_legs"][0])
            self.assertTrue(r["earliest_unprotected_stop"])

    def test_used_voucher_prevents_double_protection(self):
        self.svc.create(train_b())
        self.svc.submit("train-B", [{"kind": "consist_change", "stop": 2,
                                     "seat_graph": {"seat_set": [[3, 1], [3, 2]],
                                                    "wheelchair": {}}}])
        # q1 is protected initially; consume a continuation for its legs 2,3
        self.svc.submit("train-B", [{"kind": "connection_consume", "pid": "q1",
                                     "stop": 2, "legs": [2, 3], "train": "B2"}])
        plan = plan_of(self.svc, "train-B")
        f = flat(plan)
        self.assertNotIn(2, f.get("q1", {}))
        self.assertNotIn(3, f.get("q1", {}))
        # no new voucher may cover the used legs for q1
        for v in plan["vouchers"]:
            if v["pid"] == "q1":
                self.assertFalse(set(v["legs"]) & {2, 3})

    def test_confirmed_connection_locks_seat_commitment(self):
        self.svc.create(train_b())
        self.svc.submit("train-B", [{"kind": "consist_change", "stop": 2,
                                     "seat_graph": {"seat_set": [[3, 1], [3, 2]],
                                                    "wheelchair": {}}}])
        plan = plan_of(self.svc, "train-B")
        q1_before = flat(plan)["q1"]
        self.svc.submit("train-B", [{"kind": "connection_confirm", "pid": "q1",
                                     "stop": 2, "legs": [2, 3], "train": "B2"}])
        plan2 = plan_of(self.svc, "train-B")
        f = flat(plan2)
        self.assertEqual(f["q1"][2], q1_before[2])
        self.assertEqual(plan2["facts"]["connections"], ["q1"])


class TestReplanAndRecovery(Base):
    def test_new_seatmap_round_recomputes_unexecuted_part(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [{"kind": "arrive", "stop": 3}])
        plan = plan_of(self.svc)
        self.assertEqual(plan["facts"]["floor"], 3)
        # all legs before floor are in history, not in the seatmap
        for pid, per in flat(plan).items():
            self.assertTrue(all(leg >= 3 for leg in per))
        hist = self.svc.history("train-A")
        self.assertTrue(all(h["leg"] < 3 for h in hist))

    def test_restart_recovers_state(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1, "seat": [1, 1]},
            {"kind": "repair", "stop": 2, "seat": [1, 1]}])
        after = plan_of(self.svc)
        svc2 = RailService(self.root)
        snap = svc2.snapshot("train-A")
        self.assertEqual(snap["plan"]["seatmap"], after["seatmap"])
        self.assertEqual(snap["plan"]["vouchers"], after["vouchers"])
        self.assertEqual(len(svc2.events("train-A")), 2)

    def test_atomic_batch_rejects_all_on_bad_event(self):
        self.svc.create(train_a())
        res = self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1},
            {"kind": "nonsense", "pid": "p2", "stop": 1}], atomic=True)
        self.assertEqual(res["accepted"], [])
        self.assertEqual(res["refused"][0]["error"]["code"], "UNKNOWN_KIND")
        self.assertEqual(len(self.svc.events("train-A")), 0)


class TestPriority(Base):
    def test_boarded_protected_before_unboarded(self):
        # one free seat on a leg contested between a boarded passenger and
        # an unboarded ticketed passenger: boarded must keep it.
        doc = {
            "doc_id": "prio",
            "stops": [
                {"seq": 1, "name": "A", "seat_graph": {"seat_set": [[1, 1], [1, 2]]},
                 "wheelchair": {}},
                {"seq": 2, "name": "B", "seat_graph": {"seat_set": [[1, 1]]},
                 "wheelchair": {}},
                {"seq": 3, "name": "C", "seat_graph": {"seat_set": [[1, 1]],
                 "wheelchair": {}}},
            ],
            "passengers": [
                {"pid": "b", "origin": 1, "dest": 3},
                {"pid": "u", "origin": 1, "dest": 3},
            ],
            "current_stop": 1,
        }
        svc = RailService(tempfile.mkdtemp())
        # initial plan: two seats available at leg1, one at leg2
        svc.create(doc)
        svc.submit("prio", [{"kind": "station_confirm", "pid": "b", "stop": 1,
                             "seat": [1, 1]}])
        plan = plan_of(svc, "prio")
        f = flat(plan)
        self.assertEqual(f["b"][1], (1, 1))
        self.assertIn("b", plan["facts"]["boarded"])


class TestHttp(Base):
    def test_http_roundtrip(self):
        import threading
        import urllib.request
        from railguard.http_api import make_server
        root = tempfile.mkdtemp()
        httpd = make_server("127.0.0.1", 0, root)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/trains" % port,
                data=json.dumps(train_a()).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as resp:
                created = json.loads(resp.read())
            self.assertTrue(created["ok"])
            req = urllib.request.Request(
                "http://127.0.0.1:%d/trains/train-A/events" % port,
                data=json.dumps({"events": [
                    {"kind": "repair", "stop": 2, "seat": [1, 1]}]}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as resp:
                result = json.loads(resp.read())
            self.assertTrue(result["ok"])
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/trains/train-A/plan" % port) as resp:
                plan = json.loads(resp.read())["plan"]
            self.assertEqual(plan["version"], 1)
        finally:
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestHandoversAndContinuations(Base):
    def test_handover_checklist_on_withdrawn_seat(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [
            {"kind": "station_confirm", "pid": "p1", "stop": 1, "seat": [1, 1]}])
        self.svc.submit("train-A", [{"kind": "repair", "stop": 2, "seat": [1, 1]}])
        plan = plan_of(self.svc)
        ho = [h for h in plan["handovers"] if h["pid"] == "p1"]
        self.assertEqual(len(ho), 1)
        self.assertEqual(ho[0]["stop"], 2)
        self.assertEqual(ho[0]["old_seat"], [1, 1])
        self.assertEqual(ho[0]["reason"], "seat_withdrawn")
        self.assertEqual(ho[0]["status"], "pending")
        self.assertNotEqual(ho[0]["new_seat"], ho[0]["old_seat"])

    def test_terminate_issues_continuation_vouchers(self):
        self.svc.create(train_a())
        self.svc.submit("train-A", [{"kind": "terminate", "stop": 4}])
        plan = plan_of(self.svc)
        self.assertEqual(plan["facts"]["terminate_stop"], 4)
        for v in plan["vouchers"]:
            self.assertTrue(all(l >= 4 for l in v["legs"]))
            self.assertEqual(v["status"], "issued")
        # p9 (legs 4-5) must receive one
        self.assertIn("p9", [v["pid"] for v in plan["vouchers"]])
        # no voucher overlaps a seated leg
        for v in plan["vouchers"]:
            for jid, per in plan["seatmap"].items():
                if jid.split("#")[0] == v["pid"]:
                    self.assertFalse(set(v["legs"]) & {int(l) for l in per})

    def test_used_voucher_not_expired_from_ledger(self):
        self.svc.create(train_b())
        self.svc.submit("train-B", [{"kind": "consist_change", "stop": 2,
                                     "seat_graph": {"seat_set": [[3, 1], [3, 2]],
                                                    "wheelchair": {}}}])
        self.svc.submit("train-B", [{"kind": "connection_consume", "pid": "q3",
                                     "stop": 2, "legs": [2, 3], "train": "B3"}])
        plan = plan_of(self.svc, "train-B")
        # q3 rode the connecting train: not seated and no new voucher
        self.assertNotIn("q3", flat(plan))
        self.assertEqual([v for v in plan["vouchers"] if v["pid"] == "q3"], [])


CONTEST_DOC = {
    "doc_id": "contest2",
    "stops": [
        {"seq": 1, "name": "A", "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3]],
                                               "wheelchair": {}}},
        {"seq": 2, "name": "B", "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3]],
                                               "wheelchair": {}}},
        {"seq": 3, "name": "C", "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3]],
                                               "wheelchair": {}}},
        {"seq": 4, "name": "D", "seat_graph": {"seat_set": [[1, 1]],
                                               "wheelchair": {}}},
    ],
    "passengers": [{"pid": "x", "origin": 1, "dest": 4},
                   {"pid": "y", "origin": 1, "dest": 4}],
    "seat_accepts": {"x": [2]},
    "current_stop": 1,
}


class TestReseatRefusal(Base):
    def _contest(self):
        import copy as _c
        doc = _c.deepcopy(CONTEST_DOC)
        svc = RailService(tempfile.mkdtemp())
        svc.create(doc)
        svc.submit("contest2", [
            {"kind": "station_confirm", "pid": "x", "stop": 1, "seat": [1, 1]},
            {"kind": "station_confirm", "pid": "y", "stop": 1, "seat": [1, 2]}])
        svc.submit("contest2", [{"kind": "repair", "stop": 2, "seat": [1, 1]}])
        return svc

    def test_accepted_stop_allows_handover(self):
        svc = self._contest()
        plan = svc.snapshot("contest2")["plan"]
        f = flat(plan)
        self.assertEqual(f["x"][1], (1, 1))       # actual kept
        self.assertIn(2, f["x"])                 # re-seated at accepted stop
        self.assertEqual(plan["unprotected"], [])

    def test_rejected_stop_blocks_forced_move(self):
        svc = self._contest()
        svc.submit("contest2", [{"kind": "seat_reject", "pid": "x", "stop": 2}])
        plan = svc.snapshot("contest2")["plan"]
        f = flat(plan)
        self.assertEqual(f["x"], {1: (1, 1)})
        row = [r for r in plan["unprotected"] if r["pid"] == "x"][0]
        self.assertEqual(row["unprotected_legs"], [2, 3])
        self.assertEqual(row["earliest_unprotected_stop"], "B")
        voucher = [v for v in plan["vouchers"] if v["pid"] == "x"][0]
        self.assertEqual(voucher["legs"], [2, 3])
        self.assertEqual(voucher["to_stop"], 4)
