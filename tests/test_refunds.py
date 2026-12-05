"""Tests for the post-journey refund ledger and the independent terminal."""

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

from railguard.http_api import make_server as make_rg_server
from railguard.refund import (ACCOUNT_REFUNDED, ACCOUNT_RELEASED,
                              CONNECTION_FULFILLED, NOT_FULFILLED,
                              ORIGINAL_RIDDEN, PENDING, RefundError,
                              RefundService, TerminalClient)
from railguard.refund_terminal import (CANCEL_PENDING, PAID, CANCELLED,
                                       TerminalLedger,
                                       make_terminal_server)
from railguard.service import RailService
from data.samples import train_a

FEN = lambda n: n


def http_json(method, url, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {}
        return exc.code, payload


class TerminalHarness:
    """In-process refund terminal HTTP server on an ephemeral port."""

    def __init__(self, root=None):
        self.root = root or tempfile.mkdtemp(prefix="rt-test-")
        self.httpd = make_terminal_server("127.0.0.1", 0, self.root)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02),
            daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.port
        self.client = TerminalClient(self.base, timeout=5)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.root, ignore_errors=True)


class RefundBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="rg-refund-")
        self.term = TerminalHarness()
        self.svc = RefundService(self.root, terminal_url=self.term.base)

    def tearDown(self):
        self.term.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    # -- builders ---------------------------------------------------------
    def order_payload(self, order_id="ORD1", segments=None, payments=None):
        return {
            "order_id": order_id,
            "segments": segments or [
                {"pid": "p1", "train_id": "train-A", "origin": 1, "dest": 3,
                 "amount": 800}],
            "payments": payments or [
                {"payment_id": "P1", "amount": 500, "method": "wechat"},
                {"payment_id": "P2", "amount": 300, "method": "alipay"}],
            "staff": "clerk",
        }

    def register(self, **kw):
        return self.svc.register_order(self.order_payload(**kw))

    def conclude(self, order_id="ORD1", seg="S1", status=NOT_FULFILLED,
                 base=0, basis="verified not travelled", **extra):
        body = {"segment": seg, "status": status, "basis": basis,
                "base_version": base, "staff": "clerk"}
        body.update(extra)
        return self.svc.add_conclusion(order_id, body)

    def request_refund(self, ref="R1", segments=("S1",), order_id="ORD1"):
        return self.svc.create_request(order_id, {
            "ref_no": ref, "segments": list(segments), "staff": "clerk"})

    def pay_instructions(self, order_view):
        for ins in order_view["instructions"]:
            self.term.client.pay(ins["instruction_id"], note="test payout")

    def cancel_instructions(self, order_view):
        for ins in order_view["instructions"]:
            self.term.client.cancel(ins["instruction_id"], reason="test cancel")


class TestRegistration(RefundBase):
    def test_register_happy_path_and_totals(self):
        view = self.register()
        self.assertEqual(view["order_id"], "ORD1")
        self.assertEqual(view["totals"]["segment_amount"], 800)
        self.assertEqual(view["totals"]["payment_amount"], 800)
        s = view["segments"][0]
        self.assertEqual(s["segment_id"], "S1")
        self.assertEqual(s["status"], PENDING)
        self.assertEqual(s["conclusion_version"], 0)
        self.assertEqual(s["eligible_balance"], 800)
        self.assertEqual([p["payment_id"] for p in view["payments"]],
                         ["P1", "P2"])
        self.assertEqual(view["payments"][0]["available"], 500)

    def test_zero_segment_amount_allowed_when_totals_balance(self):
        # A zero-实收 segment is legal; the positive segment and the flows
        # still have to agree in total.
        view = self.svc.register_order({
            "order_id": "ZERO",
            "segments": [
                {"pid": "p0", "train_id": "T", "origin": 1, "dest": 2,
                 "amount": 0},
                {"pid": "p1", "train_id": "T", "origin": 2, "dest": 3,
                 "amount": 300}],
            "payments": [{"payment_id": "P1", "amount": 300}],
        })
        self.assertEqual(view["totals"]["segment_amount"], 300)
        zero_seg = view["segments"][0]
        self.assertEqual(zero_seg["amount"], 0)
        self.assertEqual(zero_seg["eligible_balance"], 0)
        # a zero-balance segment can never be selected for a refund
        self.svc.add_conclusion("ZERO", {"segment": "S1",
                                         "status": NOT_FULFILLED, "basis": "x",
                                         "base_version": 0})
        with self.assertRaises(RefundError) as cm:
            self.svc.create_request("ZERO", {"ref_no": "R0",
                                              "segments": ["S1"]})
        self.assertEqual(cm.exception.code, "NO_REFUNDABLE_BALANCE")

    def test_zero_amount_segment_with_matching_zero_flows_rejected(self):
        # payment flows are strictly positive, so an all-zero segment order
        # cannot balance unless another segment carries the total.
        with self.assertRaises(RefundError) as cm:
            self.svc.register_order({
                "order_id": "ZERO",
                "segments": [{"pid": "p", "train_id": "T", "origin": 1,
                              "dest": 2, "amount": 0}],
                "payments": [{"payment_id": "P1", "amount": 1}],
            })
        self.assertEqual(cm.exception.code, "AMOUNT_MISMATCH")

    def test_amount_mismatch_rejected(self):
        with self.assertRaises(RefundError) as cm:
            self.svc.register_order(self.order_payload(
                payments=[{"payment_id": "P1", "amount": 700},
                          {"payment_id": "P2", "amount": 90}]))
        self.assertEqual(cm.exception.code, "AMOUNT_MISMATCH")
        self.assertEqual(cm.exception.detail["segment_total"], 800)
        self.assertEqual(cm.exception.detail["payment_total"], 790)

    def test_bad_amounts_rejected(self):
        base = self.order_payload()
        bad_segment = json.loads(json.dumps(base))
        bad_segment["segments"][0]["amount"] = -1
        with self.assertRaises(RefundError) as cm:
            self.svc.register_order(bad_segment)
        self.assertEqual(cm.exception.code, "BAD_AMOUNT")

        bad_pay = json.loads(json.dumps(base))
        bad_pay["payments"][0]["amount"] = 0
        with self.assertRaises(RefundError) as cm:
            self.svc.register_order(bad_pay)
        self.assertEqual(cm.exception.code, "BAD_AMOUNT")

        bool_amount = json.loads(json.dumps(base))
        bool_amount["segments"][0]["amount"] = True
        with self.assertRaises(RefundError):
            self.svc.register_order(bool_amount)

    def test_duplicate_segment_key_rejected(self):
        payload = self.order_payload(segments=[
            {"pid": "p1", "train_id": "T1", "origin": 1, "dest": 3,
             "amount": 300},
            {"pid": "p1", "train_id": "T1", "origin": 1, "dest": 3,
             "amount": 500},
        ], payments=[{"payment_id": "P1", "amount": 800}])
        with self.assertRaises(RefundError) as cm:
            self.svc.register_order(payload)
        self.assertEqual(cm.exception.code, "DUPLICATE_SEGMENT")

    def test_same_interval_different_train_allowed(self):
        view = self.svc.register_order({
            "order_id": "MULTI",
            "segments": [
                {"pid": "p1", "train_id": "T1", "origin": 1, "dest": 2,
                 "amount": 100},
                {"pid": "p1", "train_id": "T2", "origin": 1, "dest": 2,
                 "amount": 200}],
            "payments": [{"payment_id": "P1", "amount": 300}],
        })
        self.assertEqual(len(view["segments"]), 2)

    def test_duplicate_order_and_payment_rejected(self):
        self.register()
        with self.assertRaises(RefundError) as cm:
            self.register()
        self.assertEqual(cm.exception.code, "ORDER_EXISTS")

        with self.assertRaises(RefundError) as cm:
            self.svc.register_order(self.order_payload(
                order_id="ORD2",
                payments=[{"payment_id": "P1", "amount": 500},
                          {"payment_id": "P1", "amount": 300}]))
        self.assertEqual(cm.exception.code, "DUPLICATE_PAYMENT")

    def test_train_stops_enriched_and_validated(self):
        rail_root = tempfile.mkdtemp(prefix="rg-train-")
        try:
            rail = RailService(rail_root)
            rail.create(train_a())
            svc = RefundService(self.root, terminal_url=self.term.base,
                               rail=rail)
            view = svc.register_order({
                "order_id": "TORDER",
                "segments": [{"pid": "p7", "train_id": "train-A",
                              "origin": 3, "dest": 4, "amount": 100}],
                "payments": [{"payment_id": "P1", "amount": 100}],
            })
            seg = view["segments"][0]
            self.assertEqual(seg["origin_name"], "Hillcrest")
            self.assertEqual(seg["dest_name"], "Oakfield")
            ev = svc.segment_evidence("TORDER", "S1")
            self.assertTrue(ev["train_known"])
            self.assertEqual(ev["hints"]["stop_names"]["origin"], "Hillcrest")
            self.assertIsNotNone(ev["hints"]["passenger_on_train"])

            with self.assertRaises(RefundError) as cm:
                svc.register_order({
                    "order_id": "BADSTOP",
                    "segments": [{"pid": "p7", "train_id": "train-A",
                                  "origin": 3, "dest": 99, "amount": 100}],
                    "payments": [{"payment_id": "P1", "amount": 100}],
                })
            self.assertEqual(cm.exception.code, "BAD_STOP")
        finally:
            shutil.rmtree(rail_root, ignore_errors=True)

    def test_unknown_order_404(self):
        with self.assertRaises(RefundError) as cm:
            self.svc.get_order("nope")
        self.assertEqual(cm.exception.status, 404)


class TestConclusions(RefundBase):
    def test_versioned_corrections_and_history(self):
        self.register()
        c1 = self.conclude(base=0, status=NOT_FULFILLED,
                           basis="柜台核实未乘车")
        self.assertEqual(c1["conclusion"]["version"], 1)
        self.assertEqual(c1["segment"]["conclusion_version"], 1)
        c2 = self.conclude(base=1, status=CONNECTION_FULFILLED,
                           basis="补报 B1 接续记录 SUPP-1",
                           evidence=[{"type": "supplement_record",
                                      "ref": "SUPP-1", "detail": "used B1"}])
        self.assertEqual(c2["conclusion"]["version"], 2)
        view = self.svc.get_order("ORD1")
        seg = view["segments"][0]
        self.assertEqual(seg["status"], CONNECTION_FULFILLED)
        self.assertEqual(len(seg["conclusion_history"]), 2)
        self.assertEqual(seg["conclusion_history"][0]["status"], NOT_FULFILLED)
        self.assertEqual(seg["conclusion_history"][1]["evidence"][0]["ref"],
                         "SUPP-1")

    def test_stale_base_version_rejected(self):
        self.register()
        self.conclude(base=0)
        with self.assertRaises(RefundError) as cm:
            self.conclude(base=0)  # current is 1
        self.assertEqual(cm.exception.code, "CONCLUSION_VERSION_STALE")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.detail["current_version"], 1)
        # the rejected correction did not append anything
        view = self.svc.get_order("ORD1")
        self.assertEqual(len(view["segments"][0]["conclusion_history"]), 1)

    def test_bad_status_and_missing_basis(self):
        self.register()
        with self.assertRaises(RefundError):
            self.conclude(status="maybe")
        with self.assertRaises(RefundError) as cm:
            self.svc.add_conclusion("ORD1", {"segment": "S1",
                                             "status": NOT_FULFILLED,
                                             "base_version": 0})
        self.assertEqual(cm.exception.code, "MISSING_BASIS")

    def test_pending_segment_not_refundable(self):
        self.register()  # stays pending
        with self.assertRaises(RefundError) as cm:
            self.request_refund()
        self.assertEqual(cm.exception.code, "SEGMENT_NOT_REFUNDABLE")
        self.assertEqual(cm.exception.status, 409)


class TestAllocationAndIdempotency(RefundBase):
    def test_cross_flow_allocation_in_payment_order(self):
        self.register()
        self.conclude()
        result = self.request_refund()
        allocs = result["request"]["items"][0]["allocations"]
        self.assertEqual([(a["payment_id"], a["amount"]) for a in allocs],
                         [("P1", 500), ("P2", 300)])
        # instructions are fixed records with segment + flow links
        view = result["order"]
        self.assertEqual(len(view["instructions"]), 2)
        for ins in view["instructions"]:
            self.assertEqual(ins["segment_id"], "S1")
            self.assertEqual(ins["accounting"], "occupied")
            self.assertEqual(ins["dispatch"]["state"], "sent")

    def test_greedy_allocation_across_many_segments(self):
        payload = {
            "order_id": "BIG",
            "segments": [
                {"pid": "p1", "train_id": "T", "origin": 1, "dest": 2,
                 "amount": 800},
                {"pid": "p2", "train_id": "T", "origin": 2, "dest": 3,
                 "amount": 600},
                {"pid": "p3", "train_id": "T", "origin": 3, "dest": 4,
                 "amount": 100}],
            "payments": [
                {"payment_id": "Q1", "amount": 500},
                {"payment_id": "Q2", "amount": 700},
                {"payment_id": "Q3", "amount": 300}],
        }
        self.svc.register_order(payload)
        for sid in ("S1", "S2", "S3"):
            self.svc.add_conclusion("BIG", {"segment": sid,
                                            "status": NOT_FULFILLED,
                                            "basis": "ok", "base_version": 0})
        result = self.svc.create_request("BIG", {"ref_no": "R1",
                                                 "segments": ["S1", "S2", "S3"]})
        rows = result["order"]["correspondence"]
        got = [(r["segment_id"], r["payment_id"], r["amount"]) for r in rows]
        self.assertEqual(got, [
            ("S1", "Q1", 500), ("S1", "Q2", 300),
            ("S2", "Q2", 400), ("S2", "Q3", 200),
            ("S3", "Q3", 100)])

    def test_same_ref_no_same_content_replays_original(self):
        self.register()
        self.conclude()
        first = self.request_refund(ref="R1")
        ids1 = list(first["request"]["instruction_ids"])
        second = self.request_refund(ref="R1")
        self.assertTrue(second["replayed"])
        self.assertEqual(second["request"]["instruction_ids"], ids1)
        # progress is read live from the ledger
        self.pay_instructions(first["order"])
        self.svc.reconcile_order("ORD1")
        third = self.request_refund(ref="R1")
        self.assertEqual(third["request"]["progress"]["final_paid"], 2)
        self.assertEqual(third["request"]["instruction_ids"], ids1)

    def test_same_ref_no_changed_content_rejected(self):
        self.register()
        self.conclude()
        self.request_refund(ref="R1", segments=("S1",))
        # identical content is a replay, not a conflict
        replay = self.request_refund(ref="R1", segments=("S1",))
        self.assertTrue(replay["replayed"])

        # a second order with two segments proves content binding
        self.svc.register_order({
            "order_id": "ORD2",
            "segments": [
                {"pid": "p1", "train_id": "T", "origin": 1, "dest": 2,
                 "amount": 100},
                {"pid": "p2", "train_id": "T", "origin": 2, "dest": 3,
                 "amount": 200}],
            "payments": [{"payment_id": "P1", "amount": 300}]})
        self.svc.add_conclusion("ORD2", {"segment": "S1",
                                         "status": NOT_FULFILLED, "basis": "a",
                                         "base_version": 0})
        self.svc.add_conclusion("ORD2", {"segment": "S2",
                                         "status": NOT_FULFILLED, "basis": "b",
                                         "base_version": 0})
        self.svc.create_request("ORD2", {"ref_no": "R9", "segments": ["S1"]})
        with self.assertRaises(RefundError) as cm:
            self.svc.create_request("ORD2", {"ref_no": "R9",
                                              "segments": ["S2"]})
        self.assertEqual(cm.exception.code, "REF_NO_CONFLICT")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.detail["existing_segments"], ["S1"])
        self.assertEqual(cm.exception.detail["submitted_segments"], ["S2"])

    def test_concurrent_distinct_requests_cannot_over_refund(self):
        self.register(order_id="RACE",
                      segments=[{"pid": "p1", "train_id": "T", "origin": 1,
                                 "dest": 2, "amount": 1000}],
                      payments=[{"payment_id": "P1", "amount": 1000}])
        self.svc.add_conclusion("RACE", {"segment": "S1",
                                         "status": NOT_FULFILLED, "basis": "x",
                                         "base_version": 0})
        outcomes = []

        def worker(i):
            try:
                res = self.svc.create_request(
                    "RACE", {"ref_no": "R%d" % i, "segments": ["S1"]})
                outcomes.append(("ok", res["request"]["ref_no"],
                                 sum(a["amount"] for it in
                                     res["request"]["items"]
                                     for a in it["allocations"])))
            except RefundError as exc:
                outcomes.append(("err", exc.code, 0))

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        accepted = [o for o in outcomes if o[0] == "ok"]
        refused = [o for o in outcomes if o[0] == "err"]
        self.assertEqual(len(accepted), 1, outcomes)
        self.assertEqual(accepted[0][2], 1000)
        self.assertTrue(all(o[1] == "NO_REFUNDABLE_BALANCE" for o in refused))
        view = self.svc.get_order("RACE")
        occupied = sum(i["amount"] for i in view["instructions"]
                       if i["accounting"] == "occupied")
        self.assertEqual(occupied, 1000)
        # terminal side never saw more than the one instruction amount
        term_records = self.term.client._call("GET", "/instructions")
        total_at_terminal = sum(r["amount"] for r in term_records["instructions"])
        self.assertEqual(total_at_terminal, 1000)

    def test_concurrent_same_ref_serializes_to_one_request(self):
        self.register(order_id="RACE2",
                      segments=[{"pid": "p1", "train_id": "T", "origin": 1,
                                 "dest": 2, "amount": 500}],
                      payments=[{"payment_id": "P1", "amount": 500}])
        self.svc.add_conclusion("RACE2", {"segment": "S1",
                                          "status": NOT_FULFILLED, "basis": "x",
                                          "base_version": 0})
        ids = []
        lock = threading.Lock()

        def worker():
            res = self.svc.create_request(
                "RACE2", {"ref_no": "SAME", "segments": ["S1"]})
            with lock:
                ids.append(tuple(res["request"]["instruction_ids"]))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(ids)), 1)
        view = self.svc.get_order("RACE2")
        self.assertEqual(len(view["requests"]), 1)
        self.assertEqual(len(view["instructions"]), 1)


class TestReconciliation(RefundBase):
    def test_paid_result_reconciled_and_idempotent_after_restart(self):
        self.register()
        self.conclude()
        result = self.request_refund()
        self.pay_instructions(result["order"])

        # A brand-new service instance (process restart) on the same root
        # must still be able to clear the result by querying the terminal.
        svc2 = RefundService(self.root, terminal_url=self.term.base)
        rec = svc2.reconcile_order("ORD1")
        self.assertEqual(len(rec["report"]["settled_paid"]), 2)
        view = svc2.get_order("ORD1")
        seg = view["segments"][0]
        self.assertEqual(seg["refunded"], 800)
        self.assertEqual(seg["inflight"], 0)
        self.assertEqual(seg["eligible_balance"], 0)
        self.assertEqual([(p["payment_id"], p["refunded"], p["available"])
                          for p in view["payments"]],
                         [("P1", 500, 0), ("P2", 300, 0)])
        self.assertTrue(all(i["accounting"] == ACCOUNT_REFUNDED
                            for i in view["instructions"]))

        # second reconcile changes nothing and does not double-count
        rec2 = svc2.reconcile_order("ORD1")
        self.assertEqual(rec2["report"]["settled_paid"], [])
        view2 = svc2.get_order("ORD1")
        self.assertEqual(view2["totals"]["refunded"], 800)

    def test_cancelled_result_releases_quota_and_allows_reapplication(self):
        self.register(order_id="CAN",
                      segments=[{"pid": "p1", "train_id": "T", "origin": 1,
                                 "dest": 2, "amount": 600}],
                      payments=[{"payment_id": "Q1", "amount": 200},
                                {"payment_id": "Q2", "amount": 400}])
        self.svc.add_conclusion("CAN", {"segment": "S1",
                                        "status": NOT_FULFILLED, "basis": "x",
                                        "base_version": 0})
        result = self.svc.create_request("CAN", {"ref_no": "R1",
                                                  "segments": ["S1"]})
        self.assertEqual(len(result["request"]["instruction_ids"]), 2)
        self.cancel_instructions(result["order"])

        svc2 = RefundService(self.root, terminal_url=self.term.base)
        rec = svc2.reconcile_order("CAN")
        self.assertEqual(len(rec["report"]["settled_cancelled"]), 2)
        view = svc2.get_order("CAN")
        self.assertEqual(view["segments"][0]["refunded"], 0)
        self.assertEqual(view["segments"][0]["released"], 600)
        self.assertEqual(view["segments"][0]["inflight"], 0)
        self.assertEqual(view["segments"][0]["eligible_balance"], 600)
        self.assertEqual([p["available"] for p in view["payments"]], [200, 400])

        # still eligible segment can be re-requested; new fixed instructions
        result2 = svc2.create_request("CAN", {"ref_no": "R2",
                                             "segments": ["S1"]})
        allocs = result2["request"]["items"][0]["allocations"]
        self.assertEqual([(a["payment_id"], a["amount"]) for a in allocs],
                         [("Q1", 200), ("Q2", 400)])
        old_ids = set(result["request"]["instruction_ids"])
        new_ids = set(result2["request"]["instruction_ids"])
        self.assertTrue(old_ids.isdisjoint(new_ids))
        self.assertEqual(len(svc2.get_order("CAN")["instructions"]), 4)

    def test_correction_to_fulfilled_triggers_cancel_and_release(self):
        self.register()
        self.conclude(status=NOT_FULFILLED, base=0)
        result = self.request_refund()
        # correction arrives after the refund was issued
        out = self.conclude(base=1, status=ORIGINAL_RIDDEN,
                            basis="late original-train ride record")
        self.assertEqual(out["segment"]["status"], ORIGINAL_RIDDEN)
        self.assertEqual(out["segment"]["released"], 800)
        self.assertEqual(out["segment"]["inflight"], 0)
        self.assertEqual(sorted(out["reconcile"]["settled_cancelled"]),
                         sorted(result["request"]["instruction_ids"]))
        view = self.svc.get_order("ORD1")
        self.assertEqual(view["totals"]["review_amount"], 0)
        self.assertTrue(all(i["accounting"] == ACCOUNT_RELEASED
                            for i in view["instructions"]))

    def test_correction_on_never_dispatched_instruction_uses_tombstone(self):
        # Simulate a request whose instructions were persisted as queued but
        # never reached the terminal (crash between the two ledger saves).
        self.register(order_id="Q",
                      segments=[{"pid": "p1", "train_id": "T", "origin": 1,
                                 "dest": 2, "amount": 100}],
                      payments=[{"payment_id": "P1", "amount": 100}])
        self.svc.add_conclusion("Q", {"segment": "S1",
                                      "status": NOT_FULFILLED, "basis": "x",
                                      "base_version": 0})
        iid = "INS-Q-QUEUED-001-deadbeef"
        now = 1700000000.0
        with self.svc._lock:
            ledger = self.svc._load_ledger()
            order = ledger["orders"]["Q"]
            order["instructions"][iid] = {
                "instruction_id": iid, "order_id": "Q",
                "request_id": "req-fake", "ref_no": "RQ", "seq": 1,
                "segment_id": "S1", "payment_id": "P1", "amount": 100,
                "created_at": now,
                "dispatch": {"state": "queued", "attempts": 0,
                             "last_error": None, "sent_at": None},
                "terminal_state": None,
                "cancel": {"requested": False, "requested_at": None,
                           "delivered": False, "last_error": None},
                "accounting": "occupied", "settled_at": None,
                "release_reason": None}
            order["instruction_ids"].append(iid)
            order["requests"].append({
                "request_id": "req-fake", "ref_no": "RQ",
                "content": {"segments": ["S1"]},
                "content_hash": "x", "staff": "", "note": "",
                "created_at": now,
                "items": [{"segment_id": "S1", "refund_amount": 100,
                           "allocations": [{"payment_id": "P1", "amount": 100,
                                            "instruction_id": iid}]}],
                "instruction_ids": [iid]})
            self.svc._save(ledger)

        out = self.svc.add_conclusion("Q", {"segment": "S1",
                                           "status": ORIGINAL_RIDDEN,
                                           "basis": "late ride report",
                                           "base_version": 1})
        seg = out["segment"]
        self.assertEqual(seg["released"], 100)
        self.assertEqual(seg["inflight"], 0)
        self.assertIn(iid, out["reconcile"]["settled_cancelled"])
        # the terminal only ever saw the cancel first -> tombstone
        rec = self.term.client.get(iid)
        self.assertEqual(rec["status"], CANCEL_PENDING)

    def test_paid_before_correction_becomes_refunded_and_flagged_review(self):
        self.register()
        self.conclude()
        result = self.request_refund()
        # terminal pays before the late ride report arrives
        self.pay_instructions(result["order"])
        out = self.conclude(base=1, status=CONNECTION_FULFILLED,
                            basis="late supplementary connection record")
        seg = out["segment"]
        self.assertEqual(seg["status"], CONNECTION_FULFILLED)
        self.assertEqual(seg["refunded"], 800)
        self.assertEqual(seg["inflight"], 0)
        self.assertEqual(seg["review_amount"], 800)  # for finance review
        # cancel attempt hit the paid terminal and was recorded as conflict,
        # but reconciliation settled via the verified paid result
        paid_settled = set(out["reconcile"]["settled_paid"])
        self.assertEqual(paid_settled,
                         set(result["request"]["instruction_ids"]))
        view = self.svc.get_order("ORD1")
        self.assertEqual(view["totals"]["review_amount"], 800)
        # no automatic clawback / no new instructions
        self.assertEqual(len(view["instructions"]), 2)
        rows = [r for r in view["correspondence"]
                if r["accounting"] == ACCOUNT_REFUNDED]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["segment_status"] == CONNECTION_FULFILLED
                            for r in rows))

    def test_terminal_down_keeps_occupancy_and_recovers_later(self):
        import socket
        self.register()
        self.conclude()
        # find a closed local port and point a service at it
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        dead = RefundService(self.root,
                             terminal_url="http://127.0.0.1:%d" % dead_port)
        result = dead.create_request("ORD1", {"ref_no": "R1",
                                              "segments": ["S1"]})
        self.assertEqual(result["request"]["progress"]["open"], 2)
        view = dead.get_order("ORD1")
        self.assertTrue(all(i["dispatch"]["state"] == "failed"
                            for i in view["instructions"]))
        # bring the real terminal back into the loop via reconcile on svc
        rec = self.svc.reconcile_order("ORD1")
        self.assertEqual(len(rec["report"]["dispatched"]), 2)
        self.assertEqual(rec["report"]["errors"], [])
        view = self.svc.get_order("ORD1")
        self.assertTrue(all(i["dispatch"]["state"] == "sent"
                            for i in view["instructions"]))


class TestTerminalRules(unittest.TestCase):
    def test_pay_and_cancel_are_one_terminal_state(self):
        root = tempfile.mkdtemp(prefix="rt-unit-")
        try:
            led = TerminalLedger(root)
            rec, created = led.accept("INS-1", 100)
            self.assertTrue(created)
            self.assertEqual(rec["status"], "accepted")
            led.pay("INS-1")
            self.assertEqual(led.get("INS-1")["status"], PAID)
            with self.assertRaises(Exception) as cm:
                led.cancel("INS-1")
            self.assertEqual(cm.exception.code, "TERMINAL_FINAL")
            # pay replay is idempotent and keeps the paid state
            again = led.pay("INS-1")
            self.assertEqual(again["status"], PAID)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_cancel_first_tombstone_blocks_late_instruction_payout(self):
        root = tempfile.mkdtemp(prefix="rt-unit-")
        try:
            led = TerminalLedger(root)
            tomb = led.cancel("INS-EARLY", reason="correction raced ahead")
            self.assertEqual(tomb["status"], CANCEL_PENDING)
            self.assertTrue(tomb["cancel_before_arrival"])
            # the original instruction arrives late
            rec, created = led.accept("INS-EARLY", 999)
            self.assertTrue(created)
            self.assertEqual(rec["status"], CANCELLED)
            self.assertTrue(rec["cancel_before_arrival"])
            with self.assertRaises(Exception) as cm:
                led.pay("INS-EARLY")
            self.assertEqual(cm.exception.code, "TERMINAL_FINAL")
            self.assertEqual(cm.exception.detail["current_state"], CANCELLED)
            self.assertEqual(led.get("INS-EARLY")["status"], CANCELLED)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_cancel_wins_race_when_cancel_completes_first(self):
        root = tempfile.mkdtemp(prefix="rt-unit-")
        try:
            led = TerminalLedger(root)
            led.accept("INS-RACE", 50)
            led.cancel("INS-RACE")
            with self.assertRaises(Exception) as cm:
                led.pay("INS-RACE")
            self.assertEqual(cm.exception.code, "TERMINAL_FINAL")
            self.assertEqual(led.get("INS-RACE")["decided_by"], "cancel")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_terminal_restart_persists_terminal_state(self):
        root = tempfile.mkdtemp(prefix="rt-unit-")
        try:
            led1 = TerminalLedger(root)
            led1.accept("INS-P", 100)
            led1.pay("INS-P")
            led1.accept("INS-C", 200)
            led1.cancel("INS-C")
            led1.cancel("INS-TOMB")  # tombstone
            del led1
            led2 = TerminalLedger(root)  # simulate independent restart
            self.assertEqual(led2.get("INS-P")["status"], PAID)
            self.assertEqual(led2.get("INS-C")["status"], CANCELLED)
            self.assertEqual(led2.get("INS-TOMB")["status"], CANCEL_PENDING)
            # late instruction after restart still forced cancelled
            rec, _ = led2.accept("INS-TOMB", 5)
            self.assertEqual(rec["status"], CANCELLED)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_amount_mismatch_on_reaccept(self):
        root = tempfile.mkdtemp(prefix="rt-unit-")
        try:
            led = TerminalLedger(root)
            led.accept("INS-X", 100)
            with self.assertRaises(Exception) as cm:
                led.accept("INS-X", 200)
            self.assertEqual(cm.exception.code,
                             "INSTRUCTION_AMOUNT_MISMATCH")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class TestRefundHttp(unittest.TestCase):
    def setUp(self):
        self.rg_root = tempfile.mkdtemp(prefix="rg-http-")
        self.term = TerminalHarness()
        self.httpd = make_rg_server("127.0.0.1", 0, self.rg_root,
                                    refund_terminal_url=self.term.base)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02),
            daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.term.stop()
        shutil.rmtree(self.rg_root, ignore_errors=True)

    def post(self, path, body):
        return http_json("POST", self.base + path, body)

    def get(self, path):
        return http_json("GET", self.base + path)

    def test_full_http_flow_and_error_envelope(self):
        # create the train so evidence cross-check is live
        status, out = self.post("/trains", train_a())
        self.assertEqual(status, 201, out)

        status, out = self.post("/refunds/orders", {
            "order_id": "HTTP1",
            "segments": [{"pid": "p7", "train_id": "train-A",
                          "origin": 3, "dest": 4, "amount": 1234}],
            "payments": [{"payment_id": "P1", "amount": 1234}]})
        self.assertEqual(status, 201, out)
        self.assertTrue(out["ok"])

        status, out = self.post(
            "/refunds/orders/HTTP1/conclusions",
            {"segment": "S1", "status": NOT_FULFILLED, "basis": "http check",
             "base_version": 0})
        self.assertEqual(status, 200, out)

        status, out = self.post("/refunds/orders/HTTP1/requests",
                                {"ref_no": "R1", "segments": ["S1"]})
        self.assertEqual(status, 201, out)
        iid = out["request"]["instruction_ids"][0]

        # same number + same content -> replay 200
        status, out2 = self.post("/refunds/orders/HTTP1/requests",
                                 {"ref_no": "R1", "segments": ["S1"]})
        self.assertEqual(status, 200)
        self.assertTrue(out2["replayed"])
        self.assertEqual(out2["request"]["instruction_ids"], [iid])

        # stale conclusion version -> 409 envelope
        status, out = self.post(
            "/refunds/orders/HTTP1/conclusions",
            {"segment": "S1", "status": NOT_FULFILLED, "basis": "again",
             "base_version": 0})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"]["code"], "CONCLUSION_VERSION_STALE")

        # terminal pays (simulated), service still shows in-flight
        st, _ = http_json("POST",
                          "%s/instructions/%s/pay" % (self.term.base, iid),
                          {"note": "http demo"})
        self.assertEqual(st, 200)
        status, out = self.get("/refunds/orders/HTTP1")
        self.assertEqual(status, 200)
        seg = out["order"]["segments"][0]
        self.assertEqual(seg["inflight"], 1234)
        self.assertEqual(seg["refunded"], 0)

        # restart the RailGuard HTTP service on the same root/port
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd = make_rg_server("127.0.0.1", self.port, self.rg_root,
                                    refund_terminal_url=self.term.base)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.02),
            daemon=True)
        self.thread.start()

        status, out = self.post("/refunds/orders/HTTP1/reconcile", {})
        self.assertEqual(status, 200, out)
        self.assertIn(iid, out["report"]["settled_paid"])

        status, out = self.get("/refunds/orders/HTTP1")
        seg = out["order"]["segments"][0]
        self.assertEqual(seg["refunded"], 1234)
        self.assertEqual(seg["inflight"], 0)
        row = [r for r in out["order"]["correspondence"]
               if r["instruction_id"] == iid][0]
        self.assertEqual(row["payment_id"], "P1")
        self.assertEqual(row["terminal_state"], "paid")
        self.assertEqual(row["accounting"], ACCOUNT_REFUNDED)

        # evidence endpoint works over HTTP
        status, out = self.get(
            "/refunds/orders/HTTP1/segments/S1/evidence")
        self.assertEqual(status, 200)
        self.assertTrue(out["evidence"]["train_known"])

        # list endpoint
        status, out = self.get("/refunds/orders")
        self.assertEqual(status, 200)
        self.assertEqual([o["order_id"] for o in out["orders"]], ["HTTP1"])

        # unknown order -> 404 envelope
        status, out = self.get("/refunds/orders/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"]["code"], "REFUND_ORDER_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
