"""Tests for the meal booking and handover verification feature.

Covers the rules from the task spec:

* ingredient lots with allergen labels and finished product batches with
  all ingredient lots, dish, count, train and inclusive claim window;
* the acceptance-order greedy confirmation/waitlist rebuild with joint
  capacity feasibility (bipartite matching), re-arrangeable unhanded
  portions and one-portion-one-order;
* allergen / dish / stop-window / train compatibility;
* handover only at the current serving stop for a confirmed order, with the
  actual batch checked against the order and the look-ahead guard that every
  other confirmed order stays fulfillable;
* cancellation, station advance with expiry of passed uncollected orders,
  restock and recall (stock exit, immediate list rebuild, preserved receipts
  findable by recalled lot, no re-queue of issued meals);
* request-number idempotency (replay returns the original result, reused
  number with changed content is refused), restart durability and a
  concurrency burst; plus an HTTP roundtrip.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from railguard.http_api import make_server
from railguard.meals import (
    ORDER_CANCELLED, ORDER_CONFIRMED, ORDER_DELIVERED, ORDER_EXPIRED,
    ORDER_WAITLISTED, MealError, MealService)


def req(num, **extra):
    body = {"request_id": "REQ-%04d" % num}
    body.update(extra)
    return body


class MealBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rg-meal-")
        self.svc = MealService(self.root)
        self._n = 0

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def nid(self):
        self._n += 1
        return self._n

    # -- builders ---------------------------------------------------------
    def add_train(self, train_id="T901", stops=None):
        if stops is None:
            stops = [{"seq": 1, "name": "昆明"},
                     {"seq": 2, "name": "大理"},
                     {"seq": 3, "name": "丽江"}]
        return self.svc.register_train(
            req(self.nid(), train_id=train_id, stops=stops))["train"]

    def add_ingredient(self, lot_no="LOT-RICE", allergens=None, name=None):
        body = req(self.nid(), lot_no=lot_no,
                   allergens=[] if allergens is None else allergens)
        if name:
            body["name"] = name
        return self.svc.register_ingredient(body)["ingredient"]

    def add_product(self, batch_no="PB-GF", meal="无麸质餐",
                    lots=("LOT-RICE",), prepared=1, train_id="T901",
                    start="昆明", end="丽江", start_seq=None, end_seq=None):
        body = req(self.nid(), batch_no=batch_no, meal=meal, train_id=train_id,
                   ingredient_lots=list(lots), prepared=prepared)
        if start_seq is not None:
            body["start_seq"] = start_seq
            body["end_seq"] = end_seq
        else:
            body["start_station"] = start
            body["end_station"] = end
        return self.svc.register_product(body)["product"]

    def add_order(self, oid=None, train_id="T901", pickup="昆明",
                  meals=("无麸质餐",), avoid=(), order_id=None, **extra):
        if order_id is None:
            order_id = oid
        body = req(self.nid(), train_id=train_id, pickup_station=pickup,
                   acceptable_meals=list(meals), avoid_allergens=list(avoid))
        if order_id is not None:
            body["order_id"] = order_id
        body.update(extra)
        return self.svc.create_order(body)["order"]

    def serve(self, train_id="T901", station="昆明", seq=None):
        body = req(self.nid(), train_id=train_id)
        body["seq" if seq is not None else "station"] = \
            seq if seq is not None else station
        return self.svc.set_serving_station(body)

    def handover(self, order_id, batch_no, station=None):
        body = req(self.nid(), order_id=order_id, batch_no=batch_no)
        if station is not None:
            body["station"] = station
        return self.svc.handover(body)

    def cancel(self, order_id, reason=None):
        body = req(self.nid(), order_id=order_id)
        if reason:
            body["reason"] = reason
        return self.svc.cancel_order(body)

    def recall(self, lot_no, reason="supplier recall"):
        return self.svc.recall_ingredient(
            req(self.nid(), lot_no=lot_no, reason=reason))

    def expect_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(MealError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code,
                         "expected %s got %s: %s"
                         % (code, cm.exception.code, cm.exception.message))
        return cm.exception

    def plan(self, train_id="T901"):
        return self.svc.get_train(train_id)["plan"]


class TestRegistration(MealBase):
    def test_train_stops_validated_and_re_register_idempotent_shape(self):
        self.add_train()
        self.expect_code("DUP_STOP_SEQ", self.svc.register_train,
                         req(self.nid(), train_id="T2", stops=[
                             {"seq": 1, "name": "A"},
                             {"seq": 1, "name": "B"}]))
        self.expect_code("DUP_STOP_NAME", self.svc.register_train,
                         req(self.nid(), train_id="T2", stops=[
                             {"seq": 1, "name": "A"},
                             {"seq": 2, "name": "A"}]))
        self.expect_code("BAD_STOP_ORDER", self.svc.register_train,
                         req(self.nid(), train_id="T2", stops=[
                             {"seq": 2, "name": "B"},
                             {"seq": 1, "name": "A"}]))
        # same train id with different stops is a conflict
        self.expect_code("TRAIN_EXISTS", self.svc.register_train,
                         req(self.nid(), train_id="T901", stops=[
                             {"seq": 1, "name": "昆明"},
                             {"seq": 2, "name": "大理"}]))
        # identical re-registration under a new request is accepted
        again = self.svc.register_train(req(
            self.nid(), train_id="T901", stops=[
                {"seq": 1, "name": "昆明"},
                {"seq": 2, "name": "大理"},
                {"seq": 3, "name": "丽江"}]))
        self.assertTrue(again["replayed_register"])

    def test_ingredient_labels_normalised_and_unique(self):
        ing = self.add_ingredient("LOT-S", allergens=["soy", "SOY", "Gluten"])
        self.assertEqual(ing["allergens"], ["GLUTEN", "SOY"])
        self.expect_code("INGREDIENT_LOT_EXISTS", self.add_ingredient,
                         "LOT-S")
        with self.assertRaises(MealError) as cm:
            self.svc.register_ingredient(req(self.nid(), lot_no="LOT-X",
                                             allergens=["  "]))
        self.assertEqual(cm.exception.code, "BAD_REQUEST")

    def test_product_requires_known_lots_and_valid_window(self):
        self.add_train()
        self.expect_code("INGREDIENT_NOT_FOUND", self.add_product,
                         batch_no="PB-X", lots=("NOPE",))
        self.add_ingredient("LOT-RICE")
        self.expect_code("BAD_WINDOW", self.add_product,
                         batch_no="PB-X", lots=("LOT-RICE",),
                         start="丽江", end="昆明")
        self.expect_code("STOP_NOT_FOUND", self.add_product,
                         batch_no="PB-X", lots=("LOT-RICE",),
                         start="广州", end="丽江")
        p = self.add_product()
        self.assertEqual(p["window_start_seq"], 1)
        self.assertEqual(p["window_end_seq"], 3)
        self.expect_code("PRODUCT_BATCH_EXISTS", self.add_product)
        # prepared must be a positive integer (bool rejected)
        with self.assertRaises(MealError) as cm:
            self.svc.register_product(req(
                self.nid(), batch_no="PB-BAD", meal="m", train_id="T901",
                ingredient_lots=["LOT-RICE"], prepared=True,
                start_station="昆明", end_station="丽江"))
        self.assertEqual(cm.exception.code, "BAD_REQUEST")


class TestAllocationGreedy(MealBase):
    def _headline_world(self):
        """The task's opening story: one special allergen-free portion that
        an unrestricted early passenger could eat, but the later allergic
        passenger can only take that one."""
        self.add_train()
        self.add_ingredient("LOT-RICE")
        self.add_ingredient("LOT-CHICKEN")
        self.add_ingredient("LOT-SAUCE", allergens=["SOY", "GLUTEN"])
        self.add_ingredient("LOT-TOFU", allergens=["SOY"])
        self.add_ingredient("LOT-VEG")
        self.add_product("PB-GF", "无麸质鸡胸餐",
                         ("LOT-RICE", "LOT-CHICKEN", "LOT-VEG"),
                         prepared=1)
        self.add_product("PB-STD", "酱香鸡肉饭",
                         ("LOT-RICE", "LOT-CHICKEN", "LOT-SAUCE"),
                         prepared=3)
        self.add_product("PB-VEG", "豆腐素食便当",
                         ("LOT-RICE", "LOT-TOFU", "LOT-VEG"),
                         prepared=1, start="大理", end="丽江")
        early = self.add_order("O-EARLY", pickup="昆明",
                               meals=("无麸质鸡胸餐", "酱香鸡肉饭",
                                      "豆腐素食便当"))
        late = self.add_order("O-LATE", pickup="丽江",
                              meals=("无麸质鸡胸餐",),
                              avoid=("GLUTEN", "SOY"),
                              passenger_name="林女士")
        dali = self.add_order("O-DALI", pickup="大理",
                              meals=("豆腐素食便当",), avoid=("PEANUT",))
        return early, late, dali

    def test_headline_greedy_protects_later_allergic_order(self):
        early, late, dali = self._headline_world()
        plan = self.plan()
        self.assertEqual(plan["confirmed"],
                         ["O-EARLY", "O-LATE", "O-DALI"])
        self.assertEqual(plan["waitlisted"], [])
        # the forced assignments: the picky later order gets the only GF
        # batch, the Dali order gets the window-restricted tofu batch, the
        # flexible early order lands on the standard batch.
        self.assertEqual(plan["assignments"]["O-LATE"], "PB-GF")
        self.assertEqual(plan["assignments"]["O-DALI"], "PB-VEG")
        self.assertEqual(plan["assignments"]["O-EARLY"], "PB-STD")
        self.assertEqual(late["status"], ORDER_CONFIRMED)
        self.assertEqual(late["assigned_batch_no"], "PB-GF")

    def test_greedy_waitlists_picky_duplicate_but_still_consider_later(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_ingredient("LOT-B")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_product("PB-B", "B餐", ("LOT-B",), prepared=1)
        o1 = self.add_order("O1", pickup="昆明", meals=("A餐",))
        o2 = self.add_order("O2", pickup="昆明", meals=("A餐",))
        o3 = self.add_order("O3", pickup="昆明", meals=("B餐",))
        plan = self.plan()
        self.assertEqual(plan["confirmed"], ["O1", "O3"])
        self.assertEqual(plan["waitlisted"], ["O2"])
        self.assertEqual(plan["assignments"], {"O1": "PB-A", "O3": "PB-B"})
        self.assertEqual(o1["status"], ORDER_CONFIRMED)
        self.assertEqual(o2["status"], ORDER_WAITLISTED)
        self.assertEqual(o3["status"], ORDER_CONFIRMED)

    def test_inclusive_window_and_allergen_and_train_isolation(self):
        self.add_train("T901")
        self.add_train("T902", stops=[
            {"seq": 1, "name": "广州"}, {"seq": 2, "name": "武汉"}])
        self.add_ingredient("LOT-G", allergens=["GLUTEN"])
        self.add_ingredient("LOT-N")
        # window exactly seq1..seq2; three orders are compatible with it
        self.add_product("PB-W", "窗口餐", ("LOT-N",), prepared=3,
                         train_id="T901", start_seq=1, end_seq=2)
        self.add_product("PB-X", "外车餐", ("LOT-N",), prepared=2,
                         train_id="T902", start="广州", end="武汉")
        # at both endpoints the batch is claimable
        self.add_order("O-START", train_id="T901", pickup="昆明",
                      meals=("窗口餐",))
        self.add_order("O-END", train_id="T901", pickup="大理",
                       meals=("窗口餐",))
        # beyond the end -> no compatible batch -> waitlisted
        self.add_order("O-PAST", train_id="T901", pickup="丽江",
                       meals=("窗口餐",))
        # allergen conflict -> waitlisted even though meal/window fit
        self.add_order("O-ALLERGY", train_id="T901", pickup="昆明",
                        meals=("窗口餐",), avoid=("NUT",))
        # the T902 order can never use a T901 batch and vice versa
        self.add_order("O-T2", train_id="T902", pickup="广州",
                       meals=("窗口餐", "外车餐"))
        p1 = self.svc.get_train("T901")["plan"]
        self.assertEqual(set(p1["confirmed"]), {"O-START", "O-END",
                                               "O-ALLERGY"})
        self.assertEqual(p1["waitlisted"], ["O-PAST"])
        p2 = self.svc.get_train("T902")["plan"]
        self.assertEqual(p2["confirmed"], ["O-T2"])
        self.assertEqual(p2["assignments"]["O-T2"], "PB-X")

    def test_rebuild_rearranges_and_promotes_after_cancel(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("A餐",))
        self.add_order("O2", order_id="O2", meals=("A餐",))
        self.assertEqual(self.plan()["waitlisted"], ["O2"])
        self.cancel("O1")
        plan = self.plan()
        self.assertEqual(plan["confirmed"], ["O2"])
        self.assertEqual(plan["waitlisted"], [])
        self.assertEqual(self.svc.get_order("O2")["status"], ORDER_CONFIRMED)
        self.assertEqual(self.svc.get_order("O1")["status"], ORDER_CANCELLED)


class TestHandoverVerification(MealBase):
    def _world(self):
        self._headline = TestAllocationGreedy._headline_world(self)
        self.serve(station="昆明")
        return self._headline

    def test_successful_handover_receipt_keeps_batch_and_lots(self):
        self._world()
        result = self.handover("O-EARLY", "PB-STD")
        receipt = result["receipt"]
        self.assertTrue(receipt["receipt_id"].startswith("RC-"))
        self.assertEqual(receipt["order_id"], "O-EARLY")
        self.assertEqual(receipt["batch_no"], "PB-STD")
        self.assertEqual(receipt["ingredient_lots"],
                         ["LOT-RICE", "LOT-CHICKEN", "LOT-SAUCE"])
        self.assertEqual(receipt["allergen_labels"], ["GLUTEN", "SOY"])
        self.assertEqual(receipt["serving_station"], "昆明")
        order = self.svc.get_order("O-EARLY")
        self.assertEqual(order["status"], ORDER_DELIVERED)
        self.assertEqual(order["receipt_id"], receipt["receipt_id"])
        product = self.svc.get_product("PB-STD")
        self.assertEqual(product["delivered_count"], 1)
        self.assertEqual(product["available_qty"], 2)
        # the train snapshot exposes the receipt for the recall queries
        train = self.svc.get_train("T901")
        self.assertEqual([r["receipt_id"] for r in train["receipts"]],
                         [receipt["receipt_id"]])

    def test_box_in_hand_refusal_strands_later_allergic_order(self):
        self._world()
        err = self.expect_code("HANDOVER_WOULD_STRAND",
                               self.handover, "O-EARLY", "PB-GF")
        self.assertEqual(err.detail["stranded_orders"], ["O-LATE"])
        # nothing was issued: no receipt, GF still full, early still confirmed
        self.assertEqual(self.svc.list_receipts(), [])
        self.assertEqual(self.svc.get_product("PB-GF")["available_qty"], 1)
        self.assertEqual(self.svc.get_order("O-EARLY")["status"],
                         ORDER_CONFIRMED)

    def test_correct_box_then_later_station_delivery(self):
        self._world()
        self.handover("O-EARLY", "PB-STD")
        # advance through Dali: the Dali order is served at its window start
        self.serve(station="大理")
        dali = self.handover("O-DALI", "PB-VEG")
        self.assertEqual(dali["receipt"]["batch_no"], "PB-VEG")
        # advancing to Lijiang: the allergic later passenger gets the GF box
        self.serve(station="丽江")
        late = self.handover("O-LATE", "PB-GF")
        self.assertEqual(late["receipt"]["batch_no"], "PB-GF")
        self.assertEqual(late["receipt"]["ingredient_lots"],
                         ["LOT-RICE", "LOT-CHICKEN", "LOT-VEG"])
        self.assertEqual(late["receipt"]["allergen_labels"], [])
        train = self.svc.get_train("T901")
        self.assertEqual(train["counts"]["delivered"], 3)
        # PB-GF and PB-VEG are exhausted; PB-STD had 3 portions and 1 went
        # to the early passenger -> 2 standard portions remain
        self.assertEqual(train["counts"]["remaining"], 2)
        self.assertEqual(self.svc.get_product("PB-STD")["available_qty"], 2)

    def test_station_rules(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=2)
        self.add_order("O-KM", order_id="O-KM", pickup="昆明", meals=("A餐",))
        self.add_order("O-DL", order_id="O-DL", pickup="大理", meals=("A餐",))
        # no current serving station yet
        self.expect_code("SERVING_STATION_NOT_SET",
                         self.handover, "O-KM", "PB-A")
        self.serve(station="昆明")
        # order for a later station cannot be handed at Kunming
        self.expect_code("PICKUP_STATION_NOT_CURRENT",
                         self.handover, "O-DL", "PB-A")
        # a submitted station that disagrees with the registered one
        self.expect_code("STATION_MISMATCH", self.handover,
                         "O-KM", "PB-A", station="大理")
        # re-registering the current station is a harmless no-op advance
        again = self.svc.set_serving_station(
            req(self.nid(), train_id="T901", station="昆明"))
        self.assertFalse(again["station_changed"])
        # advancing to Dali expires the Kunming order if never collected
        self.serve(station="大理")
        # the serving station cannot move backwards to Kunming
        self.expect_code("BAD_SERVING_STATION_ORDER",
                         self.svc.set_serving_station,
                         req(self.nid(), train_id="T901", station="昆明"))
        self.assertEqual(self.svc.get_order("O-KM")["status"], ORDER_EXPIRED)
        self.assertEqual(self.plan()["expired_now"], ["O-KM"])
        # expired order cannot be issued
        self.expect_code("ORDER_EXPIRED", self.handover, "O-KM", "PB-A")
        # the Dali order is now handable
        self.handover("O-DL", "PB-A")
        self.assertEqual(self.svc.get_order("O-DL")["status"], ORDER_DELIVERED)

    def test_waitlisted_and_double_handover_refused(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("A餐",))
        self.add_order("O2", order_id="O2", meals=("A餐",))
        self.serve()
        self.expect_code("ORDER_WAITLISTED", self.handover, "O2", "PB-A")
        self.handover("O1", "PB-A")
        self.expect_code("ORDER_ALREADY_DELIVERED", self.handover,
                         "O1", "PB-A")

    def test_batch_compatibility_errors(self):
        self.add_train()
        self.add_ingredient("LOT-G", allergens=["GLUTEN"])
        self.add_ingredient("LOT-N")
        self.add_product("PB-G", "面食", ("LOT-G",), prepared=1)
        self.add_product("PB-N", "米饭", ("LOT-N",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("米饭",),
                       avoid=("GLUTEN",))
        self.serve()
        # meal not accepted + allergen conflict
        err = self.expect_code("BATCH_DOES_NOT_MATCH_ORDER",
                                self.handover, "O1", "PB-G")
        codes = [r if isinstance(r, str) else list(r)[0]
                 for r in err.detail["reasons"]]
        self.assertIn("meal_not_accepted", codes)
        self.assertIn("allergen_conflict", codes)
        # unknown batch
        self.expect_code("PRODUCT_BATCH_NOT_FOUND",
                         self.handover, "O1", "PB-NOPE")
        # cross-train batch
        self.add_train("T902", stops=[{"seq": 1, "name": "昆明"}])
        self.add_product("PB-X", "米饭", ("LOT-N",), prepared=1,
                         train_id="T902", start="昆明", end="昆明")
        self.expect_code("BATCH_TRAIN_MISMATCH",
                          self.handover, "O1", "PB-X")
        # the matching batch works
        self.handover("O1", "PB-N")
        self.assertEqual(self.svc.get_order("O1")["status"], ORDER_DELIVERED)

    def test_lookahead_guard_with_shared_capacity(self):
        # cap 2 batch, three orders only compatible with it -> first two
        # confirmed; issuing one leaves the other confirmed feasible.
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=2)
        for oid in ("O1", "O2", "O3"):
            self.add_order(oid, order_id=oid, meals=("A餐",))
        self.serve()
        plan = self.plan()
        self.assertEqual(plan["confirmed"], ["O1", "O2"])
        self.assertEqual(plan["waitlisted"], ["O3"])
        self.handover("O1", "PB-A")
        # after O1 delivery the round rebuild promotes nothing (cap now 1,
        # O2 stays confirmed, O3 still waits)
        self.assertEqual(self.svc.get_order("O2")["status"], ORDER_CONFIRMED)
        self.assertEqual(self.svc.get_order("O3")["status"], ORDER_WAITLISTED)
        self.handover("O2", "PB-A")
        self.assertEqual(self.svc.get_product("PB-A")["available_qty"], 0)


class TestCancelRestockExpiry(MealBase):
    def test_cancel_only_live_orders(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("A餐",))
        self.serve()
        self.handover("O1", "PB-A")
        self.expect_code("ORDER_ALREADY_DELIVERED", self.cancel, "O1")
        self.add_order("O2", order_id="O2", meals=("A餐",))
        self.cancel("O2")
        self.expect_code("ORDER_CANCELLED", self.cancel, "O2")
        self.expect_code("ORDER_NOT_FOUND", self.cancel, "NOPE")

    def test_restock_increases_capacity_and_promotes(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("A餐",))
        self.add_order("O2", order_id="O2", meals=("A餐",))
        self.assertEqual(self.plan()["waitlisted"], ["O2"])
        out = self.svc.restock_product(req(self.nid(), batch_no="PB-A",
                                           add_count=2))
        self.assertEqual(out["product"]["prepared"], 3)
        self.assertEqual(out["product"]["available_qty"], 3)
        plan = self.plan()
        self.assertEqual(plan["confirmed"], ["O1", "O2"])
        self.assertEqual(plan["waitlisted"], [])
        self.expect_code("BAD_REQUEST", self.svc.restock_product,
                         req(self.nid(), batch_no="PB-A", add_count=0))

    def test_expiry_happens_on_advance_and_never_requeues(self):
        self.add_train(stops=[{"seq": 1, "name": "A"},
                              {"seq": 2, "name": "B"},
                              {"seq": 3, "name": "C"}])
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "餐", ("LOT-A",), prepared=5,
                         start="A", end="C")
        # bookings at every stop
        self.add_order("OA", order_id="OA", pickup="A", meals=("餐",))
        self.add_order("OB", order_id="OB", pickup="B", meals=("餐",))
        self.add_order("OC", order_id="OC", pickup="C", meals=("餐",))
        self.serve(station="A")
        self.handover("OA", "PB-A")
        self.serve(station="B")  # OA already delivered; nothing expires
        self.assertEqual(self.svc.get_order("OA")["status"], ORDER_DELIVERED)
        self.handover("OB", "PB-A")
        self.serve(station="C")
        self.assertEqual(self.svc.get_order("OC")["status"], ORDER_CONFIRMED)
        # a brand-new booking for an already-passed stop is born expired
        late = self.add_order("OD", order_id="OD", pickup="A", meals=("餐",))
        self.assertEqual(late["status"], ORDER_EXPIRED)
        self.assertNotIn("OD", self.plan()["considered"])


class TestRecall(MealBase):
    def _recall_world(self):
        self.add_train("T902", stops=[{"seq": 1, "name": "广州"},
                                       {"seq": 2, "name": "长沙"},
                                       {"seq": 3, "name": "武汉"}])
        self.add_ingredient("LOT-RICE", name="米")
        self.add_ingredient("LOT-BEEF", name="牛肉")
        self.add_ingredient("LOT-LETTUCE", name="生菜")
        self.add_ingredient("LOT-NOODLE", allergens=["GLUTEN"])
        self.add_ingredient("LOT-MUSH")
        self.add_product("PB-SALAD", "牛肉生菜沙拉",
                         ("LOT-RICE", "LOT-BEEF", "LOT-LETTUCE"),
                         prepared=3, train_id="T902",
                         start="广州", end="武汉")
        self.add_product("PB-WRAP", "生菜卷",
                         ("LOT-BEEF", "LOT-LETTUCE"),
                         prepared=2, train_id="T902",
                         start="广州", end="长沙")
        self.add_product("PB-NOODLE", "菌菇面",
                         ("LOT-NOODLE", "LOT-MUSH"),
                         prepared=1, train_id="T902",
                         start="长沙", end="武汉")
        self.serve("T902", "广州")
        self.add_order("G1", order_id="G1", train_id="T902",
                       pickup="广州", meals=("牛肉生菜沙拉",),
                       passenger_name="赵先生")
        self.add_order("G2", order_id="G2", train_id="T902",
                       pickup="长沙", meals=("牛肉生菜沙拉",))
        self.add_order("G3", order_id="G3", train_id="T902",
                       pickup="武汉",
                       meals=("牛肉生菜沙拉", "菌菇面"))
        self.handover("G1", "PB-SALAD")
        return self.recall("LOT-LETTUCE", "供货方通报生菜批次污染")

    def test_recall_splits_issued_and_unissued(self):
        out = self._recall_world()
        recall = out["recall"]
        self.assertTrue(recall["recall_id"].startswith("RCL-"))
        # affected remaining quantities: salad 3-1 delivered = 2; wrap 2
        impacts = {a["batch_no"]: a for a in out["affected_products"]}
        self.assertEqual(impacts["PB-SALAD"]["withdrawn_qty"], 2)
        self.assertEqual(impacts["PB-SALAD"]["now_remaining"], 0)
        self.assertEqual(impacts["PB-WRAP"]["withdrawn_qty"], 2)
        self.assertEqual(impacts["PB-WRAP"]["now_remaining"], 0)
        # the safe noodle batch is untouched
        self.assertEqual(self.svc.get_product("PB-NOODLE")["available_qty"], 1)
        # one issued receipt mentions the recalled lot -> notifiable order G1
        self.assertEqual([r["order_id"] for r in out["receipts"]], ["G1"])
        detail = self.svc.get_recall("LOT-LETTUCE")
        self.assertEqual([n["order_id"] for n in
                          detail["notifiable_orders"]], ["G1"])
        self.assertEqual(detail["notifiable_orders"][0]["passenger_name"],
                         "赵先生")
        # issued meal keeps its receipt and delivered status; no re-queue
        g1 = self.svc.get_order("G1")
        self.assertEqual(g1["status"], ORDER_DELIVERED)
        self.assertIsNotNone(g1["receipt_id"])
        self.assertEqual(self.svc.list_orders(status=ORDER_WAITLISTED,
                                              train_id="T902")[0]["order_id"],
                         "G2")
        # G2 (salad only) drops to waitlist; G3 rearranges to the noodle
        self.assertEqual(self.svc.get_order("G2")["status"], ORDER_WAITLISTED)
        g3 = self.svc.get_order("G3")
        self.assertEqual(g3["status"], ORDER_CONFIRMED)
        self.assertEqual(g3["assigned_batch_no"], "PB-NOODLE")
        plan = self.svc.get_train("T902")["plan"]
        self.assertEqual(plan["confirmed"], ["G3"])
        self.assertEqual(plan["waitlisted"], ["G2"])

    def test_recalled_lot_cannot_be_used_again_and_recall_is_one_shot(self):
        self._recall_world()
        self.expect_code("RECALLED_INGREDIENT", self.add_product,
                         batch_no="PB-NEW", lots=("LOT-LETTUCE",),
                         prepared=1, train_id="T902",
                         start="广州", end="武汉")
        # restocking an affected batch is blocked too
        self.expect_code("RECALLED_INGREDIENT", self.svc.restock_product,
                         req(self.nid(), batch_no="PB-SALAD", add_count=1))
        # a second recall of the same lot with a new request is a conflict
        self.expect_code("INGREDIENT_ALREADY_RECALLED", self.recall,
                         "LOT-LETTUCE")
        # unknown lot
        self.expect_code("INGREDIENT_NOT_FOUND", self.recall, "LOT-NOPE")
        self.expect_code("RECALL_NOT_FOUND", self.svc.get_recall, "LOT-RICE")

    def test_replacement_safe_batch_promotes_waitlisted_order(self):
        self._recall_world()
        # a fresh, safe lettuce lot and a same-dish batch rescue G2 at Changsha
        self.add_ingredient("LOT-LETTUCE-2", name="生菜新批")
        self.add_product("PB-SALAD-2", "牛肉生菜沙拉",
                         ("LOT-RICE", "LOT-BEEF", "LOT-LETTUCE-2"),
                         prepared=1, train_id="T902",
                         start="长沙", end="长沙")
        g2 = self.svc.get_order("G2")
        self.assertEqual(g2["status"], ORDER_CONFIRMED)
        self.assertEqual(g2["assigned_batch_no"], "PB-SALAD-2")
        self.serve("T902", "长沙")
        h = self.handover("G2", "PB-SALAD-2")
        self.assertEqual(h["receipt"]["ingredient_lots"],
                         ["LOT-RICE", "LOT-BEEF", "LOT-LETTUCE-2"])
        # G3 still has the noodle option and remains confirmed
        self.assertEqual(self.svc.get_order("G3")["status"], ORDER_CONFIRMED)


class TestIdempotencyAndRestart(MealBase):
    def test_request_id_replay_and_content_conflict(self):
        body = req(1001, train_id="T777", stops=[
            {"seq": 1, "name": "A"}, {"seq": 2, "name": "B"}])
        first = self.svc.register_train(body)
        self.assertFalse(first.get("replayed"))
        second = self.svc.register_train(dict(body))
        self.assertTrue(second["replayed"])
        self.assertEqual(second["train"]["train_id"], "T777")
        changed = dict(body)
        changed["train_id"] = "T888"
        err = self.expect_code("REQUEST_ID_CONFLICT",
                               self.svc.register_train, changed)
        self.assertEqual(err.detail["request_id"], "REQ-1001")
        # missing request id
        with self.assertRaises(MealError) as cm:
            self.svc.register_train({"train_id": "T9"})
        self.assertEqual(cm.exception.code, "MISSING_REQUEST_ID")

    def test_restart_reloads_ledger_and_replays_handover(self):
        self.add_train()
        self.add_ingredient("LOT-A")
        self.add_product("PB-A", "A餐", ("LOT-A",), prepared=1)
        self.add_order("O1", order_id="O1", meals=("A餐",))
        self.serve()
        hand_body = req(5001, order_id="O1", batch_no="PB-A")
        result = self.svc.handover(hand_body)
        receipt_id = result["receipt"]["receipt_id"]
        # restart with a fresh service over the same state root
        svc2 = MealService(self.root)
        self.assertEqual(svc2.get_order("O1")["status"], ORDER_DELIVERED)
        self.assertEqual(svc2.get_receipt(receipt_id)["batch_no"], "PB-A")
        # the operation ledger survived: re-sending the same request returns
        # the original receipt instead of a second issuance
        replay = svc2.handover(dict(hand_body))
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["receipt"]["receipt_id"], receipt_id)
        # same request number, different content -> conflict after restart
        bad = dict(hand_body)
        bad["batch_no"] = "PB-OTHER"
        with self.assertRaises(MealError) as cm:
            svc2.handover(bad)
        self.assertEqual(cm.exception.code, "REQUEST_ID_CONFLICT")


class TestConcurrency(MealBase):
    def test_concurrent_handovers_one_issuance_per_order(self):
        self.add_train("T903", stops=[{"seq": 1, "name": "起点"}])
        self.add_ingredient("LOT-B")
        self.add_product("PB-BURST", "并发盒饭", ("LOT-B",), prepared=3,
                         train_id="T903", start="起点", end="起点")
        for oid in ("B1", "B2", "B3"):
            self.add_order(order_id=oid, train_id="T903",
                           pickup="起点", meals=("并发盒饭",))
        self.serve("T903", "起点")
        barrier = threading.Barrier(6)
        outcomes = []
        lock = threading.Lock()

        def worker(idx, order_id):
            barrier.wait()
            try:
                res = self.svc.handover(req(
                    9000 + idx, order_id=order_id, batch_no="PB-BURST"))
                with lock:
                    outcomes.append(("ok", order_id,
                                     res["receipt"]["receipt_id"]))
            except MealError as exc:
                with lock:
                    outcomes.append(("err", order_id, exc.code))

        # two competing submissions per order, each with its own request id
        threads = []
        idx = 0
        for oid in ("B1", "B2", "B3"):
            for _ in range(2):
                threads.append(threading.Thread(target=worker,
                                                args=(idx, oid)))
                idx += 1
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        oks = [o for o in outcomes if o[0] == "ok"]
        errs = [o for o in outcomes if o[0] == "err"]
        self.assertEqual(len(oks), 3)
        self.assertEqual(len(errs), 3)
        # each order has exactly one receipt; the loser got terminal state
        for oid in ("B1", "B2", "B3"):
            per = [o for o in outcomes if o[1] == oid]
            self.assertEqual(sum(1 for o in per if o[0] == "ok"), 1)
            self.assertEqual({o[2] for o in per if o[0] == "err"},
                             {"ORDER_ALREADY_DELIVERED"})
        receipt_ids = [o[2] for o in oks]
        self.assertEqual(len(set(receipt_ids)), 3)
        product = self.svc.get_product("PB-BURST")
        self.assertEqual(product["delivered_count"], 3)
        self.assertEqual(product["available_qty"], 0)
        self.assertEqual(len(self.svc.list_receipts(train_id="T903")), 3)

    def test_concurrent_bookings_all_accepted_and_plan_consistent(self):
        self.add_train("T904", stops=[{"seq": 1, "name": "A"},
                                      {"seq": 2, "name": "B"}])
        self.add_ingredient("LOT-C")
        self.add_product("PB-C", "餐", ("LOT-C",), prepared=100,
                         train_id="T904", start="A", end="B")
        barrier = threading.Barrier(12)
        errors = []

        def worker(i):
            barrier.wait()
            try:
                self.svc.create_order(req(
                    7000 + i, order_id="C%02d" % i, train_id="T904",
                    pickup_station="A", acceptable_meals=["餐"]))
            except MealError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        plan = self.plan("T904")
        self.assertEqual(len(plan["confirmed"]), 12)
        self.assertEqual(plan["waitlisted"], [])
        self.assertEqual(len(plan["assignments"]), 12)


class TestHttpApi(unittest.TestCase):
    def test_http_meal_flow_and_error_envelope(self):
        root = tempfile.mkdtemp(prefix="rg-meal-http-")
        httpd = make_server("127.0.0.1", 0, root)
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        base = "http://127.0.0.1:%d" % port

        def call(method, path, body=None):
            data = None
            headers = {"Accept": "application/json"}
            if body is not None:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"
            r = urllib.request.Request(base + path, data=data, headers=headers,
                                       method=method)
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8", "replace"))

        try:
            status, payload = call("GET", "/health")
            self.assertEqual(status, 200)
            self.assertTrue(payload["ok"])
            status, payload = call("POST", "/meals/trains", {
                "request_id": "H-TRAIN", "train_id": "TH1",
                "stops": [{"seq": 1, "name": "昆明"},
                          {"seq": 2, "name": "丽江"}]})
            self.assertEqual(status, 201, payload)
            self.assertTrue(payload["ok"])
            call("POST", "/meals/ingredients",
                 {"request_id": "H-ING", "lot_no": "L1", "allergens": []})
            call("POST", "/meals/products", {"request_id": "H-PROD",
                "batch_no": "PB1", "meal": "特餐", "train_id": "TH1",
                "ingredient_lots": ["L1"], "prepared": 1,
                "start_station": "昆明", "end_station": "丽江"})
            call("POST", "/meals/orders", {"request_id": "H-ORD1",
                "order_id": "HO1", "train_id": "TH1",
                "pickup_station": "昆明", "acceptable_meals": ["特餐"]})
            call("POST", "/meals/trains/TH1/serving",
                 {"request_id": "H-SRV", "station": "昆明"})
            # wrong box (the only batch is actually the right one here; use a
            # non-existent batch to check the 404 envelope)
            status, payload = call("POST", "/meals/orders/HO1/handover",
                                   {"request_id": "H-HAND-BAD",
                                    "batch_no": "PB-NOPE"})
            self.assertEqual(status, 404)
            self.assertEqual(payload["error"]["code"],
                             "PRODUCT_BATCH_NOT_FOUND")
            # successful issue -> 201 with receipt carrying the lot
            status, payload = call("POST", "/meals/orders/HO1/handover",
                                   {"request_id": "H-HAND-OK",
                                    "batch_no": "PB1"})
            self.assertEqual(status, 201, payload)
            self.assertEqual(payload["receipt"]["ingredient_lots"], ["L1"])
            # replay the same request number over HTTP -> 200 replayed
            status, payload = call("POST", "/meals/orders/HO1/handover",
                                   {"request_id": "H-HAND-OK",
                                    "batch_no": "PB1"})
            self.assertEqual(status, 200)
            self.assertTrue(payload["replayed"])
            # query the train snapshot
            status, payload = call("GET", "/meals/trains/TH1")
            self.assertEqual(status, 200)
            self.assertEqual(payload["train"]["counts"]["delivered"], 1)
            self.assertEqual(payload["train"]["products"][0]
                             ["available_qty"], 0)
            # unknown route
            status, payload = call("GET", "/meals/nope")
            self.assertEqual(status, 404)
            self.assertFalse(payload["ok"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
