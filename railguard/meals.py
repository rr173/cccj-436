"""Meal booking and handover verification for tourist-train dining cars.

This is a persistence-first feature module of RailGuard in the style of
:mod:`railguard.luggage`: one in-process lock serialises every mutation, each
accepted operation is derived from the current snapshot, and the whole meal
ledger is written through :class:`~railguard.store.JsonStore` (atomic
checksummed snapshot plus an append-only audit log), so a process restart
loses nothing and a retried write returns its original result.

Domain vocabulary
-----------------
* **ingredient lot (原料批号)** — a supplier batch of raw material, registered
  with its allergen labels (过敏原标签, normalised upper-case codes such as
  ``GLUTEN`` / ``SOY`` / ``PEANUT``).  A recalled lot must never be used in a
  newly registered finished batch again.
* **product batch (成品批号)** — one prepared batch of one dish (餐品) on one
  RailGuard train, made from a fixed list of ingredient lots, with a prepared
  portion count and an inclusive claim window ``[start_stop, end_stop]``
  (首尾站均包含).  Every portion of one batch is identical; batches never move
  between trains.
* **booking / order (预订单)** — exactly one portion for one passenger: train,
  pickup stop, accepted dish names and allergen labels to avoid.  Orders are
  considered in acceptance order (受理先后).
* **receipt (交餐回执)** — the immutable record of one accepted handover:
  the confirmed order, the actually handed product batch and every ingredient
  lot that batch was made from.
* **recall (召回)** — a supplier recall of an ingredient lot.  The remaining
  portions of every product batch using that lot leave available stock at
  once; already issued meals keep their receipts and are findable by the
  recalled lot so the crew can notify the affected pre-orders.

The allocation rule (the heart of the feature)
---------------------------------------------
Whenever available products or live bookings change, the confirmation and
waitlist lists are rebuilt from scratch in acceptance order.  For each order
in turn the service asks whether *this order together with all orders already
confirmed in this round* can be fulfilled simultaneously from the remaining
portions (a deterministic bipartite capacity matching).  If yes the order is
confirmed; otherwise it is waitlisted and the next order is still considered.
Unhanded portions may be re-arranged on every rebuild; one physical portion can
only ever serve one order, even when its batch is claimable at several stops.

A handover is accepted only at the train's currently registered serving stop,
for a confirmed order, with a product batch that matches the order (train,
inclusive stop window, accepted dish, no avoided allergen) and is still usable,
and — the decisive check — when issuing that one portion leaves **all other
currently confirmed orders** jointly fulfillable.  This is what answers "can
this box in my hand go out now?".
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections import deque

from .store import JsonStore

LEDGER_ID = "__meal_ledger__"

# Order lifecycle states.
ORDER_CONFIRMED = "confirmed"      # 已确认: a feasible allocation exists
ORDER_WAITLISTED = "waitlisted"    # 候补: could not be confirmed this round
ORDER_DELIVERED = "delivered"       # 领毕: handover accepted (terminal)
ORDER_CANCELLED = "cancelled"       # 已撤销 by the crew (terminal)
ORDER_EXPIRED = "expired"          # 越过领取站仍未领 (terminal)

LIVE_ORDER_STATUSES = (ORDER_CONFIRMED, ORDER_WAITLISTED)
TERMINAL_ORDER_STATUSES = (ORDER_DELIVERED, ORDER_CANCELLED, ORDER_EXPIRED)


class MealError(Exception):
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
        raise MealError(code, "%s must be a non-empty string" % field)
    return value.strip()


def _require_pos_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise MealError("BAD_REQUEST",
                        "%s must be a positive integer" % field)
    return value


def _norm_labels(raw, field="allergens"):
    """Normalise allergen label lists to deduplicated upper-case codes."""
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise MealError("BAD_REQUEST", "%s must be a list of label strings"
                        % field)
    out = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise MealError("BAD_REQUEST",
                            "%s entries must be non-empty strings" % field)
        label = item.strip().upper()
        if label not in out:
            out.append(label)
    return sorted(out)


def _content_hash(route, body):
    blob = json.dumps({"route": route, "body": body}, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class MealService:
    """All meal registration, booking, allocation, handover and recall ops."""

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
            "counters": {"order": 0, "receipt": 0, "recall": 0, "accept": 0},
            "trains": {},          # train_id -> train service + serving state
            "ingredients": {},     # lot_no -> ingredient lot
            "products": {},        # batch_no -> finished product batch
            "orders": {},          # order_id -> booking
            "receipts": {},        # receipt_id -> handover receipt
            "recalls": {},         # recall_id -> recall record
            "plans": {},           # train_id -> latest allocation round
            "operations": {},      # request_id -> idempotency record
        }

    def _load(self):
        body = self.store.load(LEDGER_ID)
        if body is None:
            return self._blank()
        body.setdefault("counters",
                        {"order": 0, "receipt": 0, "recall": 0, "accept": 0})
        for key in ("trains", "ingredients", "products", "orders",
                    "receipts", "recalls", "plans", "operations"):
            body.setdefault(key, {})
        return body

    def _save(self, ledger, audit):
        self.store.save(LEDGER_ID, ledger, events=audit or None)

    def _next_seq(self, ledger, kind):
        ledger["counters"][kind] += 1
        return ledger["counters"][kind]

    # ------------------------------------------------------------------
    # idempotency: every write carries a client request number
    # ------------------------------------------------------------------
    def _run(self, route, body, fn):
        """Run a mutation under the request-number idempotency contract.

        The same ``request_id`` with the same route+content returns the
        original result (``replayed: true``); the same number with different
        content is refused with ``REQUEST_ID_CONFLICT`` (HTTP 409).
        """
        if not isinstance(body, dict):
            raise MealError("BAD_REQUEST", "request body must be an object")
        request_id = _require_str(body.get("request_id"), "request_id",
                                  "MISSING_REQUEST_ID")
        content = _content_hash(route, body)
        with self._lock:
            ledger = self._load()
            prior = ledger["operations"].get(request_id)
            if prior is not None:
                if prior["content_hash"] != content:
                    raise MealError(
                        "REQUEST_ID_CONFLICT",
                        "request_id %r was already used with different "
                        "content" % request_id, 409,
                        {"request_id": request_id,
                         "stored_route": prior["route"],
                         "incoming_route": route})
                out = dict(prior["result"])
                out["replayed"] = True
                return out
            audit = []
            result = fn(body, ledger, audit)
            if not isinstance(result, dict):
                raise MealError("INTERNAL", "operation returned no view")
            ledger["operations"][request_id] = {
                "request_id": request_id, "route": route,
                "content_hash": content, "result": result, "at": _now()}
            self._save(ledger, audit)
            out = dict(result)
            out["replayed"] = False
            return out

    # ------------------------------------------------------------------
    # lookups / validation helpers
    # ------------------------------------------------------------------
    def _get_train(self, ledger, train_id):
        train = ledger["trains"].get(train_id)
        if train is None:
            raise MealError("TRAIN_NOT_FOUND",
                            "no meal train %r; register its stops first"
                            % train_id, 404, {"train_id": train_id})
        return train

    def _get_ingredient(self, ledger, lot_no):
        ing = ledger["ingredients"].get(lot_no)
        if ing is None:
            raise MealError("INGREDIENT_NOT_FOUND",
                            "no ingredient lot %r" % lot_no, 404,
                            {"lot_no": lot_no})
        return ing

    def _get_product(self, ledger, batch_no):
        product = ledger["products"].get(batch_no)
        if product is None:
            raise MealError("PRODUCT_BATCH_NOT_FOUND",
                            "no finished product batch %r" % batch_no, 404,
                            {"batch_no": batch_no})
        return product

    def _get_order(self, ledger, order_id):
        order = ledger["orders"].get(order_id)
        if order is None:
            raise MealError("ORDER_NOT_FOUND",
                            "no meal booking %r" % order_id, 404,
                            {"order_id": order_id})
        return order

    def _stop(self, train, name):
        for stop in train["stops"]:
            if stop["name"] == name:
                return stop
        raise MealError("STOP_NOT_FOUND",
                        "train %r does not stop at %r"
                        % (train["train_id"], name), 404,
                        {"train_id": train["train_id"], "station": name})

    def _stop_by_seq(self, train, seq):
        for stop in train["stops"]:
            if stop["seq"] == seq:
                return stop
        raise MealError("STOP_NOT_FOUND",
                        "train %r has no stop with seq %r"
                        % (train["train_id"], seq), 404,
                        {"train_id": train["train_id"], "seq": seq})

    def _resolve_stop(self, train, value, field):
        if isinstance(value, bool) or not isinstance(value, int):
            raise MealError("BAD_REQUEST", "%s must be an integer stop seq"
                            % field)
        return self._stop_by_seq(train, value)

    def _resolve_window(self, train, body):
        """Resolve the inclusive claim window from station names or seqs."""
        start_name = body.get("start_station")
        end_name = body.get("end_station")
        if start_name is not None or end_name is not None:
            if not isinstance(start_name, str) or not start_name.strip() \
                    or not isinstance(end_name, str) or not end_name.strip():
                raise MealError("BAD_REQUEST",
                                "start_station and end_station are required")
            start = self._stop(train, start_name.strip())
            end = self._stop(train, end_name.strip())
        else:
            if body.get("start_seq") is None or body.get("end_seq") is None:
                raise MealError("BAD_REQUEST",
                                "provide start_station/end_station or "
                                "start_seq/end_seq")
            start = self._resolve_stop(train, body["start_seq"], "start_seq")
            end = self._resolve_stop(train, body["end_seq"], "end_seq")
        if end["seq"] < start["seq"]:
            raise MealError("BAD_WINDOW",
                            "claim window end %s (seq %d) is before start %s "
                            "(seq %d)" % (end["name"], end["seq"],
                                           start["name"], start["seq"]), 409,
                            {"start_seq": start["seq"], "end_seq": end["seq"]})
        return start, end

    # ------------------------------------------------------------------
    # compatibility and the deterministic capacity matching
    # ------------------------------------------------------------------
    @staticmethod
    def _cap(product, override=None):
        if override is not None and product["batch_no"] in override:
            return max(0, int(override[product["batch_no"]]))
        return max(0, product["prepared"]
                   - product["delivered_count"]
                   - product["recalled_count"])

    def _compatible(self, order, product):
        return not self._mismatch_reasons(order, product)

    def _mismatch_reasons(self, order, product):
        reasons = []
        if product["train_id"] != order["train_id"]:
            reasons.append("train_mismatch")
        if not (product["window_start_seq"] <= order["pickup_seq"]
                <= product["window_end_seq"]):
            reasons.append("stop_window")
        if product["meal"] not in order["acceptable_meals"]:
            reasons.append("meal_not_accepted")
        conflict = sorted(set(order.get("avoid_allergens", []))
                          & set(product.get("allergen_labels", [])))
        if conflict:
            reasons.append({"allergen_conflict": conflict})
        return reasons

    def _match(self, orders, products, cap_override=None):
        """Bipartite capacity matching: every order gets one compatible part.

        Nodes: source -> each order (cap 1) -> each compatible product batch
        (cap 1 edge) -> sink (cap = batch available portions).  Edmonds-Karp
        with adjacency built in deterministic order (orders by acceptance
        order, batches by registry insertion) makes the chosen assignment
        reproducible.

        Returns ``(True, {order_id: batch_no})`` or ``(False, {})``.
        """
        m, n = len(orders), len(products)
        if m == 0:
            return True, {}
        if n == 0:
            return False, {}
        source = 0
        order_base = 1
        product_base = 1 + m
        sink = 1 + m + n
        node_count = sink + 1
        graph = [[] for _ in range(node_count)]

        def add_edge(u, v, cap):
            # Forward edge shape: [to, index of reverse edge in graph[to], cap]
            fwd = [v, len(graph[v]), cap]
            rev = [u, len(graph[u]), 0]
            graph[u].append(fwd)
            graph[v].append(rev)
            return fwd

        for i in range(m):
            add_edge(source, order_base + i, 1)
        edge_refs = {}
        for i, order in enumerate(orders):
            for j, product in enumerate(products):
                cap = self._cap(product, cap_override)
                if cap > 0 and self._compatible(order, product):
                    edge_refs[(i, j)] = add_edge(
                        order_base + i, product_base + j, 1)
        for j, product in enumerate(products):
            add_edge(product_base + j, sink,
                     self._cap(product, cap_override))

        total_flow = 0
        while True:
            parent = [None] * node_count
            parent[source] = (-1, -1)
            queue = deque([source])
            while queue and parent[sink] is None:
                u = queue.popleft()
                for ei, edge in enumerate(graph[u]):
                    v, _rev, cap = edge
                    if cap > 0 and parent[v] is None:
                        parent[v] = (u, ei)
                        queue.append(v)
            if parent[sink] is None:
                break
            bottleneck = None
            v = sink
            while v != source:
                u, ei = parent[v]
                cap = graph[u][ei][2]
                bottleneck = cap if bottleneck is None else min(bottleneck,
                                                                cap)
                v = u
            v = sink
            while v != source:
                u, ei = parent[v]
                edge = graph[u][ei]
                edge[2] -= bottleneck
                graph[v][edge[1]][2] += bottleneck
                v = u
            total_flow += bottleneck

        if total_flow != m:
            return False, {}
        assignment = {}
        for (i, j), edge in edge_refs.items():
            # A unit order->batch edge carries its flow iff its residual cap
            # is now 0.
            if edge[2] == 0:
                assignment[orders[i]["order_id"]] = products[j]["batch_no"]
        if len(assignment) != m:
            return False, {}
        return True, assignment

    def _greedy_round(self, live_orders, products, cap_override=None):
        """The spec's acceptance-order incremental confirmation rule."""
        confirmed = []
        waitlisted = []
        for order in live_orders:
            ok, _assignment = self._match(confirmed + [order], products,
                                         cap_override)
            if ok:
                confirmed.append(order)
            else:
                waitlisted.append(order)
        assignment = {}
        if confirmed:
            ok, assignment = self._match(confirmed, products, cap_override)
            if not ok:  # pragma: no cover - the incremental checks imply this
                raise MealError("INTERNAL",
                                "confirmed set is not simultaneously fulfillable")
        return confirmed, waitlisted, assignment

    # ------------------------------------------------------------------
    # status transitions and the round rebuild
    # ------------------------------------------------------------------
    def _transition(self, order, status, audit, reason=None, **extra):
        old = order["status"]
        if old == status:
            return
        order["status"] = status
        order["updated_at"] = _now()
        event = {"kind": "order_status", "order_id": order["order_id"],
                 "train_id": order["train_id"], "from": old, "to": status,
                 "at": _now(), "reason": reason}
        event.update(extra)
        order.setdefault("history", []).append(event)
        audit.append(event)

    def _expire_passed(self, ledger, train, audit):
        """Uncollected orders whose pickup stop is behind the current stop
        end there and are never re-queued."""
        current_seq = train.get("current_seq")
        if current_seq is None:
            return []
        expired = []
        for order in ledger["orders"].values():
            if order["train_id"] != train["train_id"]:
                continue
            if order["status"] in LIVE_ORDER_STATUSES \
                    and order["pickup_seq"] < current_seq:
                order["expired_at"] = _now()
                self._transition(order, ORDER_EXPIRED, audit,
                                 reason="pickup stop %s (seq %d) passed; "
                                        "order closed without re-queue"
                                 % (order["pickup_station"],
                                    order["pickup_seq"]),
                                 current_seq=current_seq)
                expired.append(order["order_id"])
        return expired

    def _recompute(self, ledger, train_id, audit, trigger=None):
        """Rebuild confirmed/waitlist lists for one train from current facts."""
        train = self._get_train(ledger, train_id)
        expired = self._expire_passed(ledger, train, audit)
        live = sorted(
            (o for o in ledger["orders"].values()
             if o["train_id"] == train_id and o["status"] in LIVE_ORDER_STATUSES),
            key=lambda o: o["accepted_seq"])
        products = [p for p in ledger["products"].values()
                    if p["train_id"] == train_id]
        active = [p for p in products if self._cap(p) > 0]
        confirmed, waitlisted, assignment = self._greedy_round(live, active)
        confirmed_ids = [o["order_id"] for o in confirmed]
        wait_ids = [o["order_id"] for o in waitlisted]
        # Persist the round's classification onto the order records (the
        # greedy itself is a pure feasibility walk).
        confirmed_set = set(confirmed_ids)
        for order in live:
            target = (ORDER_CONFIRMED if order["order_id"] in confirmed_set
                      else ORDER_WAITLISTED)
            self._transition(order, target, audit,
                             reason="allocation round %s" % (trigger or "rebuild"))
        plan = {
            "train_id": train_id,
            "updated_at": _now(),
            "trigger": trigger,
            "current_seq": train.get("current_seq"),
            "considered": [o["order_id"] for o in live],
            "confirmed": confirmed_ids,
            "waitlisted": wait_ids,
            "expired_now": expired,
            "assignments": assignment,
            "capacities": {p["batch_no"]: self._cap(p) for p in products},
        }
        ledger["plans"][train_id] = plan
        audit.append({"kind": "plan_recomputed", "train_id": train_id,
                      "at": _now(), "trigger": trigger,
                      "confirmed": confirmed_ids, "waitlisted": wait_ids,
                      "expired_now": expired})
        return plan

    # ==================================================================
    # train services and serving station
    # ==================================================================
    def register_train(self, body):
        return self._run("register_meal_train", body, self._register_train)

    def _register_train(self, body, ledger, audit):
        train_id = _require_str(body.get("train_id"), "train_id")
        raw_stops = body.get("stops")
        if not isinstance(raw_stops, list) or not raw_stops:
            raise MealError("BAD_REQUEST", "stops must be a non-empty list")
        stops, names, seqs = [], set(), set()
        for i, sr in enumerate(raw_stops):
            if not isinstance(sr, dict):
                raise MealError("BAD_REQUEST", "stops[%d] must be an object" % i)
            seq = sr.get("seq")
            name = _require_str(sr.get("name"), "stops[%d].name" % i)
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise MealError("BAD_STOP_SEQ",
                                "stops[%d].seq must be an integer" % i)
            if seq in seqs:
                raise MealError("DUP_STOP_SEQ",
                                "stop seq %d appears twice" % seq, 409,
                                {"seq": seq})
            if name in names:
                raise MealError("DUP_STOP_NAME",
                                "station name %r appears twice" % name, 409,
                                {"name": name})
            seqs.add(seq)
            names.add(name)
            stops.append({"seq": seq, "name": name})
        input_seqs = [s["seq"] for s in stops]
        if any(b <= a for a, b in zip(input_seqs, input_seqs[1:])):
            raise MealError("BAD_STOP_ORDER",
                            "stop seqs must be given in strictly increasing "
                            "visiting order")
        stops.sort(key=lambda s: s["seq"])
        if train_id in ledger["trains"]:
            existing = ledger["trains"][train_id]
            if existing["stops"] != stops:
                raise MealError("TRAIN_EXISTS",
                                "meal train %r is already registered with a "
                                "different stop list" % train_id, 409,
                                {"train_id": train_id})
            return {"train": self._train_view(ledger, existing),
                    "replayed_register": True}
        train = {
            "train_id": train_id,
            "stops": stops,
            "current_seq": None,
            "current_station": None,
            "serving_updated_at": None,
            "created_at": _now(),
        }
        ledger["trains"][train_id] = train
        audit.append({"kind": "meal_train_registered", "train_id": train_id,
                      "stops": [dict(s) for s in stops], "at": _now()})
        plan = self._recompute(ledger, train_id, audit,
                               trigger="train_registered")
        return {"train": self._train_view(ledger, train), "plan": plan}

    def set_serving_station(self, body):
        return self._run("set_serving_station", body,
                        self._set_serving_station)

    def _set_serving_station(self, body, ledger, audit):
        train_id = _require_str(body.get("train_id"), "train_id")
        train = self._get_train(ledger, train_id)
        station = body.get("station")
        seq = body.get("seq")
        if station is not None:
            station = _require_str(station, "station")
            stop = self._stop(train, station)
        elif seq is not None:
            stop = self._resolve_stop(train, seq, "seq")
        else:
            raise MealError("BAD_REQUEST",
                            "provide the current serving station as "
                            '"station" (name) or "seq"')
        current_seq = train.get("current_seq")
        if current_seq is not None and stop["seq"] < current_seq:
            raise MealError(
                "BAD_SERVING_STATION_ORDER",
                "the serving station can only advance in stop order; current "
                "is %s (seq %d), requested %s (seq %d)"
                % (train["current_station"], current_seq, stop["name"],
                   stop["seq"]), 409,
                {"current_seq": current_seq, "requested_seq": stop["seq"]})
        changed = current_seq != stop["seq"]
        train["current_seq"] = stop["seq"]
        train["current_station"] = stop["name"]
        train["serving_updated_at"] = _now()
        audit.append({"kind": "serving_station_set", "train_id": train_id,
                      "station": stop["name"], "seq": stop["seq"],
                      "changed": changed, "at": _now()})
        plan = self._recompute(ledger, train_id, audit,
                               trigger="serving_station=%s" % stop["name"])
        return {"train": self._train_view(ledger, train), "plan": plan,
                "station_changed": changed}

    # ==================================================================
    # ingredient lots and product batches
    # ==================================================================
    def register_ingredient(self, body):
        return self._run("register_ingredient", body,
                        self._register_ingredient)

    def _register_ingredient(self, body, ledger, audit):
        lot_no = _require_str(body.get("lot_no"), "lot_no")
        name = body.get("name")
        if name is not None:
            name = _require_str(name, "name")
        allergens = _norm_labels(body.get("allergens"), "allergens")
        if lot_no in ledger["ingredients"]:
            raise MealError("INGREDIENT_LOT_EXISTS",
                            "ingredient lot %r is already registered" % lot_no,
                            409, {"lot_no": lot_no})
        ing = {
            "lot_no": lot_no,
            "name": name or lot_no,
            "allergens": allergens,
            "recalled": False,
            "recall_id": None,
            "recalled_at": None,
            "registered_at": _now(),
        }
        ledger["ingredients"][lot_no] = ing
        audit.append({"kind": "ingredient_registered", "lot_no": lot_no,
                      "name": ing["name"], "allergens": allergens,
                      "at": _now()})
        return {"ingredient": self._ingredient_view(ledger, ing)}

    def register_product(self, body):
        return self._run("register_product", body, self._register_product)

    def _register_product(self, body, ledger, audit):
        batch_no = _require_str(body.get("batch_no"), "batch_no")
        meal = _require_str(body.get("meal"), "meal")
        train_id = _require_str(body.get("train_id"), "train_id")
        train = self._get_train(ledger, train_id)
        prepared = _require_pos_int(body.get("prepared"), "prepared")
        raw_lots = body.get("ingredient_lots")
        if not isinstance(raw_lots, list) or not raw_lots:
            raise MealError("BAD_REQUEST",
                            "ingredient_lots must be a non-empty list of "
                            "supplier lot numbers")
        lots = []
        for raw in raw_lots:
            lot = _require_str(raw, "ingredient_lots[]")
            if lot in lots:
                raise MealError("DUP_INGREDIENT_LOT",
                                "ingredient lot %r appears twice in batch %r"
                                % (lot, batch_no), 409, {"lot_no": lot})
            if lot not in ledger["ingredients"]:
                raise MealError("INGREDIENT_NOT_FOUND",
                                "batch %r references unregistered ingredient "
                                "lot %r; register it first" % (batch_no, lot),
                                404, {"lot_no": lot, "batch_no": batch_no})
            lots.append(lot)
        recalled = [lot for lot in lots
                    if ledger["ingredients"][lot]["recalled"]]
        if recalled:
            raise MealError("RECALLED_INGREDIENT",
                            "cannot register finished batch %r with recalled "
                            "ingredient lot(s) %s" % (batch_no, recalled), 409,
                            {"batch_no": batch_no, "recalled_lots": recalled})
        if batch_no in ledger["products"]:
            raise MealError("PRODUCT_BATCH_EXISTS",
                            "finished product batch %r is already registered"
                            % batch_no, 409, {"batch_no": batch_no})
        start, end = self._resolve_window(train, body)
        labels = sorted({label for lot in lots
                         for label in ledger["ingredients"][lot]["allergens"]})
        now = _now()
        product = {
            "batch_no": batch_no,
            "meal": meal,
            "train_id": train_id,
            "ingredient_lots": lots,
            "allergen_labels": labels,
            "prepared": prepared,
            "delivered_count": 0,
            "recalled_count": 0,
            "window_start_seq": start["seq"],
            "window_end_seq": end["seq"],
            "window_start_station": start["name"],
            "window_end_station": end["name"],
            "restocks": [],
            "recalls": [],
            "created_at": now,
        }
        ledger["products"][batch_no] = product
        audit.append({"kind": "product_registered", "batch_no": batch_no,
                      "meal": meal, "train_id": train_id,
                      "ingredient_lots": list(lots), "allergen_labels": labels,
                      "prepared": prepared,
                      "window": [start["seq"], end["seq"]], "at": now})
        plan = self._recompute(ledger, train_id, audit,
                               trigger="product_registered:%s" % batch_no)
        return {"product": self._product_view(ledger, product), "plan": plan}

    def restock_product(self, body):
        return self._run("restock_product", body, self._restock_product)

    def _restock_product(self, body, ledger, audit):
        batch_no = _require_str(body.get("batch_no"), "batch_no")
        add_count = _require_pos_int(body.get("add_count"), "add_count")
        product = self._get_product(ledger, batch_no)
        recalled = [lot for lot in product["ingredient_lots"]
                     if ledger["ingredients"][lot]["recalled"]]
        if recalled:
            raise MealError("RECALLED_INGREDIENT",
                            "cannot append portions to batch %r; it uses "
                            "recalled lot(s) %s" % (batch_no, recalled), 409,
                            {"batch_no": batch_no, "recalled_lots": recalled})
        product["prepared"] += add_count
        entry = {"add_count": add_count, "at": _now(),
                 "request_id": body["request_id"]}
        product["restocks"].append(entry)
        audit.append({"kind": "product_restocked", "batch_no": batch_no,
                      "add_count": add_count, "prepared": product["prepared"],
                      "at": entry["at"]})
        plan = self._recompute(ledger, product["train_id"], audit,
                               trigger="restock:%s+%d" % (batch_no, add_count))
        return {"product": self._product_view(ledger, product), "plan": plan,
                "added": add_count}

    # ==================================================================
    # bookings
    # ==================================================================
    def create_order(self, body):
        return self._run("create_order", body, self._create_order)

    def _create_order(self, body, ledger, audit):
        train_id = _require_str(body.get("train_id"), "train_id")
        train = self._get_train(ledger, train_id)
        order_id = body.get("order_id")
        if order_id is not None:
            order_id = _require_str(order_id, "order_id")
            if order_id in ledger["orders"]:
                raise MealError("ORDER_EXISTS",
                                "meal booking %r already exists" % order_id,
                                409, {"order_id": order_id})
        else:
            order_id = "MO-%04d" % self._next_seq(ledger, "order")
        # pickup stop: station name or seq
        pickup_station = body.get("pickup_station")
        if pickup_station is not None:
            pickup = self._stop(train, _require_str(pickup_station,
                                                     "pickup_station"))
        else:
            pickup = self._resolve_stop(
                train, body.get("pickup_seq"), "pickup_seq")
        raw_meals = body.get("acceptable_meals")
        if not isinstance(raw_meals, list) or not raw_meals:
            raise MealError("BAD_REQUEST",
                            "acceptable_meals must be a non-empty list")
        acceptable = []
        for meal in raw_meals:
            name = _require_str(meal, "acceptable_meals[]")
            if name not in acceptable:
                acceptable.append(name)
        avoid = _norm_labels(body.get("avoid_allergens"), "avoid_allergens")
        accepted_seq = self._next_seq(ledger, "accept")
        now = _now()
        order = {
            "order_id": order_id,
            "train_id": train_id,
            "pickup_seq": pickup["seq"],
            "pickup_station": pickup["name"],
            "acceptable_meals": acceptable,
            "avoid_allergens": avoid,
            "passenger_name": _optional_str(body.get("passenger_name")),
            "contact": _optional_str(body.get("contact")),
            "note": _optional_str(body.get("note")),
            "accepted_seq": accepted_seq,
            "status": ORDER_WAITLISTED,  # replaced by the round rebuild
            "created_at": now,
            "updated_at": now,
            "cancelled_at": None,
            "expired_at": None,
            "delivered_at": None,
            "receipt_id": None,
            "handed_batch_no": None,
            "created_request_id": body["request_id"],
            "history": [{
                "kind": "created", "at": now,
                "order_id": order_id, "train_id": train_id,
                "pickup_station": pickup["name"], "pickup_seq": pickup["seq"],
                "acceptable_meals": list(acceptable),
                "avoid_allergens": list(avoid),
                "request_id": body["request_id"]}],
        }
        ledger["orders"][order_id] = order
        audit.append(dict(order["history"][0]))
        plan = self._recompute(ledger, train_id, audit,
                               trigger="order_created:%s" % order_id)
        return {"order": self._order_view(ledger, order, plan),
                "plan": plan}

    def cancel_order(self, body):
        return self._run("cancel_order", body, self._cancel_order)

    def _cancel_order(self, body, ledger, audit):
        order_id = _require_str(body.get("order_id"), "order_id")
        order = self._get_order(ledger, order_id)
        if order["status"] == ORDER_DELIVERED:
            raise MealError("ORDER_ALREADY_DELIVERED",
                            "order %r was already handed out; it cannot be "
                            "cancelled" % order_id, 409,
                            {"order_id": order_id,
                             "receipt_id": order.get("receipt_id")})
        if order["status"] == ORDER_CANCELLED:
            raise MealError("ORDER_CANCELLED",
                            "order %r is already cancelled" % order_id, 409,
                            {"order_id": order_id})
        if order["status"] == ORDER_EXPIRED:
            raise MealError("ORDER_EXPIRED",
                            "order %r already ended after its pickup stop "
                            "was passed" % order_id, 409,
                            {"order_id": order_id})
        reason = _optional_str(body.get("reason")) or "cancelled by dining car"
        order["cancelled_at"] = _now()
        self._transition(order, ORDER_CANCELLED, audit, reason=reason,
                         request_id=body["request_id"])
        plan = self._recompute(ledger, order["train_id"], audit,
                               trigger="order_cancelled:%s" % order_id)
        return {"order": self._order_view(ledger, order, plan), "plan": plan}

    # ==================================================================
    # handover / issuance verification
    # ==================================================================
    def handover(self, body):
        return self._run("handover_meal", body, self._handover)

    def _handover(self, body, ledger, audit):
        order_id = _require_str(body.get("order_id"), "order_id")
        batch_no = _require_str(body.get("batch_no"), "batch_no")
        order = self._get_order(ledger, order_id)
        train = self._get_train(ledger, order["train_id"])

        if order["status"] == ORDER_DELIVERED:
            raise MealError("ORDER_ALREADY_DELIVERED",
                            "order %r already has receipt %s; one booking is "
                            "issued exactly once"
                            % (order_id, order.get("receipt_id")), 409,
                            {"order_id": order_id,
                             "receipt_id": order.get("receipt_id")})
        if order["status"] == ORDER_CANCELLED:
            raise MealError("ORDER_CANCELLED",
                            "order %r was cancelled and cannot be issued"
                            % order_id, 409, {"order_id": order_id})
        if order["status"] == ORDER_EXPIRED:
            raise MealError("ORDER_EXPIRED",
                            "order %r ended when its pickup stop was passed"
                            % order_id, 409, {"order_id": order_id})
        if order["status"] != ORDER_CONFIRMED:
            raise MealError("ORDER_WAITLISTED",
                            "order %r is waitlisted; only confirmed orders can "
                            "be handed at the station" % order_id, 409,
                            {"order_id": order_id, "status": order["status"],
                             "plan": ledger["plans"].get(order["train_id"])})

        current_seq = train.get("current_seq")
        if current_seq is None:
            raise MealError("SERVING_STATION_NOT_SET",
                            "train %r has no registered current serving "
                            "station; register it before issuing meals"
                            % train["train_id"], 409,
                            {"train_id": train["train_id"]})
        if order["pickup_seq"] != current_seq:
            raise MealError("PICKUP_STATION_NOT_CURRENT",
                            "order %r is claimable at %s (seq %d), but the "
                            "dining car is currently serving at %s (seq %d); "
                            "meals are handed only at the current serving stop"
                            % (order_id, order["pickup_station"],
                               order["pickup_seq"], train["current_station"],
                               current_seq), 409,
                            {"order_id": order_id,
                             "pickup_station": order["pickup_station"],
                             "pickup_seq": order["pickup_seq"],
                             "current_station": train["current_station"],
                             "current_seq": current_seq})
        station = body.get("station")
        if station is not None:
            station = _require_str(station, "station")
            if station != train["current_station"]:
                raise MealError("STATION_MISMATCH",
                                "submitted station %r is not the current "
                                "serving station %r for train %r"
                                % (station, train["current_station"],
                                   train["train_id"]), 409,
                                {"station": station,
                                 "current_station": train["current_station"]})

        product = self._get_product(ledger, batch_no)
        if product["train_id"] != order["train_id"]:
            raise MealError("BATCH_TRAIN_MISMATCH",
                            "product batch %r belongs to train %r but order "
                            "%r is on train %r; finished batches are never "
                            "transferred between trains"
                            % (batch_no, product["train_id"], order_id,
                               order["train_id"]), 409,
                            {"batch_no": batch_no,
                             "batch_train_id": product["train_id"],
                             "order_train_id": order["train_id"]})
        reasons = self._mismatch_reasons(order, product)
        if reasons:
            raise MealError("BATCH_DOES_NOT_MATCH_ORDER",
                            "batch %r does not satisfy order %r"
                            % (batch_no, order_id), 409,
                            {"order_id": order_id, "batch_no": batch_no,
                             "reasons": reasons})
        recalled_lots = [lot for lot in product["ingredient_lots"]
                         if ledger["ingredients"][lot]["recalled"]]
        if recalled_lots:
            raise MealError("BATCH_RECALLED",
                            "batch %r uses recalled ingredient lot(s) %s; its "
                            "remaining portions left available stock"
                            % (batch_no, recalled_lots), 409,
                            {"batch_no": batch_no,
                             "recalled_lots": recalled_lots})
        cap = self._cap(product)
        if cap <= 0:
            raise MealError("BATCH_NOT_AVAILABLE",
                            "batch %r has no available portions "
                            "(prepared=%d delivered=%d recalled=%d)"
                            % (batch_no, product["prepared"],
                               product["delivered_count"],
                               product["recalled_count"]), 409,
                            {"batch_no": batch_no,
                             "prepared": product["prepared"],
                             "delivered_count": product["delivered_count"],
                             "recalled_count": product["recalled_count"]})

        # The decisive look-ahead guard: after this one portion leaves this
        # batch, every OTHER currently confirmed order must still be jointly
        # fulfillable from what remains.
        other_confirmed = [
            o for o in ledger["orders"].values()
            if o["train_id"] == order["train_id"]
            and o["status"] == ORDER_CONFIRMED
            and o["order_id"] != order_id]
        train_products = [p for p in ledger["products"].values()
                          if p["train_id"] == order["train_id"]]
        post_issue_override = {batch_no: cap - 1}
        feasible, _assignment = self._match(other_confirmed, train_products,
                                            cap_override=post_issue_override)
        if not feasible:
            _c, stranded, _a = self._greedy_round(
                sorted(other_confirmed, key=lambda o: o["accepted_seq"]),
                [p for p in train_products if self._cap(
                    p, post_issue_override) > 0],
                cap_override=post_issue_override)
            raise MealError(
                "HANDOVER_WOULD_STRAND",
                "the box from batch %r cannot be handed to order %r now: "
                "after issuing it, confirmed order(s) %s could no longer be "
                "fulfilled" % (batch_no, order_id,
                               [o["order_id"] for o in stranded]), 409,
                {"order_id": order_id, "batch_no": batch_no,
                 "stranded_orders": [o["order_id"] for o in stranded],
                 "other_confirmed": [o["order_id"] for o in other_confirmed]})

        receipt_seq = self._next_seq(ledger, "receipt")
        receipt_id = "RC-%04d" % receipt_seq
        now = _now()
        receipt = {
            "receipt_id": receipt_id,
            "order_id": order_id,
            "train_id": order["train_id"],
            "passenger_name": order.get("passenger_name"),
            "serving_station": train["current_station"],
            "serving_seq": current_seq,
            "batch_no": batch_no,                # actual finished batch
            "meal": product["meal"],
            "ingredient_lots": list(product["ingredient_lots"]),
            "allergen_labels": list(product["allergen_labels"]),
            "issued_at": now,
            "request_id": body["request_id"],
            "staff": _optional_str(body.get("staff")),
            "note": _optional_str(body.get("note")),
        }
        ledger["receipts"][receipt_id] = receipt
        product["delivered_count"] += 1
        order["status"] = ORDER_DELIVERED
        order["updated_at"] = now
        order["delivered_at"] = now
        order["receipt_id"] = receipt_id
        order["handed_batch_no"] = batch_no
        order.setdefault("history", []).append({
            "kind": "delivered", "at": now, "order_id": order_id,
            "receipt_id": receipt_id, "batch_no": batch_no,
            "ingredient_lots": list(product["ingredient_lots"]),
            "station": train["current_station"], "request_id": body["request_id"]})
        audit.append({"kind": "meal_delivered", "at": now,
                      "receipt_id": receipt_id, "order_id": order_id,
                      "train_id": order["train_id"], "batch_no": batch_no,
                      "ingredient_lots": list(product["ingredient_lots"]),
                      "station": train["current_station"],
                      "request_id": body["request_id"]})
        plan = self._recompute(ledger, order["train_id"], audit,
                               trigger="handover:%s" % receipt_id)
        return {"receipt": self._receipt_view(receipt),
                "order": self._order_view(ledger, order, plan),
                "plan": plan}

    # ==================================================================
    # supplier recalls
    # ==================================================================
    def recall_ingredient(self, body):
        return self._run("recall_ingredient", body, self._recall_ingredient)

    def _recall_ingredient(self, body, ledger, audit):
        lot_no = _require_str(body.get("lot_no"), "lot_no")
        reason = _require_str(body.get("reason"), "reason")
        ing = self._get_ingredient(ledger, lot_no)
        if ing["recalled"]:
            raise MealError("INGREDIENT_ALREADY_RECALLED",
                            "ingredient lot %r is already under recall %s"
                            % (lot_no, ing.get("recall_id")), 409,
                            {"lot_no": lot_no,
                             "recall_id": ing.get("recall_id")})
        recall_id = "RCL-%04d" % self._next_seq(ledger, "recall")
        now = _now()
        ing["recalled"] = True
        ing["recall_id"] = recall_id
        ing["recalled_at"] = now

        affected_products = []
        affected_trains = set()
        receipt_ids = []
        for product in ledger["products"].values():
            if lot_no not in product["ingredient_lots"]:
                continue
            remaining = self._cap(product)
            product["recalled_count"] += remaining
            impact = {"recall_id": recall_id, "lot_no": lot_no,
                      "withdrawn_qty": remaining, "at": now}
            product["recalls"].append(impact)
            affected_products.append({
                "batch_no": product["batch_no"],
                "meal": product["meal"],
                "train_id": product["train_id"],
                "withdrawn_qty": remaining,
                "now_remaining": self._cap(product)})
            affected_trains.add(product["train_id"])
        for receipt in ledger["receipts"].values():
            if lot_no in receipt.get("ingredient_lots", []):
                receipt_ids.append(receipt["receipt_id"])

        recall = {
            "recall_id": recall_id,
            "lot_no": lot_no,
            "reason": reason,
            "staff": _optional_str(body.get("staff")),
            "at": now,
            "request_id": body["request_id"],
            "affected_products": affected_products,
            "receipt_ids": sorted(receipt_ids),
        }
        ledger["recalls"][recall_id] = recall
        audit.append({"kind": "ingredient_recalled", "at": now,
                      "recall_id": recall_id, "lot_no": lot_no,
                      "reason": reason,
                      "affected_products": affected_products,
                      "receipt_ids": sorted(receipt_ids),
                      "request_id": body["request_id"]})
        plans = {}
        for train_id in sorted(affected_trains):
            plans[train_id] = self._recompute(
                ledger, train_id, audit,
                trigger="recall:%s:%s" % (recall_id, lot_no))
        return {"recall": self._recall_view(ledger, recall),
                "affected_products": affected_products,
                "receipts": [self._receipt_view(ledger["receipts"][rid])
                             for rid in sorted(receipt_ids)],
                "plans": plans}

    # ==================================================================
    # queries
    # ==================================================================
    def list_trains(self):
        with self._lock:
            ledger = self._load()
            return [{"train_id": t["train_id"], "stops": list(t["stops"]),
                     "current_seq": t.get("current_seq"),
                     "current_station": t.get("current_station"),
                     "serving_updated_at": t.get("serving_updated_at"),
                     "order_count": sum(1 for o in ledger["orders"].values()
                                        if o["train_id"] == t["train_id"]),
                     "product_count": sum(
                         1 for p in ledger["products"].values()
                         if p["train_id"] == t["train_id"])}
                    for t in sorted(ledger["trains"].values(),
                                    key=lambda x: x["train_id"])]

    def get_train(self, train_id):
        with self._lock:
            ledger = self._load()
            train = self._get_train(ledger, train_id)
            return self._train_view(ledger, train)

    def list_orders(self, train_id=None, status=None):
        with self._lock:
            ledger = self._load()
            out = []
            for order in sorted(ledger["orders"].values(),
                                key=lambda o: o["accepted_seq"]):
                if train_id is not None and order["train_id"] != train_id:
                    continue
                if status is not None and order["status"] != status:
                    continue
                out.append(self._order_view(ledger, order))
            return out

    def get_order(self, order_id):
        with self._lock:
            ledger = self._load()
            order = self._get_order(ledger, order_id)
            view = self._order_view(ledger, order)
            view["history"] = [dict(e) for e in order.get("history", [])]
            if order.get("receipt_id"):
                view["receipt"] = self._receipt_view(
                    ledger["receipts"][order["receipt_id"]])
            return view

    def list_products(self, train_id=None):
        with self._lock:
            ledger = self._load()
            out = []
            for product in sorted(ledger["products"].values(),
                                  key=lambda p: (p["train_id"], p["batch_no"])):
                if train_id is not None and product["train_id"] != train_id:
                    continue
                out.append(self._product_view(ledger, product))
            return out

    def get_product(self, batch_no):
        with self._lock:
            ledger = self._load()
            return self._product_view(ledger, self._get_product(ledger,
                                                                  batch_no))

    def list_ingredients(self):
        with self._lock:
            ledger = self._load()
            return [self._ingredient_view(ledger, ing)
                    for ing in sorted(ledger["ingredients"].values(),
                                      key=lambda i: i["lot_no"])]

    def get_ingredient(self, lot_no):
        with self._lock:
            ledger = self._load()
            return self._ingredient_view(ledger, self._get_ingredient(
                ledger, lot_no))

    def list_receipts(self, train_id=None, lot_no=None):
        with self._lock:
            ledger = self._load()
            out = []
            for receipt in sorted(ledger["receipts"].values(),
                                  key=lambda r: r["issued_at"]):
                if train_id is not None and receipt["train_id"] != train_id:
                    continue
                if lot_no is not None and lot_no not in receipt.get(
                        "ingredient_lots", []):
                    continue
                out.append(self._receipt_view(receipt))
            return out

    def get_receipt(self, receipt_id):
        with self._lock:
            ledger = self._load()
            receipt = ledger["receipts"].get(receipt_id)
            if receipt is None:
                raise MealError("RECEIPT_NOT_FOUND",
                                "no handover receipt %r" % receipt_id, 404,
                                {"receipt_id": receipt_id})
            return self._receipt_view(receipt)

    def list_recalls(self):
        with self._lock:
            ledger = self._load()
            return [self._recall_view(ledger, recall)
                    for recall in sorted(ledger["recalls"].values(),
                                         key=lambda r: r["at"])]

    def get_recall(self, lot_no):
        """Recall record plus affected batches and the issued receipts that
        mention the recalled lot (the pre-orders to notify)."""
        with self._lock:
            ledger = self._load()
            ing = self._get_ingredient(ledger, lot_no)
            if not ing["recalled"]:
                raise MealError("RECALL_NOT_FOUND",
                                "ingredient lot %r has no recall record"
                                % lot_no, 404, {"lot_no": lot_no})
            recall = next((r for r in ledger["recalls"].values()
                           if r["recall_id"] == ing["recall_id"]), None)
            if recall is None:  # pragma: no cover - defensive
                raise MealError("RECALL_NOT_FOUND",
                                "recall record for %r is missing" % lot_no, 404)
            receipts = [self._receipt_view(r)
                        for r in ledger["receipts"].values()
                        if lot_no in r.get("ingredient_lots", [])]
            receipts.sort(key=lambda r: r["issued_at"])
            notifiable = []
            for receipt in receipts:
                order = ledger["orders"].get(receipt["order_id"])
                notifiable.append({
                    "order_id": receipt["order_id"],
                    "receipt_id": receipt["receipt_id"],
                    "train_id": receipt["train_id"],
                    "passenger_name": receipt.get("passenger_name"),
                    "contact": order.get("contact") if order else None,
                    "pickup_station": order["pickup_station"] if order else
                    receipt["serving_station"],
                    "batch_no": receipt["batch_no"],
                    "meal": receipt["meal"],
                    "issued_at": receipt["issued_at"],
                })
            affected = [self._product_view(
                ledger, p) for p in ledger["products"].values()
                if lot_no in p["ingredient_lots"]]
            return {
                "recall": self._recall_view(ledger, recall),
                "ingredient": self._ingredient_view(ledger, ing),
                "affected_products": affected,
                "receipts": receipts,
                "notifiable_orders": notifiable,
                "plans": {tid: ledger["plans"][tid]
                          for tid in sorted({p["train_id"] for p in
                                              ledger["products"].values()
                                              if lot_no in p["ingredient_lots"]}
                                             ) if tid in ledger["plans"]},
            }

    # ==================================================================
    # views
    # ==================================================================
    def _train_view(self, ledger, train):
        train_id = train["train_id"]
        products = [self._product_view(ledger, p)
                    for p in sorted(ledger["products"].values(),
                                    key=lambda p: p["batch_no"])
                    if p["train_id"] == train_id]
        orders = [self._order_view(ledger, o, ledger["plans"].get(train_id))
                  for o in sorted(ledger["orders"].values(),
                                  key=lambda o: o["accepted_seq"])
                  if o["train_id"] == train_id]
        receipts = [self._receipt_view(r)
                    for r in sorted(ledger["receipts"].values(),
                                    key=lambda r: r["issued_at"])
                    if r["train_id"] == train_id]
        counts = {"products": len(products),
                  "prepared": sum(p["prepared"] for p in products),
                  "remaining": sum(p["available_qty"] for p in products),
                  "delivered_portions": sum(p["delivered_count"]
                                            for p in products),
                  "recalled_portions": sum(p["recalled_count"]
                                           for p in products),
                  "orders": len(orders)}
        for status in ("confirmed", "waitlisted", "delivered", "cancelled",
                       "expired"):
            counts[status] = sum(1 for o in orders if o["status"] == status)
        return {
            "train_id": train_id,
            "stops": [dict(s) for s in train["stops"]],
            "current_seq": train.get("current_seq"),
            "current_station": train.get("current_station"),
            "serving_updated_at": train.get("serving_updated_at"),
            "created_at": train.get("created_at"),
            "counts": counts,
            "products": products,
            "orders": orders,
            "plan": ledger["plans"].get(train_id),
            "receipts": receipts,
        }

    def _order_view(self, ledger, order, plan=None):
        plan = plan if plan is not None else ledger["plans"].get(
            order["train_id"])
        assignments = (plan or {}).get("assignments", {})
        view = {k: order[k] for k in (
            "order_id", "train_id", "pickup_seq", "pickup_station",
            "acceptable_meals", "avoid_allergens", "passenger_name",
            "contact", "note", "accepted_seq", "status", "created_at",
            "updated_at", "cancelled_at", "expired_at", "delivered_at",
            "receipt_id", "handed_batch_no") if k in order}
        view["assigned_batch_no"] = (
            assignments.get(order["order_id"])
            if order["status"] == ORDER_CONFIRMED else None)
        view["history_len"] = len(order.get("history", []))
        return view

    def _product_view(self, ledger, product):
        ingredients = []
        for lot in product["ingredient_lots"]:
            ing = ledger["ingredients"].get(lot)
            ingredients.append({
                "lot_no": lot,
                "name": ing["name"] if ing else None,
                "allergens": list(ing["allergens"]) if ing else [],
                "recalled": bool(ing and ing["recalled"]),
                "recall_id": ing.get("recall_id") if ing else None,
            })
        return {
            "batch_no": product["batch_no"],
            "meal": product["meal"],
            "train_id": product["train_id"],
            "ingredient_lots": list(product["ingredient_lots"]),
            "ingredients": ingredients,
            "allergen_labels": list(product["allergen_labels"]),
            "prepared": product["prepared"],
            "delivered_count": product["delivered_count"],
            "recalled_count": product["recalled_count"],
            "available_qty": self._cap(product),
            "window_start_seq": product["window_start_seq"],
            "window_end_seq": product["window_end_seq"],
            "window_start_station": product["window_start_station"],
            "window_end_station": product["window_end_station"],
            "restocks": [dict(r) for r in product.get("restocks", [])],
            "recalls": [dict(r) for r in product.get("recalls", [])],
            "created_at": product["created_at"],
        }

    def _ingredient_view(self, ledger, ing):
        used_by = [p["batch_no"] for p in ledger["products"].values()
                   if ing["lot_no"] in p["ingredient_lots"]]
        return {
            "lot_no": ing["lot_no"],
            "name": ing["name"],
            "allergens": list(ing["allergens"]),
            "recalled": bool(ing["recalled"]),
            "recall_id": ing.get("recall_id"),
            "recalled_at": ing.get("recalled_at"),
            "registered_at": ing.get("registered_at"),
            "used_by_batches": sorted(used_by),
        }

    def _receipt_view(self, receipt):
        return dict(receipt)

    def _recall_view(self, ledger, recall):
        view = dict(recall)
        view["affected_products"] = [dict(a) for a in
                                     recall.get("affected_products", [])]
        return view


def _optional_str(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MealError("BAD_REQUEST", "optional text fields must be strings")
    return value.strip()
