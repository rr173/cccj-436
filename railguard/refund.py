"""Post-journey refund registration, conclusion tracking and reconciliation.

This module adds the refund half of RailGuard on top of the existing train
service.  It is deliberately persistence-first: every accepted refund
request is fixed as payment *instructions* (amount, original payment flow and
station segment) before any money moves, and all occupancy is derived from
those immutable instruction records.

Money rules (all amounts are non-negative / positive integer fen)
-----------------------------------------------------------------
* An order lists, per passenger, the original train + station interval and
  the amount actually collected for that segment (``amount >= 0``).
* It also lists the original payment flows in payment order
  (``amount > 0``).  ``sum(segment amounts) == sum(flow amounts)``.
* ``(pid, train_id, origin, dest)`` is unique inside an order.
* A segment has a versioned conclusion history:
  ``pending`` (待核), ``original_ridden`` (原车已乘),
  ``connection_fulfilled`` (接续已履行), ``not_fulfilled`` (未履行).
  Corrections must carry the current ``base_version``.
* Only a current ``not_fulfilled`` segment is refundable.  A segment finished
  by a connection counts as fulfilled.  Seat plans / vouchers are advisory
  evidence only; they never decide the conclusion.

Occupancy / allocation
----------------------
For a segment the refundable balance is
``segment.amount - refunded - inflight`` where ``inflight`` is the sum of
instructions whose result is not yet finally accounted.  Allocation walks the
payment flows in original payment order and fills each flow's available
balance; one refund may span several flows.  Creating instructions occupies
both the segment and the flow quota until the terminal result is known:

* terminal ``paid`` + reconciliation  -> accounting ``refunded``
* terminal ``cancelled`` + confirmation -> accounting ``released`` (quota free)

Refund requests are idempotent under an order-local ``ref_no``: same number
+ same ordered segment content returns the original request and progress;
same number + different content is rejected.

The out-pay side is the independent :mod:`railguard.refund_terminal` process
accessed through :class:`TerminalClient`.  Reconciliation is idempotent and
safe after either side restarts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
import uuid
import urllib.error
import urllib.request

from .model import is_int, sequence
from .store import JsonStore

LEDGER_ID = "__refund_ledger__"
DEFAULT_TERMINAL_URL = "http://127.0.0.1:8766"

# Conclusion states.
PENDING = "pending"
ORIGINAL_RIDDEN = "original_ridden"
CONNECTION_FULFILLED = "connection_fulfilled"
NOT_FULFILLED = "not_fulfilled"
CONCLUSION_STATUSES = (PENDING, ORIGINAL_RIDDEN, CONNECTION_FULFILLED,
                       NOT_FULFILLED)
FULFILLED_STATUSES = (ORIGINAL_RIDDEN, CONNECTION_FULFILLED)
REFUNDABLE_STATUS = NOT_FULFILLED

# Instruction accounting states (local ledger truth).
ACCOUNT_OCCUPIED = "occupied"    # result not finally settled: quota held
ACCOUNT_REFUNDED = "refunded"   # terminal payout confirmed
ACCOUNT_RELEASED = "released"   # terminal cancel confirmed / withheld early


class RefundError(Exception):
    def __init__(self, code, message, status=400, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail

    def as_dict(self):
        d = {"code": self.code, "message": self.message}
        if self.detail is not None:
            d["detail"] = self.detail
        return d


class TerminalUnavailable(Exception):
    """The refund terminal could not be reached."""


class TerminalRemoteError(Exception):
    def __init__(self, status, code, message, detail=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


def _now():
    return time.time()


def _slug(text, limit=40):
    out = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(text))
    return out[:limit] or "x"


def _canonical_content(seg_ids):
    return json.dumps({"segments": seg_ids}, sort_keys=True,
                      separators=(",", ":"))


def _content_hash(seg_ids):
    return hashlib.sha256(_canonical_content(seg_ids).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Terminal HTTP client
# ---------------------------------------------------------------------------

class TerminalClient:
    """Tiny stdlib JSON client for the independent refund terminal."""

    def __init__(self, base_url=None, timeout=5.0):
        self.base_url = (base_url or os.environ.get(
            "RAILGUARD_REFUND_TERMINAL_URL") or DEFAULT_TERMINAL_URL).rstrip("/")
        self.timeout = timeout

    def _call(self, method, path, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8") or "{}")
            except (ValueError, OSError):
                payload = {}
            err = payload.get("error") or {}
            raise TerminalRemoteError(
                exc.code, err.get("code", "TERMINAL_HTTP_ERROR"),
                err.get("message", "terminal returned HTTP %s" % exc.code),
                err.get("detail"))
        except (urllib.error.URLError, OSError) as exc:
            raise TerminalUnavailable("%s: %s" % (type(exc).__name__, exc))

    def health(self):
        return self._call("GET", "/health")

    def accept_instruction(self, instruction_id, amount, memo=""):
        out = self._call("POST", "/instructions",
                         {"instruction_id": instruction_id, "amount": amount,
                          "memo": memo})
        return out.get("instruction", out)

    def pay(self, instruction_id, note=""):
        out = self._call("POST",
                         "/instructions/%s/pay" % _quote(instruction_id),
                         {"note": note})
        return out.get("instruction", out)

    def cancel(self, instruction_id, reason=""):
        out = self._call("POST",
                         "/instructions/%s/cancel" % _quote(instruction_id),
                         {"reason": reason})
        return out.get("instruction", out)

    def get(self, instruction_id):
        out = self._call("GET",
                         "/instructions/%s" % _quote(instruction_id))
        return out.get("instruction", out)


def _quote(iid):
    from urllib.parse import quote
    return quote(str(iid), safe="")


# ---------------------------------------------------------------------------
# Refund service / ledger
# ---------------------------------------------------------------------------

class RefundService:
    def __init__(self, root, terminal_url=None, rail=None, client=None):
        self.root = os.path.abspath(root)
        self.store = JsonStore(self.root)
        self.rail = rail
        self._lock = threading.RLock()
        self.client = client or TerminalClient(terminal_url)

    # -- ledger storage ---------------------------------------------------
    def _blank(self):
        return {"version": 1, "orders": {}}

    def _load_ledger(self):
        body = self.store.load(LEDGER_ID)
        if body is None:
            return self._blank()
        body.setdefault("orders", {})
        return body

    def _save(self, ledger, audit=None):
        self.store.save(LEDGER_ID, ledger, events=audit or None)

    # -- small view helpers ----------------------------------------------
    @staticmethod
    def _instructions(order):
        return [order["instructions"][iid]
                for iid in order.get("instruction_ids", [])
                if iid in order.get("instructions", {})]

    @staticmethod
    def _segment_totals(order, segment_id):
        refunded = inflight = released = 0
        for ins in RefundService._instructions(order):
            if ins["segment_id"] != segment_id:
                continue
            if ins["accounting"] == ACCOUNT_REFUNDED:
                refunded += ins["amount"]
            elif ins["accounting"] == ACCOUNT_OCCUPIED:
                inflight += ins["amount"]
            elif ins["accounting"] == ACCOUNT_RELEASED:
                released += ins["amount"]
        return refunded, inflight, released

    @staticmethod
    def _payment_totals(order, payment_id):
        refunded = inflight = released = 0
        for ins in RefundService._instructions(order):
            if ins["payment_id"] != payment_id:
                continue
            if ins["accounting"] == ACCOUNT_REFUNDED:
                refunded += ins["amount"]
            elif ins["accounting"] == ACCOUNT_OCCUPIED:
                inflight += ins["amount"]
            elif ins["accounting"] == ACCOUNT_RELEASED:
                released += ins["amount"]
        return refunded, inflight, released

    def _train_doc(self, train_id):
        if self.rail is None:
            return None
        try:
            if self.rail.store.exists(train_id):
                return self.rail._load(train_id)["doc"]
        except Exception:
            return None
        return None

    def _get_order(self, ledger, order_id):
        order = ledger["orders"].get(order_id)
        if order is None:
            raise RefundError("REFUND_ORDER_NOT_FOUND",
                              "no refund order %r" % order_id, 404)
        return order

    def _resolve_segment(self, order, ref):
        """Resolve a segment reference: segment_id string or natural key."""
        if isinstance(ref, str):
            for s in order["segments"]:
                if s["segment_id"] == ref:
                    return s
            raise RefundError("SEGMENT_NOT_FOUND",
                              "order %r has no segment %r"
                              % (order["order_id"], ref), 404)
        if isinstance(ref, dict):
            key = (ref.get("pid"), ref.get("train_id"),
                   ref.get("origin"), ref.get("dest"))
            for s in order["segments"]:
                if (s["pid"], s["train_id"], s["origin"], s["dest"]) == key:
                    return s
            raise RefundError("SEGMENT_NOT_FOUND",
                              "order %r has no segment %r"
                              % (order["order_id"], key), 404)
        raise RefundError("BAD_REQUEST",
                          "segment reference must be an id or a key object")

    # -- order registration ----------------------------------------------
    def register_order(self, raw):
        if not isinstance(raw, dict):
            raise RefundError("BAD_REQUEST", "order body must be an object")
        with self._lock:
            ledger = self._load_ledger()
            order_id = raw.get("order_id") or ("ORD-" + uuid.uuid4().hex[:10].upper())
            if not isinstance(order_id, str) or not order_id.strip():
                raise RefundError("BAD_REQUEST",
                                  "order_id must be a non-empty string")
            order_id = order_id.strip()
            if len(order_id) > 128:
                raise RefundError("BAD_REQUEST", "order_id too long")
            if order_id in ledger["orders"]:
                raise RefundError("ORDER_EXISTS",
                                  "refund order %r already registered" % order_id,
                                  409, {"order_id": order_id})

            raw_segments = raw.get("segments")
            raw_payments = raw.get("payments")
            if not isinstance(raw_segments, list) or not raw_segments:
                raise RefundError("BAD_REQUEST",
                                  "segments must be a non-empty list")
            if not isinstance(raw_payments, list) or not raw_payments:
                raise RefundError("BAD_REQUEST",
                                  "payments must be a non-empty list")

            segments, seen_keys = [], set()
            segment_total = 0
            train_cache = {}
            for i, sr in enumerate(raw_segments):
                if not isinstance(sr, dict):
                    raise RefundError("BAD_SEGMENT",
                                      "segments[%d] must be an object" % i)
                pid = sr.get("pid")
                train_id = sr.get("train_id")
                if not isinstance(pid, str) or not pid.strip():
                    raise RefundError("BAD_SEGMENT",
                                      "segments[%d].pid must be a string" % i)
                if not isinstance(train_id, str) or not train_id.strip():
                    raise RefundError("BAD_SEGMENT",
                                      "segments[%d].train_id is required "
                                      "(original train)" % i)
                pid, train_id = pid.strip(), train_id.strip()
                origin, dest = sr.get("origin"), sr.get("dest")
                if not is_int(origin) or not is_int(dest):
                    raise RefundError("BAD_STATION_INTERVAL",
                                      "segments[%d].origin/dest must be integer "
                                      "stop seqs" % i)
                if origin >= dest:
                    raise RefundError("BAD_STATION_INTERVAL",
                                      "segments[%d]: origin must precede dest" % i)
                amount = sr.get("amount")
                if not is_int(amount) or amount < 0:
                    raise RefundError("BAD_AMOUNT",
                                      "segments[%d].amount must be a non-negative "
                                      "integer of fen" % i)
                key = (pid, train_id, origin, dest)
                if key in seen_keys:
                    raise RefundError("DUPLICATE_SEGMENT",
                                      "same passenger %r on train %r interval "
                                      "%s->%s registered twice"
                                      % (pid, train_id, origin, dest), 409,
                                      {"key": {"pid": pid, "train_id": train_id,
                                               "origin": origin, "dest": dest}})
                seen_keys.add(key)

                doc = train_cache.get(train_id, "missing")
                if doc == "missing":
                    doc = self._train_doc(train_id)
                    train_cache[train_id] = doc
                origin_name = sr.get("origin_name")
                dest_name = sr.get("dest_name")
                train_known = doc is not None
                if train_known:
                    seqs = sequence(doc)
                    if origin not in seqs or dest not in seqs:
                        raise RefundError("BAD_STOP",
                                          "train %r has no stop seq %s or %s"
                                          % (train_id, origin, dest))
                    names = {s["seq"]: s["name"] for s in doc["stops"]}
                    origin_name = origin_name or names.get(origin)
                    dest_name = dest_name or names.get(dest)
                segments.append({
                    "segment_id": "S%d" % (i + 1),
                    "pid": pid,
                    "passenger_name": sr.get("passenger_name") or "",
                    "train_id": train_id,
                    "origin": origin,
                    "dest": dest,
                    "origin_name": origin_name or "",
                    "dest_name": dest_name or "",
                    "amount": amount,
                    "status": PENDING,
                    "conclusion_version": 0,
                    "conclusion_history": [],
                    "registered_at": _now(),
                })
                segment_total += amount

            payments, seen_payment_ids = [], set()
            payment_total = 0
            for i, pr in enumerate(raw_payments):
                if not isinstance(pr, dict):
                    raise RefundError("BAD_PAYMENT",
                                      "payments[%d] must be an object" % i)
                amount = pr.get("amount")
                if not is_int(amount) or amount <= 0:
                    raise RefundError("BAD_AMOUNT",
                                      "payments[%d].amount must be a positive "
                                      "integer of fen" % i)
                payment_id = pr.get("payment_id") or ("P%d" % (i + 1))
                if not isinstance(payment_id, str) or not payment_id.strip():
                    raise RefundError("BAD_PAYMENT",
                                      "payments[%d].payment_id must be a string" % i)
                payment_id = payment_id.strip()
                if payment_id in seen_payment_ids:
                    raise RefundError("DUPLICATE_PAYMENT",
                                      "payment flow id %r repeated" % payment_id,
                                      409)
                seen_payment_ids.add(payment_id)
                payments.append({
                    "payment_id": payment_id,
                    "seq": i + 1,
                    "amount": amount,
                    "method": pr.get("method", ""),
                    "paid_at": pr.get("paid_at"),
                    "memo": pr.get("memo", ""),
                })
                payment_total += amount

            if segment_total != payment_total:
                raise RefundError(
                    "AMOUNT_MISMATCH",
                    "segment amounts total %d fen but payment flows total %d "
                    "fen; the two sides must agree"
                    % (segment_total, payment_total), 400,
                    {"segment_total": segment_total,
                     "payment_total": payment_total})

            now = _now()
            order = {
                "order_id": order_id,
                "label": raw.get("label") or order_id,
                "currency": raw.get("currency", "CNY"),
                "staff": raw.get("staff", ""),
                "created_at": now,
                "updated_at": now,
                "segments": segments,
                "payments": payments,
                "requests": [],
                "instruction_ids": [],
                "instructions": {},
            }
            ledger["orders"][order_id] = order
            audit = [{"at": now, "action": "order_registered",
                      "order_id": order_id, "segments": len(segments),
                      "payments": len(payments),
                      "segment_total": segment_total,
                      "payment_total": payment_total,
                      "staff": order["staff"]}]
            self._save(ledger, audit)
            return self.order_view(order)

    def list_orders(self):
        with self._lock:
            ledger = self._load_ledger()
            out = []
            for oid, order in ledger["orders"].items():
                totals = self._totals(order)
                out.append({
                    "order_id": oid,
                    "label": order.get("label", oid),
                    "currency": order.get("currency", "CNY"),
                    "created_at": order.get("created_at"),
                    "updated_at": order.get("updated_at"),
                    "segment_count": len(order["segments"]),
                    "payment_count": len(order["payments"]),
                    "request_count": len(order["requests"]),
                    "totals": totals,
                })
            return sorted(out, key=lambda x: x["created_at"] or 0)

    def get_order(self, order_id):
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            return copy.deepcopy(self.order_view(order))

    # -- conclusions ------------------------------------------------------
    def add_conclusion(self, order_id, raw):
        if not isinstance(raw, dict):
            raise RefundError("BAD_REQUEST", "conclusion body must be an object")
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            seg = self._resolve_segment(order, raw.get("segment"))
            status = raw.get("status")
            if status not in CONCLUSION_STATUSES:
                raise RefundError("BAD_CONCLUSION",
                                  "status must be one of %s"
                                  % ", ".join(CONCLUSION_STATUSES))
            basis = raw.get("basis")
            if not isinstance(basis, str) or not basis.strip():
                raise RefundError("MISSING_BASIS",
                                  "each conclusion needs a non-empty basis "
                                  "(evidence / 依据)")
            base = raw.get("base_version")
            if not is_int(base):
                raise RefundError("BAD_VERSION",
                                  "base_version must be the current conclusion "
                                  "version (%d)" % seg["conclusion_version"])
            if base != seg["conclusion_version"]:
                raise RefundError(
                    "CONCLUSION_VERSION_STALE",
                    "conclusion correction must be based on version %d; "
                    "you sent %d" % (seg["conclusion_version"], base), 409,
                    {"segment_id": seg["segment_id"],
                     "base_version": base,
                     "current_version": seg["conclusion_version"]})

            now = _now()
            evidence = self._norm_evidence(raw.get("evidence"))
            rec = {
                "conclusion_id": "cc-" + uuid.uuid4().hex[:12],
                "version": seg["conclusion_version"] + 1,
                "status": status,
                "basis": basis.strip(),
                "evidence": evidence,
                "staff": str(raw.get("staff", "") or ""),
                "note": str(raw.get("note", "") or ""),
                "base_version": base,
                "recorded_at": raw.get("recorded_at") or now,
                "received_at": now,
            }
            seg["conclusion_history"].append(rec)
            seg["status"] = status
            seg["conclusion_version"] = rec["version"]
            seg["updated_at"] = now

            # Losing refund eligibility: stop issuing for this segment and
            # cancel anything already sent whose result is still unknown.
            cancel_targets = self._prepare_cancellation(order, seg, now)
            report = self._sync_order_locked(order)

            order["updated_at"] = now
            audit = [{
                "at": now, "action": "conclusion_recorded",
                "order_id": order_id, "segment_id": seg["segment_id"],
                "version": rec["version"], "status": status,
                "base_version": base, "staff": rec["staff"],
                "cancel_targets": cancel_targets,
                "cancel_settled": report.get("settled_cancelled", []),
                "paid_race": report.get("settled_paid", []),
                "sync_errors": report.get("errors", []),
            }]
            self._save(ledger, audit)
            return {
                "ok": True,
                "conclusion": copy.deepcopy(rec),
                "segment": self._segment_view(order, seg),
                "reconcile": report,
                "order": self.order_view(order),
            }

    @staticmethod
    def _norm_evidence(raw):
        if raw is None:
            return []
        if isinstance(raw, str):
            return [{"type": "record", "ref": "", "detail": raw}]
        if not isinstance(raw, list):
            raise RefundError("BAD_EVIDENCE", "evidence must be a list")
        out = []
        for i, item in enumerate(raw):
            if isinstance(item, str):
                out.append({"type": "record", "ref": "", "detail": item})
            elif isinstance(item, dict):
                out.append({
                    "type": str(item.get("type", "record")),
                    "ref": str(item.get("ref", item.get("reference", ""))),
                    "detail": str(item.get("detail", item.get("note", ""))),
                })
            else:
                raise RefundError("BAD_EVIDENCE",
                                  "evidence[%d] must be a string or object" % i)
        return out

    def _prepare_cancellation(self, order, seg, now):
        """Mark every still-occupied instruction of an ineligible segment for
        cancellation.

        Nothing is released locally here: release happens only after the
        terminal confirms cancellation (or its cancel-first tombstone proves
        the cancel won).  Even a instruction whose dispatch never got a
        success response is sent to the cancel step first -- the terminal
        turns an unknown id into a cancel tombstone, so a late accept can
        never pay.  Returns the affected instruction ids.
        """
        affected = []
        for ins in self._instructions(order):
            if ins["segment_id"] != seg["segment_id"]:
                continue
            if ins["accounting"] != ACCOUNT_OCCUPIED:
                continue
            ins["cancel"]["requested"] = True
            ins["cancel"]["requested_at"] = now
            affected.append(ins["instruction_id"])
        return affected

    # -- refund requests --------------------------------------------------
    def create_request(self, order_id, raw):
        if not isinstance(raw, dict):
            raise RefundError("BAD_REQUEST", "request body must be an object")
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            ref_no = raw.get("ref_no")
            if not isinstance(ref_no, str) or not ref_no.strip():
                raise RefundError("MISSING_REF_NO",
                                  "ref_no (order-local request number) is required")
            ref_no = ref_no.strip()
            if len(ref_no) > 64:
                raise RefundError("BAD_REF_NO", "ref_no too long")
            raw_segs = raw.get("segments")
            if not isinstance(raw_segs, list) or not raw_segs:
                raise RefundError("BAD_REQUEST",
                                  "segments must be a non-empty ordered list")

            seg_ids, resolved = [], []
            seen = set()
            for ref in raw_segs:
                seg = self._resolve_segment(order, ref)
                if seg["segment_id"] in seen:
                    raise RefundError("DUPLICATE_SEGMENT_IN_REQUEST",
                                      "segment %r listed more than once in "
                                      "request %r" % (seg["segment_id"], ref_no),
                                      400)
                seen.add(seg["segment_id"])
                seg_ids.append(seg["segment_id"])
                resolved.append(seg)

            content = {"segments": seg_ids}
            chash = _content_hash(seg_ids)
            existing = next((r for r in order["requests"]
                             if r["ref_no"] == ref_no), None)
            if existing is not None:
                if existing["content_hash"] != chash:
                    raise RefundError(
                        "REF_NO_CONFLICT",
                        "ref_no %r was already used with different content; "
                        "the original request is fixed" % ref_no, 409,
                        {"ref_no": ref_no,
                         "existing_segments": existing["content"]["segments"],
                         "submitted_segments": seg_ids})
                return {"ok": True, "replayed": True,
                        "request": self._request_view(order, existing),
                        "order": self.order_view(order)}

            # Only currently-confirmed not_fulfilled segments may be refunded.
            for seg in resolved:
                if seg["status"] != REFUNDABLE_STATUS:
                    raise RefundError(
                        "SEGMENT_NOT_REFUNDABLE",
                        "segment %s (%s %s->%s) current conclusion is %s "
                        "version %d; only a current 'not_fulfilled' conclusion "
                        "can be refunded"
                        % (seg["segment_id"], seg["pid"], seg["origin"],
                           seg["dest"], seg["status"],
                           seg["conclusion_version"]), 409,
                        {"segment_id": seg["segment_id"],
                         "current_status": seg["status"],
                         "conclusion_version": seg["conclusion_version"]})

            now = _now()
            req = {
                "request_id": "req-" + uuid.uuid4().hex[:12],
                "ref_no": ref_no,
                "content": content,
                "content_hash": chash,
                "staff": str(raw.get("staff", "") or ""),
                "note": str(raw.get("note", "") or ""),
                "created_at": now,
                "items": [],
                "instruction_ids": [],
            }
            new_instructions = []
            for seg in resolved:  # request order
                target, allocations = self._allocate(order, seg)
                item = {"segment_id": seg["segment_id"],
                        "refund_amount": target, "allocations": []}
                for payment_id, amount in allocations:  # payment order
                    seq = len(order["instruction_ids"]) + 1
                    iid = "INS-%s-%s-%03d-%s" % (
                        _slug(order_id, 24), _slug(ref_no, 24), seq,
                        uuid.uuid4().hex[:8])
                    ins = {
                        "instruction_id": iid,
                        "order_id": order_id,
                        "request_id": req["request_id"],
                        "ref_no": ref_no,
                        "seq": seq,
                        "segment_id": seg["segment_id"],
                        "payment_id": payment_id,
                        "amount": amount,  # fixed at acceptance
                        "created_at": now,
                        "dispatch": {"state": "queued", "attempts": 0,
                                     "last_error": None, "sent_at": None},
                        "terminal_state": None,
                        "cancel": {"requested": False, "requested_at": None,
                                   "delivered": False, "last_error": None},
                        "accounting": ACCOUNT_OCCUPIED,
                        "settled_at": None,
                        "release_reason": None,
                    }
                    order["instructions"][iid] = ins
                    order["instruction_ids"].append(iid)
                    req["instruction_ids"].append(iid)
                    item["allocations"].append({
                        "payment_id": payment_id, "amount": amount,
                        "instruction_id": iid})
                    new_instructions.append(ins)
                req["items"].append(item)

            order["requests"].append(req)
            order["updated_at"] = now
            self._save(ledger, [{"at": now, "action": "refund_request_accepted",
                                 "order_id": order_id, "ref_no": ref_no,
                                 "request_id": req["request_id"],
                                 "segments": seg_ids,
                                 "instructions": len(new_instructions),
                                 "amount": sum(i["amount"]
                                               for i in new_instructions),
                                 "staff": req["staff"]}])

            # Dispatch to the independent terminal (best effort; reconcile
            # retries and converges).  Instruction ids are stable so a retry
            # at the terminal is idempotent.
            self._dispatch_locked(new_instructions)
            self._save(ledger, [{"at": _now(), "action": "refund_dispatched",
                                 "order_id": order_id, "ref_no": ref_no,
                                 "instruction_ids":
                                     [i["instruction_id"]
                                      for i in new_instructions]}])
            return {"ok": True, "replayed": False,
                    "request": self._request_view(order, req),
                    "order": self.order_view(order)}

    def get_request(self, order_id, ref_no):
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            req = next((r for r in order["requests"]
                        if r["ref_no"] == ref_no), None)
            if req is None:
                raise RefundError("REFUND_REQUEST_NOT_FOUND",
                                  "order %r has no request %r"
                                  % (order_id, ref_no), 404)
            return self._request_view(order, req)

    # -- allocation -------------------------------------------------------
    def _allocate(self, order, seg):
        """Greedy allocation across flows in original payment order.

        Returns ``(segment_refund_amount, [(payment_id, amount), ...])``.
        """
        refunded, inflight, _ = self._segment_totals(order, seg["segment_id"])
        target = seg["amount"] - refunded - inflight
        if target <= 0:
            raise RefundError(
                "NO_REFUNDABLE_BALANCE",
                "segment %s has no refundable balance:实收 %d, 已退 %d, "
                "在途 %d" % (seg["segment_id"], seg["amount"], refunded,
                             inflight), 409,
                {"segment_id": seg["segment_id"], "amount": seg["amount"],
                 "refunded": refunded, "inflight": inflight})
        remaining = target
        plans = []
        for p in order["payments"]:  # original payment order
            used = 0
            for ins in self._instructions(order):
                if ins["payment_id"] == p["payment_id"] and \
                        ins["accounting"] in (ACCOUNT_OCCUPIED,
                                               ACCOUNT_REFUNDED):
                    used += ins["amount"]
            available = p["amount"] - used
            if available <= 0:
                continue
            take = min(remaining, available)
            plans.append((p["payment_id"], take))
            remaining -= take
            if remaining == 0:
                break
        if remaining > 0:
            # The global money invariant makes this unreachable; keep a clear
            # error rather than allocating beyond the flows.
            raise RefundError("ALLOCATION_FAILED",
                              "payment flows do not cover segment %s balance %d"
                              % (seg["segment_id"], target), 500,
                              {"remaining": remaining})
        return target, plans

    # -- terminal interaction / reconciliation ---------------------------
    def _dispatch_locked(self, instructions):
        for ins in instructions:
            if ins["dispatch"]["state"] != "queued":
                continue
            ins["dispatch"]["attempts"] += 1
            try:
                rec = self.client.accept_instruction(
                    ins["instruction_id"], ins["amount"],
                    memo="railguard %s %s %s" % (
                        ins["order_id"], ins["ref_no"], ins["segment_id"]))
                ins["dispatch"]["state"] = "sent"
                ins["dispatch"]["sent_at"] = _now()
                ins["dispatch"]["last_error"] = None
                ins["terminal_state"] = rec.get("status")
                self._apply_terminal_result(ins, rec)
            except TerminalUnavailable as exc:
                ins["dispatch"]["state"] = "failed"
                ins["dispatch"]["last_error"] = str(exc)
            except TerminalRemoteError as exc:
                ins["dispatch"]["state"] = "failed"
                ins["dispatch"]["last_error"] = "%s:%s" % (exc.code, exc.status)

    def _apply_terminal_result(self, ins, rec):
        """Idempotently move local accounting from a terminal record."""
        status = rec.get("status") if isinstance(rec, dict) else None
        if status is not None:
            ins["terminal_state"] = status
        if ins["accounting"] != ACCOUNT_OCCUPIED:
            return None
        if status == "paid":
            ins["accounting"] = ACCOUNT_REFUNDED
            ins["settled_at"] = _now()
            return "paid"
        if status in ("cancelled", "cancel_pending"):
            # ``cancel_pending`` is the terminal's cancel-first tombstone:
            # the cancel operation completed before the instruction and the
            # late instruction is forced cancelled, so the quota is free.
            ins["accounting"] = ACCOUNT_RELEASED
            ins["settled_at"] = _now()
            if not ins.get("release_reason"):
                ins["release_reason"] = (
                    "terminal_cancel_tombstone" if status == "cancel_pending"
                    else "terminal_cancelled_confirmed")
            return "cancelled"
        return None

    def reconcile_order(self, order_id):
        """Query the terminal for every open instruction and converge."""
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            report = self._sync_order_locked(order)
            order["updated_at"] = _now()
            self._save(ledger, [{"at": _now(), "action": "reconcile",
                                 "order_id": order_id, "report": report}])
            return {"ok": True, "report": report, "order": self.order_view(order)}

    def _sync_order_locked(self, order):
        report = {"dispatched": [], "cancel_delivered": [],
                  "settled_paid": [], "settled_cancelled": [],
                  "still_open": [], "errors": []}

        def err(iid, stage, exc):
            if isinstance(exc, TerminalRemoteError):
                report["errors"].append(
                    {"instruction_id": iid, "stage": stage,
                     "code": exc.code, "status": exc.status,
                     "message": exc.message})
            else:
                report["errors"].append(
                    {"instruction_id": iid, "stage": stage,
                     "code": "TERMINAL_UNAVAILABLE", "message": str(exc)})

        for ins in self._instructions(order):
            iid = ins["instruction_id"]
            if ins["accounting"] in (ACCOUNT_REFUNDED, ACCOUNT_RELEASED):
                continue

            cancel_wanted = bool(ins["cancel"]["requested"])

            # 1) Make sure the instruction exists at the terminal (retry the
            #    original accept; the terminal dedupes by instruction id).
            #    When cancellation is already requested we skip this and call
            #    cancel directly: an unknown id becomes a cancel tombstone,
            #    so a late/never-confirmed instruction can never pay.
            if not cancel_wanted and \
                    ins["dispatch"]["state"] in ("queued", "failed"):
                ins["dispatch"]["attempts"] += 1
                try:
                    rec = self.client.accept_instruction(
                        iid, ins["amount"],
                        memo="railguard reconcile %s" % ins["ref_no"])
                    ins["dispatch"]["state"] = "sent"
                    ins["dispatch"]["sent_at"] = _now()
                    ins["dispatch"]["last_error"] = None
                    transition = self._apply_terminal_result(ins, rec)
                    report["dispatched"].append(iid)
                    if transition == "paid":
                        report["settled_paid"].append(iid)
                    elif transition == "cancelled":
                        report["settled_cancelled"].append(iid)
                    if ins["accounting"] != ACCOUNT_OCCUPIED:
                        continue
                except (TerminalUnavailable, TerminalRemoteError) as exc:
                    ins["dispatch"]["state"] = "failed"
                    ins["dispatch"]["last_error"] = str(exc)
                    err(iid, "accept", exc)
                    continue

            # 2) Deliver a requested cancellation.
            if cancel_wanted and ins["accounting"] == ACCOUNT_OCCUPIED:
                try:
                    rec = self.client.cancel(
                        iid, reason="segment conclusion corrected: "
                                    + ins["segment_id"])
                    ins["cancel"]["delivered"] = True
                    ins["cancel"]["last_error"] = None
                    transition = self._apply_terminal_result(ins, rec)
                    report["cancel_delivered"].append(iid)
                    if transition == "paid":
                        report["settled_paid"].append(iid)
                    elif transition == "cancelled":
                        report["settled_cancelled"].append(iid)
                    if ins["accounting"] != ACCOUNT_OCCUPIED:
                        continue
                except TerminalRemoteError as exc:
                    ins["cancel"]["last_error"] = "%s:%s" % (
                        exc.code, exc.status)
                    # Paid won the race: the follow-up query below settles it.
                    if not (exc.code == "TERMINAL_FINAL"
                            and (exc.detail or {}).get("current_state") == "paid"):
                        err(iid, "cancel", exc)
                except TerminalUnavailable as exc:
                    ins["cancel"]["last_error"] = str(exc)
                    err(iid, "cancel", exc)

            # 3) Verify the result by instruction number (the recovery path
            #    for lost replies and restarts).
            if ins["accounting"] == ACCOUNT_OCCUPIED:
                try:
                    rec = self.client.get(iid)
                    transition = self._apply_terminal_result(ins, rec)
                    if transition == "paid":
                        report["settled_paid"].append(iid)
                    elif transition == "cancelled":
                        report["settled_cancelled"].append(iid)
                    else:
                        report["still_open"].append(iid)
                except TerminalRemoteError as exc:
                    err(iid, "query", exc)
                except TerminalUnavailable as exc:
                    err(iid, "query", exc)
        return report

    # -- evidence cross-check (advisory only) -----------------------------
    def segment_evidence(self, order_id, segment_id):
        with self._lock:
            ledger = self._load_ledger()
            order = self._get_order(ledger, order_id)
            seg = self._resolve_segment(order, segment_id)
            return self._build_evidence(order, seg)

    def _build_evidence(self, order, seg):
        base = {"order_id": order["order_id"], "segment": {
            "segment_id": seg["segment_id"], "pid": seg["pid"],
            "train_id": seg["train_id"], "origin": seg["origin"],
            "dest": seg["dest"], "amount": seg["amount"],
            "current_status": seg["status"],
            "conclusion_version": seg["conclusion_version"]}}
        doc = self._train_doc(seg["train_id"])
        if doc is None:
            base["train_known"] = False
            base["hints"] = {}
        else:
            seqs = sequence(doc)
            names = {s["seq"]: s["name"] for s in doc["stops"]}
            legs = list(range(seg["origin"], seg["dest"]))
            pax = next((p for p in doc["passengers"]
                        if p["pid"] == seg["pid"]), None)
            state = self.rail._load(seg["train_id"])
            plan = state.get("plan") or {}
            seat_history = [
                {"leg": int(h["leg"]), "seat": h.get("seat"),
                 "source": h.get("source")}
                for h in plan.get("history", [])
                if h.get("pid") == seg["pid"] and int(h["leg"]) in legs]
            planned_seats = []
            for jid, per in plan.get("seatmap", {}).items():
                pid = jid.split("#", 1)[0]
                if pid != seg["pid"]:
                    continue
                for leg, seat in per.items():
                    if int(leg) in legs:
                        planned_seats.append({"leg": int(leg), "seat": seat})
            vouchers = [v for v in plan.get("vouchers", [])
                        if v.get("pid") == seg["pid"]
                        and set(v.get("legs", [])) & set(legs)]
            events = []
            for ev in state.get("events", []):
                if ev.get("pid") != seg["pid"]:
                    continue
                if ev.get("kind") not in ("station_confirm", "absence",
                                           "connection_confirm",
                                           "connection_consume", "release"):
                    continue
                ev_legs = ev.get("legs")
                if ev_legs is None and ev.get("stop") is not None:
                    ev_legs = [ev["stop"]]
                ev_legs = ev_legs or []
                if set(ev_legs) & set(legs) or ev.get("kind") in (
                        "connection_confirm", "connection_consume"):
                    events.append({k: ev.get(k) for k in (
                        "event_id", "kind", "stop", "legs", "voucher_id",
                        "train", "note", "recorded_at")})
            facts = plan.get("facts", {}) or {}
            base["train_known"] = True
            base["hints"] = {
                "stop_names": {"origin": names.get(seg["origin"]),
                               "dest": names.get(seg["dest"])},
                "interval_legs": legs,
                "passenger_on_train": pax,
                "seat_history": seat_history,
                "planned_seats": planned_seats,
                "vouchers": vouchers,
                "events": events,
                "facts": {k: facts.get(k) for k in
                          ("boarded", "connections", "no_ride",
                           "excluded_legs") if k in facts},
            }
        base["advisory"] = ("Seat-map assignments, connection promises and "
                            "missing seats alone cannot establish fulfillment; "
                            "the clerk records a versioned conclusion with "
                            "basis.  A connection completing the interval "
                            "counts as fulfilled.")
        return base

    # -- views ------------------------------------------------------------
    def _totals(self, order):
        seg_amount = sum(s["amount"] for s in order["segments"])
        pay_amount = sum(p["amount"] for p in order["payments"])
        refunded = inflight = released = review = 0
        for s in order["segments"]:
            r, inf, rel = self._segment_totals(order, s["segment_id"])
            refunded += r
            inflight += inf
            released += rel
            if s["status"] != REFUNDABLE_STATUS:
                review += r
        return {"segment_amount": seg_amount,
                "payment_amount": pay_amount,
                "refunded": refunded,
                "inflight": inflight,
                "released": released,
                "review_amount": review}

    def _segment_view(self, order, s):
        v = copy.deepcopy(s)
        r, inf, rel = self._segment_totals(order, s["segment_id"])
        v.update({"refunded": r, "inflight": inf, "released": rel,
                  "review_amount": r if s["status"] != REFUNDABLE_STATUS else 0,
                  "eligible_balance": max(0, s["amount"] - r - inf),
                  "refundable": s["status"] == REFUNDABLE_STATUS})
        return v

    def _payment_view(self, order, p):
        v = copy.deepcopy(p)
        r, inf, rel = self._payment_totals(order, p["payment_id"])
        v.update({"refunded": r, "inflight": inf, "released": rel,
                  "available": p["amount"] - r - inf})
        return v

    def _request_view(self, order, req):
        items = []
        for item in req["items"]:
            items.append({
                "segment_id": item["segment_id"],
                "refund_amount": item["refund_amount"],
                "allocations": [copy.deepcopy(a) for a in item["allocations"]],
            })
        ins = [order["instructions"][iid] for iid in req["instruction_ids"]]
        paid = sum(1 for i in ins if i["accounting"] == ACCOUNT_REFUNDED)
        released = sum(1 for i in ins if i["accounting"] == ACCOUNT_RELEASED)
        open_n = sum(1 for i in ins if i["accounting"] == ACCOUNT_OCCUPIED)
        progress = {
            "instructions_total": len(ins),
            "final_paid": paid,
            "final_released": released,
            "open": open_n,
            "refunded_amount": sum(i["amount"] for i in ins
                                   if i["accounting"] == ACCOUNT_REFUNDED),
            "released_amount": sum(i["amount"] for i in ins
                                   if i["accounting"] == ACCOUNT_RELEASED),
            "inflight_amount": sum(i["amount"] for i in ins
                                   if i["accounting"] == ACCOUNT_OCCUPIED),
        }
        return {
            "request_id": req["request_id"],
            "ref_no": req["ref_no"],
            "status": "closed" if open_n == 0 else "open",
            "created_at": req["created_at"],
            "staff": req.get("staff", ""),
            "note": req.get("note", ""),
            "content": copy.deepcopy(req["content"]),
            "content_hash": req["content_hash"],
            "items": items,
            "instruction_ids": list(req["instruction_ids"]),
            "progress": progress,
        }

    def _correspondence_rows(self, order):
        seg_by_id = {s["segment_id"]: s for s in order["segments"]}
        pay_by_id = {p["payment_id"]: p for p in order["payments"]}
        rows = []
        for ins in self._instructions(order):
            s = seg_by_id[ins["segment_id"]]
            p = pay_by_id[ins["payment_id"]]
            rows.append({
                "ref_no": ins["ref_no"],
                "request_id": ins["request_id"],
                "instruction_id": ins["instruction_id"],
                "amount": ins["amount"],
                "segment_id": s["segment_id"],
                "pid": s["pid"],
                "train_id": s["train_id"],
                "origin": s["origin"],
                "dest": s["dest"],
                "station_interval": [s["origin"], s["dest"]],
                "segment_amount": s["amount"],
                "segment_status": s["status"],
                "payment_id": p["payment_id"],
                "payment_seq": p["seq"],
                "payment_flow_amount": p["amount"],
                "dispatch_state": ins["dispatch"]["state"],
                "terminal_state": ins["terminal_state"],
                "cancel_requested": ins["cancel"]["requested"],
                "accounting": ins["accounting"],
                "release_reason": ins.get("release_reason"),
            })
        return rows

    def order_view(self, order):
        return {
            "order_id": order["order_id"],
            "label": order.get("label", order["order_id"]),
            "currency": order.get("currency", "CNY"),
            "staff": order.get("staff", ""),
            "created_at": order.get("created_at"),
            "updated_at": order.get("updated_at"),
            "totals": self._totals(order),
            "segments": [self._segment_view(order, s)
                         for s in order["segments"]],
            "payments": [self._payment_view(order, p)
                         for p in order["payments"]],
            "requests": [self._request_view(order, r)
                         for r in order["requests"]],
            "instructions": [copy.deepcopy(order["instructions"][iid])
                             for iid in order.get("instruction_ids", [])],
            "correspondence": self._correspondence_rows(order),
        }
