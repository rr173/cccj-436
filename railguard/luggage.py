"""Luggage custody and sealed-box handover for tourist-train baggage cars.

This is a persistence-first feature module of RailGuard in the style of
:mod:`railguard.refund`: one in-process lock serialises every mutation, each
accepted operation is derived from the current snapshot, and the whole ledger
is written back through :class:`~railguard.store.JsonStore` (atomic checksummed
snapshot plus an append-only audit log), so a process restart loses nothing.

Domain vocabulary
-----------------
* **item (行李)** — one checked bag, uniquely identified by its tag number
  (牌号).  Registered with origin station, claim station and the pickup
  credential (领取凭据) required at delivery.
* **seal (封签)** — one sealing of one physical box.  Every sealing gets its
  own independent seal id; the box number may be reused after the count is
  closed, so seal ids, not box numbers, identify a sealing.
* **dispatch (派车)** — a registered train service with ordered stops.  A
  dispatch moves one seal from a boarding station to a later alighting
  station; only the named destination station may sign for it.
* **loose stock (散件库存)** — items confirmed piece-by-piece at a station and
  therefore directly manageable there (packed into a new seal or delivered).
* **missing (缺件)** — a manifest item never scanned when an open seal's count
  is closed.  Whole-box receipt only proves the box arrived, so the missing
  record keeps the last station where the item was confirmed piece-by-piece
  and every train/handover that touched it afterwards.

The single hard invariant is that every item always has exactly one effective
custody: loose at a station, inside a specific seal, in transit on a dispatch,
missing under an open missing record, or delivered.  Pending-count and missing
items cannot be packed into a new seal nor delivered until individually
confirmed (scanned or recovered).
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid

from .store import JsonStore

LEDGER_ID = "__luggage_ledger__"

# Item custody states.
ITEM_REGISTERED = "registered"          # loose stock, confirmed at origin
ITEM_LOOSE = "loose"                    # piece-confirmed loose stock
ITEM_SEALED = "sealed"                  # inside a sealed (un-counted) seal
ITEM_IN_TRANSIT = "in_transit"          # seal carrying it is on a dispatch
ITEM_PENDING_COUNT = "pending_count"    # seal open, item not yet scanned
ITEM_MISSING = "missing"                # count closed without this item
ITEM_DELIVERED = "delivered"            # picked up by the passenger

# Seal states.
SEAL_SEALED = "sealed"
SEAL_IN_TRANSIT = "in_transit"
SEAL_OPEN = "open"
SEAL_COUNTED = "counted"

# Dispatch states.
DISPATCH_ACTIVE = "active"
DISPATCH_RECEIVED = "received"

# Missing-record states.
MISSING_OPEN = "open"
MISSING_RESOLVED = "resolved"

# Individual piece-confirmation events (establish "last seen piece-by-piece").
CONFIRMATION_EVENTS = ("registered", "scanned", "recovered")

# Item history event kinds.
EV_REGISTERED = "registered"
EV_PACKED = "packed"
EV_DISPATCHED = "dispatched"
EV_RECEIVED = "received"
EV_OPENED = "opened"
EV_SCANNED = "scanned"
EV_COUNT_CLOSED = "count_closed"
EV_MISSING_DECLARED = "missing_declared"
EV_RECOVERED = "recovered"
EV_DELIVERED = "delivered"


class LuggageError(Exception):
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


def _now():
    return time.time()


def _new_id(prefix):
    return prefix + "-" + uuid.uuid4().hex[:10].upper()


def _require_str(value, field, code="BAD_REQUEST"):
    if not isinstance(value, str) or not value.strip():
        raise LuggageError(code, "%s must be a non-empty string" % field)
    return value.strip()


def _content_hash(route, body):
    blob = json.dumps({"route": route, "body": body}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class LuggageService:
    """All luggage / seal / dispatch / missing operations and queries."""

    def __init__(self, root, store=None):
        self.root = os.path.abspath(root)
        self.store = store or JsonStore(self.root)
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # ledger storage
    # ------------------------------------------------------------------
    def _blank(self):
        return {
            "version": 1,
            "counters": {"seal": 0, "dispatch": 0, "missing": 0},
            "trains": {},          # train_id -> {train_id, stops}
            "items": {},           # tag -> item record
            "seals": {},           # seal_id -> seal record
            "dispatches": {},      # dispatch_id -> dispatch record
            "missing": {},         # missing_id -> missing record
            "operations": {},      # op_id -> idempotency record
        }

    def _load(self):
        body = self.store.load(LEDGER_ID)
        if body is None:
            return self._blank()
        body.setdefault("counters",
                        {"seal": 0, "dispatch": 0, "missing": 0})
        for key in ("trains", "items", "seals", "dispatches",
                    "missing", "operations"):
            body.setdefault(key, {})
        return body

    def _save(self, ledger, audit):
        self.store.save(LEDGER_ID, ledger, events=audit or None)

    def _next_seq(self, ledger, kind):
        ledger["counters"][kind] += 1
        return ledger["counters"][kind]

    # ------------------------------------------------------------------
    # idempotency
    # ------------------------------------------------------------------
    def _run(self, route, body, fn):
        """Run a mutation under the operation-id idempotency contract.

        Every mutating request carries a client-generated ``op_id``.  The same
        id with the same content returns the original result; the same id with
        different content is refused with ``OP_ID_CONFLICT``.
        """
        if not isinstance(body, dict):
            raise LuggageError("BAD_REQUEST", "request body must be an object")
        op_id = _require_str(body.get("op_id"), "op_id", "MISSING_OP_ID")
        content = _content_hash(route, body)
        with self._lock:
            ledger = self._load()
            prior = ledger["operations"].get(op_id)
            if prior is not None:
                if prior["content_hash"] != content:
                    raise LuggageError(
                        "OP_ID_CONFLICT",
                        "op_id %r was already used with different content"
                        % op_id, 409,
                        {"op_id": op_id, "stored_route": prior["route"],
                         "incoming_route": route})
                out = dict(prior["result"])
                out["replayed"] = True
                return out
            audit = []
            result = fn(body, ledger, audit)
            if not isinstance(result, dict):
                raise LuggageError("INTERNAL", "operation returned no view")
            ledger["operations"][op_id] = {
                "op_id": op_id, "route": route, "content_hash": content,
                "result": result, "at": _now()}
            self._save(ledger, audit)
            out = dict(result)
            out["replayed"] = False
            return out

    # ------------------------------------------------------------------
    # lookups / validation helpers
    # ------------------------------------------------------------------
    def _get_item(self, ledger, tag):
        item = ledger["items"].get(tag)
        if item is None:
            raise LuggageError("ITEM_NOT_FOUND",
                               "no luggage item with tag %r" % tag, 404)
        return item

    def _get_seal(self, ledger, seal_id):
        seal = ledger["seals"].get(seal_id)
        if seal is None:
            raise LuggageError("SEAL_NOT_FOUND", "no seal %r" % seal_id, 404)
        return seal

    def _get_train(self, ledger, train_id):
        train = ledger["trains"].get(train_id)
        if train is None:
            raise LuggageError("TRAIN_NOT_FOUND",
                               "no train service %r; register it first"
                               % train_id, 404)
        return train

    def _stop(self, train, name):
        for stop in train["stops"]:
            if stop["name"] == name:
                return stop
        raise LuggageError("STOP_NOT_FOUND",
                           "train %r does not stop at %r"
                           % (train["train_id"], name), 404,
                           {"train_id": train["train_id"], "station": name})

    def _active_dispatch_of(self, ledger, seal_id):
        for d in ledger["dispatches"].values():
            if d["seal_id"] == seal_id and d["status"] == DISPATCH_ACTIVE:
                return d
        return None

    def _log_item(self, ledger, tag, kind, audit, **fields):
        item = ledger["items"][tag]
        event = {"seq": item["event_seq"], "tag": tag, "kind": kind,
                 "at": _now()}
        event.update(fields)
        item["event_seq"] += 1
        item["history"].append(event)
        audit.append(event)

    # ==================================================================
    # trains / stations
    # ==================================================================
    def register_train(self, body):
        return self._run("register_train", body, self._register_train)

    def _register_train(self, body, ledger, audit):
        train_id = _require_str(body.get("train_id"), "train_id")
        raw_stops = body.get("stops")
        if not isinstance(raw_stops, list) or not raw_stops:
            raise LuggageError("BAD_REQUEST",
                               "stops must be a non-empty list")
        stops, names, seqs = [], set(), set()
        for i, sr in enumerate(raw_stops):
            if not isinstance(sr, dict):
                raise LuggageError("BAD_REQUEST",
                                   "stops[%d] must be an object" % i)
            seq = sr.get("seq")
            name = _require_str(sr.get("name"), "stops[%d].name" % i)
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise LuggageError("BAD_STOP_SEQ",
                                   "stops[%d].seq must be an integer" % i)
            if seq in seqs:
                raise LuggageError("DUP_STOP_SEQ",
                                   "stop seq %d appears twice" % seq, 409,
                                   {"seq": seq})
            if name in names:
                raise LuggageError("DUP_STOP_NAME",
                                   "station name %r appears twice; stations "
                                   "are identified by name" % name, 409,
                                   {"name": name})
            seqs.add(seq)
            names.add(name)
            stops.append({"seq": seq, "name": name})
        # Stations are registered in visiting order; reject out-of-order or
        # non-increasing seqs before sorting hides the original ordering.
        input_seqs = [s["seq"] for s in stops]
        if any(b <= a for a, b in zip(input_seqs, input_seqs[1:])):
            raise LuggageError(
                "BAD_STOP_ORDER",
                "stop seqs must be given in strictly increasing order")
        stops.sort(key=lambda s: s["seq"])
        for prev, nxt in zip(stops, stops[1:]):
            if nxt["seq"] <= prev["seq"]:
                raise LuggageError("BAD_STOP_SEQ",
                                   "stop seqs must be strictly ordered")
        if train_id in ledger["trains"]:
            existing = ledger["trains"][train_id]
            if existing["stops"] != stops:
                raise LuggageError("TRAIN_EXISTS",
                                   "train %r already registered with a "
                                   "different stop list" % train_id, 409)
            return {"train": {"train_id": train_id,
                              "stops": list(existing["stops"]),
                              "replayed_register": True}}
        train = {"train_id": train_id, "stops": stops}
        ledger["trains"][train_id] = train
        return {"train": {"train_id": train_id, "stops": list(stops)}}

    # ==================================================================
    # luggage registration
    # ==================================================================
    def register_item(self, body):
        return self._run("register_item", body, self._register_item)

    def _register_item(self, body, ledger, audit):
        tag = _require_str(body.get("tag"), "tag")
        origin = _require_str(body.get("origin_station"), "origin_station")
        claim = _require_str(body.get("claim_station"), "claim_station")
        credential = _require_str(body.get("credential"), "credential")
        if origin == claim:
            raise LuggageError("BAD_ROUTE",
                               "origin and claim station must differ")
        if tag in ledger["items"]:
            raise LuggageError("TAG_EXISTS",
                               "luggage tag %r already registered" % tag, 409,
                               {"tag": tag})
        item = {
            "tag": tag,
            "origin_station": origin,
            "claim_station": claim,
            "credential": credential,
            "custody": ITEM_REGISTERED,
            "current_station": origin,
            "seal_id": None,
            "dispatch_id": None,
            "registered_at": _now(),
            "delivered_at": None,
            "event_seq": 1,
            "history": [],
        }
        ledger["items"][tag] = item
        self._log_item(ledger, tag, EV_REGISTERED, audit, station=origin,
                       claim_station=claim,
                       note="registered into loose stock at origin")
        return {"item": self._item_view(item)}

    # ==================================================================
    # packing / sealing
    # ==================================================================
    def create_seal(self, body):
        return self._run("create_seal", body, self._create_seal)

    def _create_seal(self, body, ledger, audit):
        box_no = _require_str(body.get("box_no"), "box_no")
        station = _require_str(body.get("station"), "station")
        seal_no = body.get("seal_no")
        if seal_no is not None:
            seal_no = _require_str(seal_no, "seal_no")
        raw_tags = body.get("tags")
        if not isinstance(raw_tags, list) or not raw_tags:
            raise LuggageError("BAD_REQUEST",
                               "tags must be a non-empty manifest list")
        tags = []
        for t in raw_tags:
            tag = _require_str(t, "tag")
            if tag in tags:
                raise LuggageError("DUP_MANIFEST_TAG",
                                   "tag %r appears twice in the manifest"
                                   % tag, 409, {"tag": tag})
            tags.append(tag)
        # The box number may only be reused once the previous sealing is
        # counted; while a sealing is live a box holds at most one seal.
        for other in ledger["seals"].values():
            if other["box_no"] == box_no and \
                    other["status"] != SEAL_COUNTED:
                raise LuggageError(
                    "BOX_IN_USE",
                    "box %r is still under live seal %r (status %s); it can "
                    "be reused only after the count is closed"
                    % (box_no, other["seal_id"], other["status"]), 409,
                    {"box_no": box_no, "active_seal_id": other["seal_id"]})
        for tag in tags:
            item = self._get_item(ledger, tag)
            if item["custody"] not in (ITEM_REGISTERED, ITEM_LOOSE):
                raise LuggageError(
                    "NOT_IN_LOOSE_STOCK",
                    "item %r is %s, not piece-confirmed loose stock; it must "
                    "be individually confirmed before packing"
                    % (tag, item["custody"]), 409,
                    {"tag": tag, "custody": item["custody"]})
            if item["current_station"] != station:
                raise LuggageError(
                    "STATION_MISMATCH",
                    "item %r is loose at %r but the sealing station is %r"
                    % (tag, item["current_station"], station), 409,
                    {"tag": tag, "item_station": item["current_station"],
                     "station": station})
        seq = self._next_seq(ledger, "seal")
        seal_id = "SEAL-%04d" % seq
        if seal_no is None:
            seal_no = "SN-%06d" % seq
        now = _now()
        seal = {
            "seal_id": seal_id,
            "seal_no": seal_no,
            "box_no": box_no,
            "status": SEAL_SEALED,
            "sealed_station": station,
            "current_station": station,
            "manifest": tags,
            "scanned_tags": [],
            "anomalies": [],
            "receipt": None,
            "must_open_before_forward": False,
            "sealed_at": now,
            "opened_at": None,
            "closed_at": None,
        }
        ledger["seals"][seal_id] = seal
        for tag in tags:
            item = ledger["items"][tag]
            item["custody"] = ITEM_SEALED
            item["seal_id"] = seal_id
            item["dispatch_id"] = None
            item["current_station"] = station
            self._log_item(ledger, tag, EV_PACKED, audit, station=station,
                           seal_id=seal_id, box_no=box_no, seal_no=seal_no,
                           note="packed by manifest (box-level, not a piece "
                                "confirmation)")
        return {"seal": self._seal_view(ledger, seal)}

    # ==================================================================
    # opening / scanning / closing a count
    # ==================================================================
    def open_seal(self, body):
        return self._run("open_seal", body, self._open_seal)

    def _open_seal(self, body, ledger, audit):
        seal_id = _require_str(body.get("seal_id"), "seal_id")
        station = _require_str(body.get("station"), "station")
        reason = body.get("reason") or "open_for_count"
        seal = self._get_seal(ledger, seal_id)
        if self._active_dispatch_of(ledger, seal_id) is not None:
            raise LuggageError("SEAL_IN_TRANSIT",
                               "seal %r is on an active dispatch" % seal_id,
                               409, {"seal_id": seal_id})
        if seal["status"] != SEAL_SEALED:
            raise LuggageError("SEAL_NOT_SEALED",
                               "seal %r is %s; only a sealed box can be opened"
                               % (seal_id, seal["status"]), 409,
                               {"seal_id": seal_id, "status": seal["status"]})
        if seal["current_station"] != station:
            raise LuggageError("STATION_MISMATCH",
                               "seal %r is at %r, not %r"
                               % (seal_id, seal["current_station"], station),
                               409, {"seal_id": seal_id,
                                     "seal_station": seal["current_station"],
                                     "station": station})
        seal["status"] = SEAL_OPEN
        seal["opened_at"] = _now()
        seal["must_open_before_forward"] = False
        for tag in seal["manifest"]:
            item = ledger["items"][tag]
            item["custody"] = ITEM_PENDING_COUNT
            item["seal_id"] = seal_id
            self._log_item(ledger, tag, EV_OPENED, audit, station=station,
                           seal_id=seal_id, reason=reason)
        return {"seal": self._seal_view(ledger, seal)}

    def scan_tags(self, body):
        return self._run("scan_tags", body, self._scan_tags)

    def _scan_tags(self, body, ledger, audit):
        seal_id = _require_str(body.get("seal_id"), "seal_id")
        station = _require_str(body.get("station"), "station")
        raw = body.get("tags")
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list) or not raw:
            raise LuggageError("BAD_REQUEST",
                               "tags must be a non-empty list (or one string)")
        seal = self._get_seal(ledger, seal_id)
        if seal["status"] != SEAL_OPEN:
            raise LuggageError("SEAL_NOT_OPEN",
                               "seal %r is %s; scanning requires an open count"
                               % (seal_id, seal["status"]), 409,
                               {"seal_id": seal_id, "status": seal["status"]})
        if seal["current_station"] != station:
            raise LuggageError("STATION_MISMATCH",
                               "seal %r is at %r, not %r"
                               % (seal_id, seal["current_station"], station),
                               409, {"seal_id": seal_id,
                                     "seal_station": seal["current_station"],
                                     "station": station})
        manifest = set(seal["manifest"])
        scanned_now, anomalies = [], []
        for raw_tag in raw:
            tag = _require_str(raw_tag, "tag")
            if tag not in manifest:
                # Off-manifest scan: recorded as an anomaly; the station does
                # NOT gain custody of a piece it was not expecting.
                already = any(a["tag"] == tag for a in seal["anomalies"])
                rec = {"tag": tag, "station": station, "at": _now(),
                       "duplicate": already,
                       "note": "tag not on this seal's manifest; no custody "
                               "acquired"}
                seal["anomalies"].append(rec)
                anomalies.append(rec)
                continue
            if tag in seal["scanned_tags"]:
                # Re-scan of a manifest tag is an idempotent no-op; the item
                # may already have been packed onward.
                scanned_now.append(tag)
                continue
            seal["scanned_tags"].append(tag)
            item = ledger["items"][tag]
            item["custody"] = ITEM_LOOSE
            item["current_station"] = station
            item["seal_id"] = None
            item["dispatch_id"] = None
            self._log_item(ledger, tag, EV_SCANNED, audit, station=station,
                           seal_id=seal_id,
                           note="piece-by-piece confirmation; enters loose "
                                "stock and is immediately manageable")
            scanned_now.append(tag)
        return {"seal_id": seal_id, "station": station,
                "scanned": scanned_now, "anomalies": anomalies,
                "seal": self._seal_view(ledger, seal)}

    def close_count(self, body):
        return self._run("close_count", body, self._close_count)

    def _close_count(self, body, ledger, audit):
        seal_id = _require_str(body.get("seal_id"), "seal_id")
        station = _require_str(body.get("station"), "station")
        seal = self._get_seal(ledger, seal_id)
        if seal["status"] != SEAL_OPEN:
            raise LuggageError("SEAL_NOT_OPEN",
                               "seal %r is %s; no open count to close"
                               % (seal_id, seal["status"]), 409,
                               {"seal_id": seal_id, "status": seal["status"]})
        if seal["current_station"] != station:
            raise LuggageError("STATION_MISMATCH",
                               "seal %r is at %r, not %r"
                               % (seal_id, seal["current_station"], station),
                               409)
        found = list(seal["scanned_tags"])
        found_set = set(found)
        missing_tags = [t for t in seal["manifest"] if t not in found_set]
        now = _now()
        seal["status"] = SEAL_COUNTED
        seal["closed_at"] = now
        missing_records = []
        for tag in missing_tags:
            item = ledger["items"][tag]
            mid = "MISS-%04d" % self._next_seq(ledger, "missing")
            rec = {
                "missing_id": mid,
                "tag": tag,
                "seal_id": seal_id,
                "status": MISSING_OPEN,
                "declared_station": station,
                "declared_at": now,
                "recovered_station": None,
                "recovered_at": None,
                "recovered_op_id": None,
            }
            ledger["missing"][mid] = rec
            item["custody"] = ITEM_MISSING
            item["current_station"] = station
            item["seal_id"] = None
            item["dispatch_id"] = None
            item["missing_id"] = mid
            self._log_item(ledger, tag, EV_MISSING_DECLARED, audit,
                           station=station, seal_id=seal_id,
                           missing_id=mid,
                           note="manifest item not scanned when count closed")
            # Freeze the trace as of the declaration (the missing_declared
            # event is now on record): the last piece-by-piece confirmation and
            # the handovers up to this point are the answer the duty clerk
            # needs, and must not be rewritten by a later recovery.
            rec["trace_at_declaration"] = self._build_trace(ledger, rec)
            missing_records.append(self._missing_view(ledger, rec))
        for tag in found:
            self._log_item(ledger, tag, EV_COUNT_CLOSED, audit,
                           station=station, seal_id=seal_id,
                           result="found",
                           note="counted as physically seen by this sealing")
        # Items already packed into a new seal still count as found for THIS
        # sealing: their custody moved on, but the finding is on record.
        return {
            "seal_id": seal_id,
            "result": {
                "manifest": list(seal["manifest"]),
                "found_tags": found,
                "missing_tags": missing_tags,
                "anomalies": [dict(a) for a in seal["anomalies"]],
            },
            "missing": missing_records,
            "seal": self._seal_view(ledger, seal),
        }

    # ==================================================================
    # dispatch and receipt
    # ==================================================================
    def dispatch_seal(self, body):
        return self._run("dispatch_seal", body, self._dispatch_seal)

    def _dispatch_seal(self, body, ledger, audit):
        train_id = _require_str(body.get("train_id"), "train_id")
        seal_id = _require_str(body.get("seal_id"), "seal_id")
        boarding = _require_str(body.get("boarding_station"),
                                "boarding_station")
        alighting = _require_str(body.get("alighting_station"),
                                 "alighting_station")
        train = self._get_train(ledger, train_id)
        seal = self._get_seal(ledger, seal_id)
        if self._active_dispatch_of(ledger, seal_id) is not None:
            raise LuggageError("SEAL_IN_TRANSIT",
                               "seal %r already has an active dispatch"
                               % seal_id, 409, {"seal_id": seal_id})
        if seal["status"] != SEAL_SEALED:
            raise LuggageError("SEAL_NOT_SEALED",
                               "only a sealed box can be dispatched; seal %r "
                               "is %s" % (seal_id, seal["status"]), 409,
                               {"seal_id": seal_id, "status": seal["status"]})
        if seal.get("must_open_before_forward"):
            raise LuggageError(
                "SEAL_DAMAGED_MUST_OPEN",
                "seal %r arrived damaged or non-matching; the station must "
                "open and count it before any onward transfer" % seal_id, 409,
                {"seal_id": seal_id, "receipt": seal.get("receipt")})
        if seal["current_station"] != boarding:
            raise LuggageError(
                "BOARDING_MISMATCH",
                "boarding station must be the box's current station; seal %r "
                "is at %r" % (seal_id, seal["current_station"]), 409,
                {"seal_id": seal_id, "box_station": seal["current_station"],
                 "boarding_station": boarding})
        b_stop = self._stop(train, boarding)
        a_stop = self._stop(train, alighting)
        if not a_stop["seq"] > b_stop["seq"]:
            raise LuggageError(
                "BAD_STOP_ORDER",
                "alighting station %r (seq %d) must be later than boarding "
                "station %r (seq %d) on train %r"
                % (alighting, a_stop["seq"], boarding, b_stop["seq"],
                   train_id), 409,
                {"boarding_seq": b_stop["seq"],
                 "alighting_seq": a_stop["seq"]})
        # A box carrying items due at the boarding station must be opened here;
        # it cannot leave with its original seal.  This also blocks forwarding
        # a taken-over damaged/non-matching box before the mandatory count.
        due_here = [t for t in seal["manifest"]
                    if ledger["items"][t]["claim_station"] == boarding]
        if due_here:
            raise LuggageError(
                "DUE_ITEMS_MUST_OPEN",
                "box %r holds items claimable at %r; open and count them "
                "before forwarding" % (seal["box_no"], boarding), 409,
                {"seal_id": seal_id, "due_tags": due_here,
                 "station": boarding})
        did = "DSP-%04d" % self._next_seq(ledger, "dispatch")
        now = _now()
        dispatch = {
            "dispatch_id": did,
            "train_id": train_id,
            "seal_id": seal_id,
            "boarding_station": boarding,
            "alighting_station": alighting,
            "boarding_seq": b_stop["seq"],
            "alighting_seq": a_stop["seq"],
            "status": DISPATCH_ACTIVE,
            "created_at": now,
            "received_at": None,
            "receipt": None,
        }
        ledger["dispatches"][did] = dispatch
        seal["status"] = SEAL_IN_TRANSIT
        for tag in seal["manifest"]:
            item = ledger["items"][tag]
            item["custody"] = ITEM_IN_TRANSIT
            item["dispatch_id"] = did
            self._log_item(ledger, tag, EV_DISPATCHED, audit,
                           train_id=train_id, dispatch_id=did, seal_id=seal_id,
                           from_station=boarding, to_station=alighting,
                           boarding_seq=b_stop["seq"],
                           alighting_seq=a_stop["seq"])
        return {"dispatch": self._dispatch_view(dispatch),
                "seal": self._seal_view(ledger, seal)}

    def receive_seal(self, body):
        return self._run("receive_seal", body, self._receive_seal)

    def _receive_seal(self, body, ledger, audit):
        dispatch_id = _require_str(body.get("dispatch_id"), "dispatch_id")
        station = _require_str(body.get("station"), "station")
        dispatch = ledger["dispatches"].get(dispatch_id)
        if dispatch is None:
            raise LuggageError("DISPATCH_NOT_FOUND",
                               "no dispatch %r" % dispatch_id, 404)
        seal = self._get_seal(ledger, dispatch["seal_id"])
        if dispatch["status"] != DISPATCH_ACTIVE:
            raise LuggageError("DISPATCH_NOT_ACTIVE",
                               "dispatch %r is already %s"
                               % (dispatch_id, dispatch["status"]), 409,
                               {"dispatch_id": dispatch_id,
                                "status": dispatch["status"]})
        if station != dispatch["alighting_station"]:
            raise LuggageError(
                "NOT_DESTINATION",
                "only the destination station %r may sign for dispatch %r"
                % (dispatch["alighting_station"], dispatch_id), 409,
                {"dispatch_id": dispatch_id,
                 "destination": dispatch["alighting_station"],
                 "station": station})
        intact = body.get("seal_intact")
        matches = body.get("seal_matches")
        if not isinstance(intact, bool) or not isinstance(matches, bool):
            raise LuggageError("BAD_REQUEST",
                               "seal_intact and seal_matches are required "
                               "booleans")
        note = body.get("note")
        now = _now()
        receipt = {"station": station, "seal_intact": intact,
                   "seal_matches": matches, "note": note, "at": now}
        dispatch["status"] = DISPATCH_RECEIVED
        dispatch["received_at"] = now
        dispatch["receipt"] = dict(receipt)
        good = intact and matches
        seal["status"] = SEAL_SEALED
        seal["current_station"] = station
        seal["receipt"] = dict(receipt)
        # A damaged or non-matching seal may be taken over, but the box must
        # be opened and counted before it can continue under any seal.
        seal["must_open_before_forward"] = not good
        for tag in seal["manifest"]:
            item = ledger["items"][tag]
            item["custody"] = ITEM_SEALED
            item["dispatch_id"] = None
            item["current_station"] = station
            self._log_item(ledger, tag, EV_RECEIVED, audit, station=station,
                           train_id=dispatch["train_id"],
                           dispatch_id=dispatch_id, seal_id=seal["seal_id"],
                           seal_intact=intact, seal_matches=matches,
                           box_level_only=True,
                           note="whole-box receipt; proves the box arrived, "
                                "not the contents")
        return {"dispatch": self._dispatch_view(dispatch),
                "seal": self._seal_view(ledger, seal),
                "intact_and_matching": good,
                "must_open_before_forward": not good}

    # ==================================================================
    # recovery and delivery
    # ==================================================================
    def recover_item(self, body):
        return self._run("recover_item", body, self._recover_item)

    def _recover_item(self, body, ledger, audit):
        missing_id = _require_str(body.get("missing_id"), "missing_id")
        tag = _require_str(body.get("tag"), "tag")
        station = _require_str(body.get("station"), "station")
        rec = ledger["missing"].get(missing_id)
        if rec is None:
            raise LuggageError("MISSING_NOT_FOUND",
                               "no missing record %r" % missing_id, 404)
        if rec["tag"] != tag:
            raise LuggageError("TAG_MISMATCH",
                               "missing record %r is for tag %r, not %r"
                               % (missing_id, rec["tag"], tag), 409,
                               {"missing_id": missing_id,
                                "record_tag": rec["tag"], "tag": tag})
        if rec["status"] != MISSING_OPEN:
            raise LuggageError("MISSING_ALREADY_RESOLVED",
                               "missing record %r is already resolved"
                               % missing_id, 409, {"missing_id": missing_id})
        item = self._get_item(ledger, tag)
        if item["custody"] != ITEM_MISSING:
            raise LuggageError("ITEM_NOT_MISSING",
                               "item %r is %s, not an open missing item"
                               % (tag, item["custody"]), 409,
                               {"tag": tag, "custody": item["custody"]})
        now = _now()
        rec["status"] = MISSING_RESOLVED
        rec["recovered_station"] = station
        rec["recovered_at"] = now
        rec["recovered_op_id"] = body["op_id"]
        item["custody"] = ITEM_LOOSE
        item["current_station"] = station
        item["seal_id"] = None
        item["dispatch_id"] = None
        item["missing_id"] = missing_id
        self._log_item(ledger, tag, EV_RECOVERED, audit, station=station,
                       missing_id=missing_id,
                       note="recovered piece-by-piece; original missing "
                            "history is retained")
        return {"missing": self._missing_view(ledger, rec),
                "item": self._item_view(item)}

    def deliver_item(self, body):
        return self._run("deliver_item", body, self._deliver_item)

    def _deliver_item(self, body, ledger, audit):
        tag = _require_str(body.get("tag"), "tag")
        station = _require_str(body.get("station"), "station")
        credential = _require_str(body.get("credential"), "credential")
        item = self._get_item(ledger, tag)
        if item["custody"] == ITEM_DELIVERED:
            raise LuggageError("ALREADY_DELIVERED",
                               "item %r has already been delivered" % tag,
                               409, {"tag": tag})
        if item["custody"] not in (ITEM_REGISTERED, ITEM_LOOSE):
            raise LuggageError("NOT_IN_LOOSE_STOCK",
                               "item %r is %s; it must be individually "
                               "confirmed into loose stock before delivery"
                               % (tag, item["custody"]), 409,
                               {"tag": tag, "custody": item["custody"]})
        if item["current_station"] != station:
            raise LuggageError("STATION_MISMATCH",
                               "item %r is at %r, not %r"
                               % (tag, item["current_station"], station), 409,
                               {"tag": tag,
                                "item_station": item["current_station"],
                                "station": station})
        if item["claim_station"] != station:
            raise LuggageError("NOT_CLAIM_STATION",
                               "item %r is claimable only at %r"
                               % (tag, item["claim_station"]), 409,
                               {"tag": tag,
                                "claim_station": item["claim_station"],
                                "station": station})
        if item["credential"] != credential:
            raise LuggageError("CREDENTIAL_MISMATCH",
                               "pickup credential does not match item %r"
                               % tag, 403, {"tag": tag})
        item["custody"] = ITEM_DELIVERED
        item["delivered_at"] = _now()
        item["current_station"] = station
        self._log_item(ledger, tag, EV_DELIVERED, audit, station=station,
                       note="delivered to passenger after credential check")
        return {"item": self._item_view(item)}

    # ==================================================================
    # queries
    # ==================================================================
    def list_trains(self):
        with self._lock:
            ledger = self._load()
            return [{"train_id": t["train_id"], "stops": list(t["stops"])}
                    for t in ledger["trains"].values()]

    def get_item(self, tag):
        with self._lock:
            ledger = self._load()
            item = self._get_item(ledger, tag)
            view = self._item_view(item)
            view["history"] = [dict(e) for e in item["history"]]
            return view

    def list_items(self, station=None, custody=None):
        with self._lock:
            ledger = self._load()
            out = []
            for item in ledger["items"].values():
                if station is not None and item["current_station"] != station:
                    continue
                if custody is not None and item["custody"] != custody:
                    continue
                out.append(self._item_view(item))
            return out

    def loose_stock(self, station):
        """Piece-confirmed items directly manageable at ``station``.

        Both ``registered`` (confirmed at the origin) and ``loose``
        (re-confirmed by a scan/recovery) custody states count as loose stock.
        """
        with self._lock:
            ledger = self._load()
            return [self._item_view(it) for it in ledger["items"].values()
                    if it["current_station"] == station
                    and it["custody"] in (ITEM_REGISTERED, ITEM_LOOSE)]

    def get_seal(self, seal_id):
        with self._lock:
            ledger = self._load()
            seal = self._get_seal(ledger, seal_id)
            view = self._seal_view(ledger, seal)
            view["dispatches"] = [
                self._dispatch_view(d)
                for d in ledger["dispatches"].values()
                if d["seal_id"] == seal_id]
            return view

    def list_seals(self, status=None, box_no=None):
        with self._lock:
            ledger = self._load()
            out = []
            for seal in ledger["seals"].values():
                if status is not None and seal["status"] != status:
                    continue
                if box_no is not None and seal["box_no"] != box_no:
                    continue
                out.append(self._seal_view(ledger, seal))
            return out

    def list_dispatches(self, status=None, train_id=None):
        with self._lock:
            ledger = self._load()
            out = []
            for d in ledger["dispatches"].values():
                if status is not None and d["status"] != status:
                    continue
                if train_id is not None and d["train_id"] != train_id:
                    continue
                out.append(self._dispatch_view(d))
            return out

    def get_dispatch(self, dispatch_id):
        with self._lock:
            ledger = self._load()
            d = ledger["dispatches"].get(dispatch_id)
            if d is None:
                raise LuggageError("DISPATCH_NOT_FOUND",
                                   "no dispatch %r" % dispatch_id, 404)
            return self._dispatch_view(d)

    def get_missing(self, missing_id):
        with self._lock:
            ledger = self._load()
            rec = ledger["missing"].get(missing_id)
            if rec is None:
                raise LuggageError("MISSING_NOT_FOUND",
                                   "no missing record %r" % missing_id, 404)
            return self._missing_view(ledger, rec)

    def list_missing(self, status=None, tag=None):
        with self._lock:
            ledger = self._load()
            out = []
            for rec in ledger["missing"].values():
                if status is not None and rec["status"] != status:
                    continue
                if tag is not None and rec["tag"] != tag:
                    continue
                out.append(self._missing_view(ledger, rec))
            return out


    # ==================================================================
    # views
    # ==================================================================
    def _item_view(self, item):
        view = {k: item[k] for k in (
            "tag", "origin_station", "claim_station", "credential",
            "custody", "current_station", "seal_id", "dispatch_id",
            "registered_at", "delivered_at") if k in item}
        view["history_len"] = len(item["history"])
        return view

    def _seal_view(self, ledger, seal):
        active = self._active_dispatch_of(ledger, seal["seal_id"])
        return {
            "seal_id": seal["seal_id"],
            "seal_no": seal["seal_no"],
            "box_no": seal["box_no"],
            "status": seal["status"],
            "sealed_station": seal["sealed_station"],
            "current_station": seal["current_station"],
            "manifest": list(seal["manifest"]),
            "scanned_tags": list(seal["scanned_tags"]),
            "anomalies": [dict(a) for a in seal["anomalies"]],
            "active_dispatch_id": active["dispatch_id"] if active else None,
            "receipt": dict(seal["receipt"]) if seal.get("receipt") else None,
            "must_open_before_forward":
                bool(seal.get("must_open_before_forward")),
            "sealed_at": seal["sealed_at"],
            "closed_at": seal.get("closed_at"),
        }

    def _dispatch_view(self, d):
        view = {k: d[k] for k in (
            "dispatch_id", "train_id", "seal_id", "boarding_station",
            "alighting_station", "boarding_seq", "alighting_seq",
            "status", "created_at", "received_at") if k in d}
        if d.get("receipt") is not None:
            view["receipt"] = dict(d["receipt"])
        return view

    def _missing_view(self, ledger, rec):
        view = {k: rec[k] for k in (
            "missing_id", "tag", "seal_id", "status", "declared_station",
            "declared_at", "recovered_station", "recovered_at",
            "recovered_op_id") if k in rec}
        # ``trace`` answers the duty-clerk question and is frozen at the moment
        # the shortage was declared (last piece confirmation + every handover
        # up to that point).  ``trace_live`` keeps that frozen chain and
        # appends any later recovery, so the original conclusion is never
        # rewritten but the resolution is visible too.
        frozen = [dict(r) for r in rec.get("trace_at_declaration",
                                           self._build_trace(ledger, rec))]
        view["trace"] = frozen
        live = [dict(r) for r in frozen]
        if rec.get("recovered_at") is not None:
            live.append({
                "kind": EV_RECOVERED,
                "at": rec["recovered_at"],
                "station": rec["recovered_station"],
                "note": "recovered after the shortage was declared",
            })
        view["trace_live"] = live
        return view

    def _build_trace(self, ledger, rec):
        """Last piece-confirmation station + every later handover.

        Whole-box ``received`` events are flagged ``box_level_only``: they
        prove the box arrived, never that the missing item was inside it.
        """
        item = ledger["items"].get(rec["tag"])
        history = item["history"] if item else []
        last_idx = None
        for i in range(len(history) - 1, -1, -1):
            if history[i]["kind"] in CONFIRMATION_EVENTS:
                last_idx = i
                break
        trace = []
        if last_idx is None:
            return trace
        ev = history[last_idx]
        trace.append({"kind": "last_confirmation", "event": ev["kind"],
                      "station": ev.get("station"), "at": ev["at"],
                      "note": "last piece-by-piece confirmation"})
        for ev in history[last_idx + 1:]:
            if ev["kind"] not in (EV_DISPATCHED, EV_RECEIVED, EV_OPENED,
                                  EV_COUNT_CLOSED, EV_MISSING_DECLARED,
                                  EV_RECOVERED):
                continue
            row = {"kind": ev["kind"], "at": ev["at"]}
            for f in ("station", "train_id", "dispatch_id", "from_station",
                      "to_station", "seal_id", "seal_intact", "seal_matches"):
                if f in ev:
                    row[f] = ev[f]
            if ev["kind"] == EV_RECEIVED:
                row["box_level_only"] = True
                row["note"] = "whole-box receipt does not prove the item"
            trace.append(row)
        return trace
