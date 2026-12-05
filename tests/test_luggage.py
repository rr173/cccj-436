"""Tests for the luggage sealed-box custody and handover feature.

Covers the rules from the feature spec:

* registration, sealing with reusable box numbers and independent seal ids;
* dispatch stop-order / current-station validation and destination-only
  receipt with intact-vs-damaged/mismatching seals;
* batched piece scanning, off-manifest anomalies (no custody gained), and the
  count-close rule that un-scanned manifest tags become missing;
* the missing trace: last piece-confirmation station + later handovers, with
  whole-box receipts explicitly box-level only;
* single effective custody per item, including the rule that an item packed
  onward while the original box is still being counted still counts as found;
* recovery of a missing item (original history retained) and credential
  checked delivery exactly once;
* operation-id idempotency (same content replays, different content refused);
* restart durability and a concurrent burst that cannot break custody.
"""

import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from railguard.http_api import make_server
from railguard.luggage import (
    DISPATCH_ACTIVE, DISPATCH_RECEIVED, ITEM_DELIVERED, ITEM_IN_TRANSIT,
    ITEM_LOOSE, ITEM_MISSING, ITEM_PENDING_COUNT, ITEM_REGISTERED, ITEM_SEALED,
    MISSING_OPEN, MISSING_RESOLVED, SEAL_COUNTED, SEAL_IN_TRANSIT, SEAL_OPEN,
    SEAL_SEALED, LuggageError, LuggageService)


def op(num, **extra):
    body = {"op_id": "OP-%03d" % num}
    body.update(extra)
    return body


class LuggageBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rg-luggage-")
        self.svc = LuggageService(self.root)
        self._n = 0

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def nid(self):
        self._n += 1
        return self._n

    # -- builders ---------------------------------------------------------
    def add_train(self, train_id="T901",
                  stops=None):
        if stops is None:
            stops = [{"seq": 1, "name": "Kunming"},
                     {"seq": 2, "name": "Dali"},
                     {"seq": 3, "name": "Lijiang"}]
        return self.svc.register_train(
            op(self.nid(), train_id=train_id, stops=stops))["train"]

    def add_item(self, tag, origin="Kunming", claim="Lijiang",
                 credential=None):
        return self.svc.register_item(op(
            self.nid(), tag=tag, origin_station=origin, claim_station=claim,
            credential=credential or ("PW-" + tag)))["item"]

    def seal(self, box_no, station, tags, seal_no=None):
        body = op(self.nid(), box_no=box_no, station=station, tags=list(tags))
        if seal_no:
            body["seal_no"] = seal_no
        return self.svc.create_seal(body)["seal"]

    def dispatch(self, train_id, seal_id, boarding, alighting):
        return self.svc.dispatch_seal(op(
            self.nid(), train_id=train_id, seal_id=seal_id,
            boarding_station=boarding,
            alighting_station=alighting))["dispatch"]

    def receive(self, dispatch_id, station, intact=True, matches=True):
        return self.svc.receive_seal(op(
            self.nid(), dispatch_id=dispatch_id, station=station,
            seal_intact=intact, seal_matches=matches))

    def open_(self, seal_id, station, reason=None):
        body = op(self.nid(), seal_id=seal_id, station=station)
        if reason:
            body["reason"] = reason
        return self.svc.open_seal(body)["seal"]

    def scan(self, seal_id, station, tags):
        return self.svc.scan_tags(op(
            self.nid(), seal_id=seal_id, station=station, tags=list(tags)))

    def close(self, seal_id, station):
        return self.svc.close_count(op(
            self.nid(), seal_id=seal_id, station=station))

    def item(self, tag):
        return self.svc.get_item(tag)

    def expect_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(LuggageError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code,
                         "expected %s got %s: %s"
                         % (code, cm.exception.code, cm.exception.message))
        return cm.exception


class TestRegistrationAndSealing(LuggageBase):
    def test_train_and_item_registration(self):
        self.add_train()
        item = self.add_item("B1")
        self.assertEqual(item["custody"], ITEM_REGISTERED)
        self.assertEqual(item["current_station"], "Kunming")
        hist = self.item("B1")["history"]
        self.assertEqual(hist[0]["kind"], "registered")

    def test_duplicate_tag_rejected(self):
        self.add_train()
        self.add_item("B1")
        self.expect_code("TAG_EXISTS", self.add_item, "B1")

    def test_same_origin_claim_rejected(self):
        self.add_train()
        self.expect_code(
            "BAD_ROUTE", self.svc.register_item,
            op(self.nid(), tag="B9", origin_station="Dali",
               claim_station="Dali", credential="x"))

    def test_train_stop_validation(self):
        self.expect_code(
            "DUP_STOP_NAME", self.svc.register_train,
            op(self.nid(), train_id="TX",
               stops=[{"seq": 1, "name": "A"}, {"seq": 2, "name": "A"}]))
        self.expect_code(
            "BAD_STOP_ORDER", self.svc.register_train,
            op(self.nid(), train_id="TY",
               stops=[{"seq": 2, "name": "A"}, {"seq": 1, "name": "B"}]))
        self.expect_code(
            "DUP_STOP_SEQ", self.svc.register_train,
            op(self.nid(), train_id="TZ",
               stops=[{"seq": 1, "name": "A"}, {"seq": 1, "name": "B"}]))

    def test_seal_independent_ids_and_box_reuse_after_count(self):
        self.add_train()
        self.add_item("B1")
        self.add_item("B2")
        s1 = self.seal("BOX1", "Kunming", ["B1"], seal_no="SN-1")
        self.assertEqual(s1["seal_no"], "SN-1")
        # box still live -> cannot reuse the box number
        self.expect_code(
            "BOX_IN_USE", self.seal, "BOX1", "Kunming", ["B2"])
        # B1 is sealed, so it is not loose stock and cannot be packed again
        self.expect_code(
            "NOT_IN_LOOSE_STOCK", self.seal, "BOX2", "Kunming", ["B1"])
        # open + close frees the box number; the new sealing gets a new id
        self.open_(s1["seal_id"], "Kunming")
        self.scan(s1["seal_id"], "Kunming", ["B1"])
        self.close(s1["seal_id"], "Kunming")
        s2 = self.seal("BOX1", "Kunming", ["B1"])
        self.assertNotEqual(s1["seal_id"], s2["seal_id"])
        self.assertEqual(s2["box_no"], "BOX1")

    def test_seal_rejects_wrong_station_and_missing_tag(self):
        self.add_train()
        self.add_item("B1")
        self.expect_code(
            "STATION_MISMATCH", self.seal, "BOX1", "Dali", ["B1"])
        self.expect_code(
            "ITEM_NOT_FOUND", self.seal, "BOX1", "Kunming", ["NOPE"])
        self.expect_code(
            "DUP_MANIFEST_TAG", self.svc.create_seal,
            op(self.nid(), box_no="BOX9", station="Kunming",
               tags=["B1", "B1"]))


class TestDispatchAndReceipt(LuggageBase):
    def _one_sealed_box(self, tags=("B1", "B2"), claim="Lijiang"):
        self.add_train()
        for t in tags:
            self.add_item(t, claim=claim)
        return self.seal("BOX1", "Kunming", list(tags))

    def test_happy_dispatch_and_receipt(self):
        seal = self._one_sealed_box()
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.assertEqual(d["status"], DISPATCH_ACTIVE)
        self.assertEqual(self.item("B1")["custody"], ITEM_IN_TRANSIT)
        got = self.svc.get_seal(seal["seal_id"])
        self.assertEqual(got["status"], SEAL_IN_TRANSIT)
        out = self.receive(d["dispatch_id"], "Dali")
        self.assertTrue(out["intact_and_matching"])
        self.assertEqual(out["seal"]["status"], SEAL_SEALED)
        self.assertEqual(out["seal"]["current_station"], "Dali")
        self.assertEqual(self.item("B1")["custody"], ITEM_SEALED)

    def test_boarding_must_be_current_station(self):
        seal = self._one_sealed_box()
        self.expect_code(
            "BOARDING_MISMATCH", self.dispatch,
            "T901", seal["seal_id"], "Dali", "Lijiang")

    def test_alighting_must_be_later(self):
        seal = self._one_sealed_box()
        self.expect_code(
            "BAD_STOP_ORDER", self.dispatch,
            "T901", seal["seal_id"], "Kunming", "Kunming")
        self.expect_code(
            "STOP_NOT_FOUND", self.dispatch,
            "T901", seal["seal_id"], "Kunming", "Nowhere")

    def test_only_destination_may_sign(self):
        seal = self._one_sealed_box()
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.expect_code(
            "NOT_DESTINATION", self.receive, d["dispatch_id"], "Lijiang")

    def test_damaged_seal_can_be_taken_over_but_must_open_before_forward(self):
        seal = self._one_sealed_box()
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        out = self.receive(d["dispatch_id"], "Dali", intact=False,
                           matches=False)
        self.assertFalse(out["intact_and_matching"])
        self.assertTrue(out["must_open_before_forward"])
        # forwarding the still-sealed damaged box is blocked (it is not in
        # SEAL_SEALED dispatchable shape until counted; here status is sealed
        # but the mandatory-open rule applies through due-items/damage)
        self.expect_code(
            "SEAL_DAMAGED_MUST_OPEN", self.dispatch,
            "T901", seal["seal_id"], "Dali", "Lijiang")
        # after opening and a full count it can be re-sealed and forwarded
        self.open_(seal["seal_id"], "Dali", reason="damaged seal count")
        self.scan(seal["seal_id"], "Dali", ["B1", "B2"])
        self.close(seal["seal_id"], "Dali")
        s2 = self.seal("BOX2", "Dali", ["B1", "B2"])
        d2 = self.dispatch("T901", s2["seal_id"], "Dali", "Lijiang")
        self.assertEqual(d2["status"], DISPATCH_ACTIVE)

    def test_due_items_force_open_before_transfer(self):
        # B2 is claimable at Dali
        self.add_train()
        self.add_item("B1", claim="Lijiang")
        self.add_item("B2", claim="Dali")
        seal = self.seal("BOX1", "Kunming", ["B1", "B2"])
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        # intact seal, but the box holds a Dali item -> must open
        self.expect_code(
            "DUE_ITEMS_MUST_OPEN", self.dispatch,
            "T901", seal["seal_id"], "Dali", "Lijiang")
        self.open_(seal["seal_id"], "Dali")
        self.scan(seal["seal_id"], "Dali", ["B1", "B2"])
        self.close(seal["seal_id"], "Dali")
        # B2 is now loose at Dali (its claim station); B1 can continue
        self.assertEqual(self.item("B2")["custody"], ITEM_LOOSE)
        onward = self.seal("BOX9", "Dali", ["B1"])
        d2 = self.dispatch("T901", onward["seal_id"], "Dali", "Lijiang")
        self.assertEqual(d2["alighting_station"], "Lijiang")

    def test_intact_seal_without_due_items_can_forward_unopened(self):
        seal = self._one_sealed_box()
        d1 = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d1["dispatch_id"], "Dali")
        # nothing claimable at Dali -> keep the original seal and re-car
        d2 = self.dispatch("T901", seal["seal_id"], "Dali", "Lijiang")
        self.assertEqual(d2["boarding_station"], "Dali")
        self.receive(d2["dispatch_id"], "Lijiang")
        self.assertEqual(self.item("B1")["custody"], ITEM_SEALED)


class TestCountingAndMissing(LuggageBase):
    def _box_at_dali(self, tags=("B1", "B2", "B3")):
        self.add_train()
        for t in tags:
            self.add_item(t)
        seal = self.seal("BOX1", "Kunming", list(tags))
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        self.open_(seal["seal_id"], "Dali")
        return seal

    def test_partial_scan_moves_found_items_to_loose_stock(self):
        seal = self._box_at_dali()
        self.scan(seal["seal_id"], "Dali", ["B1"])
        self.assertEqual(self.item("B1")["custody"], ITEM_LOOSE)
        self.assertEqual(self.item("B1")["current_station"], "Dali")
        self.assertEqual(self.item("B2")["custody"], ITEM_PENDING_COUNT)
        stock = self.svc.loose_stock("Dali")
        self.assertIn("B1", [i["tag"] for i in stock])
        self.assertNotIn("B2", [i["tag"] for i in stock])

    def test_off_manifest_scan_is_anomaly_without_custody(self):
        seal = self._box_at_dali()
        out = self.scan(seal["seal_id"], "Dali", ["GHOST"])
        self.assertEqual(out["scanned"], [])
        self.assertEqual(out["anomalies"][0]["tag"], "GHOST")
        self.expect_code("ITEM_NOT_FOUND", self.svc.get_item, "GHOST")
        # repeat scan keeps flagging and never creates the item
        out2 = self.scan(seal["seal_id"], "Dali", ["GHOST"])
        self.assertTrue(out2["anomalies"][0]["duplicate"])
        self.expect_code("ITEM_NOT_FOUND", self.svc.get_item, "GHOST")

    def test_close_declares_unscanned_as_missing_with_trace(self):
        seal = self._box_at_dali()
        self.scan(seal["seal_id"], "Dali", ["B1"])
        result = self.close(seal["seal_id"], "Dali")
        self.assertEqual(result["result"]["found_tags"], ["B1"])
        self.assertEqual(result["result"]["missing_tags"], ["B2", "B3"])
        self.assertEqual(seal["seal_id"],
                         self.svc.get_seal(seal["seal_id"])["seal_id"])
        self.assertEqual(self.svc.get_seal(seal["seal_id"])["status"],
                         SEAL_COUNTED)
        self.assertEqual(self.item("B2")["custody"], ITEM_MISSING)
        rec = self.svc.get_missing(result["missing"][0]["missing_id"])
        self.assertEqual(rec["status"], MISSING_OPEN)
        trace_kinds = [r["kind"] for r in rec["trace"]]
        self.assertEqual(trace_kinds[0], "last_confirmation")
        self.assertEqual(rec["trace"][0]["station"], "Kunming")
        self.assertIn("dispatched", trace_kinds)
        receipt_rows = [r for r in rec["trace"] if r["kind"] == "received"]
        self.assertTrue(receipt_rows and receipt_rows[0]["box_level_only"])
        self.assertEqual(trace_kinds[-1], "missing_declared")

    def test_item_packed_onward_while_open_still_counts_as_found(self):
        seal = self._box_at_dali()
        # scan B1 and immediately re-box it into a new seal while SEAL-0001 is
        # still open; the new seal even leaves Dali before the old count ends.
        self.scan(seal["seal_id"], "Dali", ["B1"])
        new_seal = self.seal("BOX2", "Dali", ["B1"])
        d2 = self.dispatch("T901", new_seal["seal_id"], "Dali", "Lijiang")
        self.receive(d2["dispatch_id"], "Lijiang")
        # now close the still-open original box
        result = self.close(seal["seal_id"], "Dali")
        self.assertIn("B1", result["result"]["found_tags"])
        self.assertEqual(result["result"]["missing_tags"], ["B2", "B3"])
        # B1's live custody followed the new box; its finding is still on record
        self.assertEqual(self.item("B1")["custody"], ITEM_SEALED)
        self.assertEqual(self.item("B1")["seal_id"], new_seal["seal_id"])
        original = self.svc.get_seal(seal["seal_id"])
        self.assertIn("B1", original["scanned_tags"])

    def test_rescan_is_idempotent_and_close_requires_open(self):
        seal = self._box_at_dali()
        first = self.scan(seal["seal_id"], "Dali", ["B1"])
        second = self.scan(seal["seal_id"], "Dali", ["B1"])
        self.assertEqual(second["scanned"], ["B1"])
        self.assertEqual(len(first["seal"]["scanned_tags"]), 1)
        self.close(seal["seal_id"], "Dali")
        self.expect_code(
            "SEAL_NOT_OPEN", self.svc.scan_tags,
            op(self.nid(), seal_id=seal["seal_id"], station="Dali",
               tags=["B2"]))

    def test_missing_and_pending_items_cannot_be_packed_or_delivered(self):
        seal = self._box_at_dali()
        # B2 still pending -> cannot pack
        self.expect_code(
            "NOT_IN_LOOSE_STOCK", self.seal, "BOX2", "Dali", ["B2"])
        self.scan(seal["seal_id"], "Dali", ["B1"])
        result = self.close(seal["seal_id"], "Dali")
        # B2 now missing -> still cannot pack or deliver
        self.expect_code(
            "NOT_IN_LOOSE_STOCK", self.seal, "BOX2", "Dali", ["B2"])
        self.expect_code(
            "NOT_IN_LOOSE_STOCK", self.svc.deliver_item,
            op(self.nid(), tag="B2", station="Dali", credential="PW-B2"))


class TestRecoveryAndDelivery(LuggageBase):
    def _missing_b2(self):
        self.add_train()
        self.add_item("B1")
        self.add_item("B2")
        seal = self.seal("BOX1", "Kunming", ["B1", "B2"])
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        self.open_(seal["seal_id"], "Dali")
        self.scan(seal["seal_id"], "Dali", ["B1"])
        result = self.close(seal["seal_id"], "Dali")
        return result["missing"][0]["missing_id"]

    def test_recovery_restores_custody_and_keeps_history(self):
        mid = self._missing_b2()
        before = len(self.item("B2")["history"])
        out = self.svc.recover_item(op(
            self.nid(), missing_id=mid, tag="B2", station="Lijiang"))
        self.assertEqual(out["missing"]["status"], MISSING_RESOLVED)
        self.assertEqual(out["item"]["custody"], ITEM_LOOSE)
        self.assertEqual(out["item"]["current_station"], "Lijiang")
        after = self.item("B2")
        self.assertGreater(len(after["history"]), before)
        kinds = [e["kind"] for e in after["history"]]
        self.assertIn("missing_declared", kinds)
        self.assertEqual(kinds[-1], "recovered")
        # recovering twice is refused; the resolved record stays for audit
        self.expect_code(
            "MISSING_ALREADY_RESOLVED", self.svc.recover_item,
            op(self.nid(), missing_id=mid, tag="B2", station="Lijiang"))

    def test_recovery_tag_must_match_record(self):
        mid = self._missing_b2()
        self.expect_code(
            "TAG_MISMATCH", self.svc.recover_item,
            op(self.nid(), missing_id=mid, tag="B1", station="Lijiang"))

    def test_delivery_credential_and_once_only(self):
        self.add_train()
        self.add_item("B1", claim="Dali")
        # not at claim station yet
        self.expect_code(
            "NOT_CLAIM_STATION", self.svc.deliver_item,
            op(self.nid(), tag="B1", station="Kunming", credential="PW-B1"))
        # move it to Dali and make it loose there
        seal = self.seal("BOX1", "Kunming", ["B1"])
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        self.open_(seal["seal_id"], "Dali")
        self.scan(seal["seal_id"], "Dali", ["B1"])
        self.close(seal["seal_id"], "Dali")
        # now at the claim station, but a wrong credential is refused (403)
        wrong = self.expect_code(
            "CREDENTIAL_MISMATCH", self.svc.deliver_item,
            op(self.nid(), tag="B1", station="Dali", credential="WRONG"))
        self.assertEqual(wrong.status, 403)
        out = self.svc.deliver_item(op(
            self.nid(), tag="B1", station="Dali", credential="PW-B1"))
        self.assertEqual(out["item"]["custody"], ITEM_DELIVERED)
        self.expect_code(
            "ALREADY_DELIVERED", self.svc.deliver_item,
            op(self.nid(), tag="B1", station="Dali", credential="PW-B1"))


class TestIdempotencyAndRestart(LuggageBase):
    def test_same_op_id_same_content_replays(self):
        self.add_train()
        body = op(900, tag="R1", origin_station="Kunming",
                  claim_station="Dali", credential="PW")
        first = self.svc.register_item(body)
        second = self.svc.register_item(dict(body))
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        self.assertEqual(first["item"]["tag"], second["item"]["tag"])
        # only one item exists
        self.assertEqual([i["tag"] for i in self.svc.list_items()], ["R1"])

    def test_same_op_id_different_content_refused(self):
        self.add_train()
        self.svc.register_item(op(901, tag="R2", origin_station="Kunming",
                                  claim_station="Dali", credential="PW"))
        self.expect_code(
            "OP_ID_CONFLICT", self.svc.create_seal,
            op(901, box_no="BOX1", station="Kunming", tags=["R2"]))

    def test_state_survives_restart(self):
        self.add_train()
        self.add_item("B1")
        seal = self.seal("BOX1", "Kunming", ["B1"])
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        # new service instance over the same state root
        revived = LuggageService(self.root)
        view = revived.get_item("B1")
        self.assertEqual(view["custody"], ITEM_SEALED)
        self.assertEqual(view["current_station"], "Dali")
        self.assertTrue(revived.get_seal(seal["seal_id"])["receipt"])
        self.assertEqual(revived.get_dispatch(d["dispatch_id"])["status"],
                         DISPATCH_RECEIVED)
        # idempotency ledger survives too
        self.expect_code(
            "OP_ID_CONFLICT", revived.register_item,
            op(1, tag="OTHER", origin_station="Kunming",
               claim_station="Dali", credential="x"))


class TestConcurrency(LuggageBase):
    def test_parallel_conflicting_operations_keep_single_custody(self):
        self.add_train()
        for t in ("B1", "B2", "B3"):
            self.add_item(t)
        errors = []
        barrier = threading.Barrier(4)

        def worker(make_body):
            try:
                barrier.wait()
                self.svc.create_seal(make_body())
            except LuggageError as exc:
                errors.append(exc.code)
            except Exception as exc:  # pragma: no cover
                errors.append("OTHER:" + type(exc).__name__)

        # three threads all try to seal overlapping manifests containing B1
        bodies = [
            lambda: op(101, box_no="BX1", station="Kunming",
                      tags=["B1", "B2"]),
            lambda: op(102, box_no="BX2", station="Kunming", tags=["B1"]),
            lambda: op(103, box_no="BX3", station="Kunming",
                      tags=["B1", "B3"]),
            lambda: op(104, box_no="BX4", station="Kunming",
                      tags=["B2", "B3"]),
        ]
        threads = [threading.Thread(target=worker, args=(b,)) for b in bodies]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        # exactly one sealing involving B1 may win
        b1 = self.item("B1")
        self.assertEqual(b1["custody"], ITEM_SEALED)
        holders = [s["seal_id"] for s in self.svc.list_seals()
                   if "B1" in s["manifest"] and s["status"] != SEAL_COUNTED]
        self.assertEqual(len(holders), 1)
        # every loser was a clean domain rejection, never a silent double-write
        self.assertTrue(all(c in ("NOT_IN_LOOSE_STOCK", "BOX_IN_USE")
                            for c in errors))

    def test_concurrent_scan_and_repack_preserves_found_record(self):
        self.add_train()
        self.add_item("B1")
        self.add_item("B2")
        seal = self.seal("BOX1", "Kunming", ["B1", "B2"])
        d = self.dispatch("T901", seal["seal_id"], "Kunming", "Dali")
        self.receive(d["dispatch_id"], "Dali")
        self.open_(seal["seal_id"], "Dali")

        def scan():
            self.svc.scan_tags(op(201, seal_id=seal["seal_id"],
                                  station="Dali", tags=["B1", "B2"]))

        def repack():
            # spins until B1 is loose, then immediately re-boxes it
            for _ in range(200):
                view = self.item("B1")
                if view["custody"] in (ITEM_REGISTERED, ITEM_LOOSE):
                    try:
                        self.seal("BOX2", "Dali", ["B1"])
                    except LuggageError:
                        continue
                    return

        t1 = threading.Thread(target=scan)
        t2 = threading.Thread(target=repack)
        t1.start(); t2.start()
        t1.join(); t2.join()
        original = self.svc.get_seal(seal["seal_id"])
        self.assertIn("B1", original["scanned_tags"])
        self.assertIn("B2", original["scanned_tags"])
        result = self.close(seal["seal_id"], "Dali")
        self.assertEqual(result["result"]["missing_tags"], [])
        # B1 has exactly one live custody (the new seal or loose if the
        # repack thread lost its race); never duplicated
        self.assertIn(self.item("B1")["custody"],
                      (ITEM_SEALED, ITEM_LOOSE))


class TestHttpApi(unittest.TestCase):
    """End-to-end checks through the real ThreadingHTTPServer."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rg-luggage-http-")
        self.httpd = make_server("127.0.0.1", 0, self.root)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02),
            daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.port
        self._n = 0

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.root, ignore_errors=True)

    def _oid(self):
        self._n += 1
        return "HTTP-%03d" % self._n

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post(self, path, **fields):
        body = {"op_id": self._oid()}
        body.update(fields)
        return self.call("POST", path, body)

    def test_full_journey_status_codes_and_envelope(self):
        status, payload = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])

        status, payload = self.post(
            "/luggage/trains", train_id="T1",
            stops=[{"seq": 1, "name": "A"}, {"seq": 2, "name": "B"},
                   {"seq": 3, "name": "C"}])
        self.assertEqual(status, 201)
        self.assertTrue(payload["ok"])

        status, payload = self.post(
            "/luggage/items", tag="B1", origin_station="A",
            claim_station="C", credential="PW")
        self.assertEqual(status, 201)

        status, payload = self.post(
            "/luggage/seals", box_no="X", station="A", tags=["B1"])
        self.assertEqual(status, 201)
        seal_id = payload["seal"]["seal_id"]

        status, payload = self.post(
            "/luggage/dispatches", train_id="T1", seal_id=seal_id,
            boarding_station="A", alighting_station="B")
        self.assertEqual(status, 201)
        did = payload["dispatch"]["dispatch_id"]

        status, payload = self.call(
            "POST", "/luggage/dispatches/%s/receive" % did,
            {"op_id": self._oid(), "station": "B", "seal_intact": True,
             "seal_matches": True})
        self.assertEqual(status, 200)

        # open -> scan -> close with no shortage
        status, _ = self.call("POST", "/luggage/seals/%s/open" % seal_id,
                              {"op_id": self._oid(), "station": "B"})
        self.assertEqual(status, 200)
        status, payload = self.call(
            "POST", "/luggage/seals/%s/scan" % seal_id,
            {"op_id": self._oid(), "station": "B", "tags": ["B1"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["scanned"], ["B1"])
        status, payload = self.call(
            "POST", "/luggage/seals/%s/close" % seal_id,
            {"op_id": self._oid(), "station": "B"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["result"]["missing_tags"], [])

    def test_error_envelope_and_idempotency_over_http(self):
        self.post("/luggage/trains", train_id="T1",
                  stops=[{"seq": 1, "name": "A"}, {"seq": 2, "name": "B"}])
        # missing op id
        status, payload = self.call(
            "POST", "/luggage/items",
            {"tag": "B1", "origin_station": "A", "claim_station": "B",
             "credential": "p"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "MISSING_OP_ID")

        # fixed op id: first creates, replay returns same result, conflict 409
        body = {"op_id": "FIXED-1", "tag": "B9", "origin_station": "A",
                "claim_station": "B", "credential": "p"}
        s1, p1 = self.call("POST", "/luggage/items", body)
        s2, p2 = self.call("POST", "/luggage/items", dict(body))
        self.assertEqual((s1, s2), (201, 200))
        self.assertFalse(p1["replayed"])
        self.assertTrue(p2["replayed"])
        conflict = dict(body, tag="OTHER")
        s3, p3 = self.call("POST", "/luggage/items", conflict)
        self.assertEqual(s3, 409)
        self.assertEqual(p3["error"]["code"], "OP_ID_CONFLICT")

        # 404 envelope for unknown resources
        status, payload = self.call("GET", "/luggage/items/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "ITEM_NOT_FOUND")

    def test_query_filters_and_loose_stock(self):
        self.post("/luggage/trains", train_id="T1",
                  stops=[{"seq": 1, "name": "A"}, {"seq": 2, "name": "B"}])
        self.post("/luggage/items", tag="B1", origin_station="A",
                  claim_station="B", credential="p")
        status, payload = self.call("GET", "/luggage/items?station=A")
        self.assertEqual(status, 200)
        self.assertEqual([i["tag"] for i in payload["items"]], ["B1"])
        status, payload = self.call("GET", "/luggage/items?custody=missing")
        self.assertEqual(payload["items"], [])
        status, payload = self.call("GET", "/luggage/stock/A")
        self.assertEqual([i["tag"] for i in payload["loose_stock"]], ["B1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
