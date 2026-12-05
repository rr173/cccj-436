"""HTTP JSON interface (stdlib only) for the consist-protection service.

Endpoints
---------
GET  /health
GET  /trains                                   list doc ids
POST /trains                                   create a train from a document
GET  /trains/<doc_id>                          snapshot (doc version + plan)
GET  /trains/<doc_id>/doc                      validated document
GET  /trains/<doc_id>/plan                     issued plan
GET  /trains/<doc_id>/plan/history             actually-ridden seats
GET  /trains/<doc_id>/events                   append-only event log
POST /trains/<doc_id>/events                   submit one event or a list
       body: {"events":[...], "atomic":bool}  or a bare event / bare list
POST /trains/<doc_id>/replan                   recompute unexecuted parts
POST /trains/<doc_id>/events/replay?from=N     re-derive (restart recovery)

Post-journey refunds (see :mod:`railguard.refund` and the independent
:mod:`railguard.refund_terminal`):

GET  /refunds/orders                          list refund orders
POST /refunds/orders                          register a paid order
GET  /refunds/orders/<order_id>               full ledger + correspondence
GET  /refunds/orders/<order_id>/requests/<ref_no>
POST /refunds/orders/<order_id>/conclusions    record/correct a conclusion
POST /refunds/orders/<order_id>/requests       submit (or replay) a refund
POST /refunds/orders/<order_id>/reconcile     query terminal and converge
GET  /refunds/orders/<order_id>/segments/<seg_id>/evidence
                                               advisory plan/voucher cross-check

Luggage sealed-box handover (see :mod:`railguard.luggage`):

POST /luggage/trains                           register a train service
GET  /luggage/trains                           list train services
POST /luggage/items                            register a checked item
GET  /luggage/items                            list items
GET  /luggage/items/<tag>                      item state + history
GET  /luggage/items/<tag>/history              item history only
GET  /luggage/stock/<station>                  loose stock at a station
POST /luggage/items/<tag>/deliver              credential-checked delivery
POST /luggage/seals                            seal a box from a manifest
GET  /luggage/seals                            list sealings
GET  /luggage/seals/<seal_id>                  one sealing + its dispatches
POST /luggage/seals/<seal_id>/open             open for a piece count
POST /luggage/seals/<seal_id>/scan             batch scan seen tags
POST /luggage/seals/<seal_id>/close            close count; declare missing
POST /luggage/dispatches                       dispatch a seal
GET  /luggage/dispatches                       list dispatches
GET  /luggage/dispatches/<dispatch_id>         one dispatch
POST /luggage/dispatches/<dispatch_id>/receive destination receipt
GET  /luggage/missing                          list missing records
GET  /luggage/missing/<missing_id>             one record + frozen trace
POST /luggage/missing/recover                  recover a found missing item

Meal bookings and handover verification (see :mod:`railguard.meals`):

POST /meals/trains                             register a meal train + stops
GET  /meals/trains                             list meal trains
GET  /meals/trains/<train_id>                  full meal service snapshot
POST /meals/trains/<train_id>/serving          register current serving stop
GET  /meals/trains/<train_id>/orders           orders of one train (?status=)
GET  /meals/trains/<train_id>/products         finished batch remaining stock
GET  /meals/trains/<train_id>/receipts         handover receipts of one train
POST /meals/ingredients                        register an ingredient lot + labels
GET  /meals/ingredients                        list ingredient lots
GET  /meals/ingredients/<lot_no>               one ingredient lot
POST /meals/products                           register a finished product batch
GET  /meals/products/<batch_no>                one product batch + remaining
POST /meals/products/<batch_no>/restock        append prepared portions
POST /meals/orders                             place a meal booking
GET  /meals/orders/<order_id>                  one order (+ receipt/history)
POST /meals/orders/<order_id>/cancel           cancel a live booking
POST /meals/orders/<order_id>/handover         verify and issue one meal
GET  /meals/receipts/<receipt_id>              one handover receipt
POST /meals/recalls                            recall an ingredient lot
GET  /meals/recalls                            list recalls
GET  /meals/recalls/<lot_no>                   recall + affected receipts/orders

Every response is JSON.  Errors use ``{"ok":false,"error":{...}}`` with a
stable machine-readable ``code``.
"""

from __future__ import annotations

import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote

from .luggage import LuggageError, LuggageService
from .meals import MealError, MealService
from .refund import RefundError, RefundService
from .service import RailService, ServiceError
from .store import StoreError

_TRAIN = re.compile(r"^/trains/([^/]+)(/.*)?$")


def make_handler(service: RailService, refunds: RefundService | None = None,
                 luggage: LuggageService | None = None,
                 meals: MealService | None = None):
    if refunds is None:
        refunds = RefundService(service.store.root, rail=service)
    if luggage is None:
        luggage = LuggageService(service.store.root, store=service.store)
    if meals is None:
        meals = MealService(service.store.root, store=service.store)

    class Handler(BaseHTTPRequestHandler):
        server_version = "RailGuard/1.0"

        def log_message(self, fmt, *args):
            pass

        # -- helpers ------------------------------------------------------
        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status, code, message, detail=None):
            self._send(status, {"ok": False,
                                "error": {"code": code, "message": message,
                                          "detail": detail}})

        def _refund_error(self, exc: RefundError):
            self._error(exc.status, exc.code, exc.message, exc.detail)

        def _luggage_error(self, exc: LuggageError):
            self._error(exc.status, exc.code, exc.message, exc.detail)

        def _meal_error(self, exc: MealError):
            self._error(exc.status, exc.code, exc.message, exc.detail)

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return None
            raw = self.rfile.read(length)
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise ServiceError("BAD_JSON", "request body is not JSON: %s" % exc)

        # -- refund routes ------------------------------------------------
        def _refund_get(self, parts):
            # ``parts`` is the path segments after "refunds".
            if not parts:
                return self._send(200, {"ok": True,
                                        "orders": refunds.list_orders()})
            if parts[0] != "orders":
                self._error(404, "NOT_FOUND", "no refund route for /refunds/...")
                return
            if len(parts) == 1:  # GET /refunds/orders
                return self._send(200, {"ok": True,
                                        "orders": refunds.list_orders()})
            order_id = unquote(parts[1])
            if len(parts) == 2:  # GET /refunds/orders/<id>
                return self._send(200, {"ok": True,
                                        "order": refunds.get_order(order_id)})
            rest = parts[2:]
            if len(rest) == 2 and rest[0] == "requests":
                ref_no = unquote(rest[1])
                return self._send(200, {"ok": True,
                                        "request": refunds.get_request(
                                            order_id, ref_no)})
            if len(rest) == 3 and rest[0] == "segments" and rest[2] == "evidence":
                seg_id = unquote(rest[1])
                return self._send(200, {"ok": True,
                                        "evidence": refunds.segment_evidence(
                                            order_id, seg_id)})
            self._error(404, "NOT_FOUND", "no refund route for /refunds/...")

        def _refund_post(self, parts, body):
            if not parts:
                self._error(404, "NOT_FOUND",
                            "use POST /refunds/orders to register an order")
                return
            if parts[0] != "orders":
                self._error(404, "NOT_FOUND", "no refund route for /refunds/...")
                return
            if len(parts) == 1:
                if not isinstance(body, dict):
                    raise RefundError("BAD_REQUEST", "expected an order object")
                view = refunds.register_order(body)
                return self._send(201, {"ok": True, "order": view})
            order_id = unquote(parts[1])
            rest = parts[2:]
            if len(rest) == 1 and rest[0] == "conclusions":
                result = refunds.add_conclusion(order_id, body or {})
                return self._send(200, result)
            if len(rest) == 1 and rest[0] == "requests":
                result = refunds.create_request(order_id, body or {})
                return self._send(200 if result.get("replayed") else 201, result)
            if len(rest) == 1 and rest[0] == "reconcile":
                result = refunds.reconcile_order(order_id)
                return self._send(200, result)
            self._error(404, "NOT_FOUND", "no refund route for /refunds/...")

        # -- luggage routes ------------------------------------------------
        def _luggage_get(self_h, parts, query):
            # ``parts`` are path segments after "luggage".
            if not parts:
                return self_h._error(404, "NOT_FOUND",
                                     "use a /luggage/<resource> route")
            resource = parts[0]
            if resource == "trains":
                return self_h._send(200, {"ok": True,
                                          "trains": luggage.list_trains()})
            if resource == "items":
                if len(parts) == 1:
                    station = query.get("station", [None])[0]
                    custody = query.get("custody", [None])[0]
                    return self_h._send(200, {"ok": True,
                        "items": luggage.list_items(station=station,
                                                    custody=custody)})
                tag = unquote(parts[1])
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                                              "item": luggage.get_item(tag)})
                if len(parts) == 3 and parts[2] == "history":
                    view = luggage.get_item(tag)
                    return self_h._send(200, {"ok": True, "tag": tag,
                                              "history": view["history"]})
            if resource == "stock":
                if len(parts) != 2:
                    return self_h._error(404, "NOT_FOUND",
                                         "use GET /luggage/stock/<station>")
                return self_h._send(200, {"ok": True, "station": parts[1],
                    "loose_stock": luggage.loose_stock(unquote(parts[1]))})
            if resource == "seals":
                if len(parts) == 1:
                    box_no = query.get("box_no", [None])[0]
                    status = query.get("status", [None])[0]
                    return self_h._send(200, {"ok": True,
                        "seals": luggage.list_seals(status=status,
                                                    box_no=box_no)})
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "seal": luggage.get_seal(unquote(parts[1]))})
            if resource == "dispatches":
                if len(parts) == 1:
                    status = query.get("status", [None])[0]
                    train_id = query.get("train_id", [None])[0]
                    return self_h._send(200, {"ok": True,
                        "dispatches": luggage.list_dispatches(
                            status=status, train_id=train_id)})
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "dispatch": luggage.get_dispatch(unquote(parts[1]))})
            if resource == "missing":
                if len(parts) == 1:
                    status = query.get("status", [None])[0]
                    tag = query.get("tag", [None])[0]
                    return self_h._send(200, {"ok": True,
                        "missing": luggage.list_missing(status=status,
                                                        tag=tag)})
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "missing": luggage.get_missing(unquote(parts[1]))})
            self_h._error(404, "NOT_FOUND",
                          "no luggage route for /luggage/%s" % "/".join(parts))

        def _luggage_post(self_h, parts, body):
            if not parts:
                return self_h._error(404, "NOT_FOUND",
                                     "use a /luggage/<resource> route")
            resource = parts[0]
            payload = body if isinstance(body, dict) else {}

            def created(result):
                # First acceptance of a create is 201; an idempotent replay of
                # the same op_id is 200, mirroring the refund API.
                return self_h._send(200 if result.get("replayed") else 201,
                                    {"ok": True, **result})

            if resource == "trains" and len(parts) == 1:
                return created(luggage.register_train(payload))
            if resource == "items":
                if len(parts) == 1:
                    return created(luggage.register_item(payload))
                tag = unquote(parts[1])
                if len(parts) == 3 and parts[2] == "deliver":
                    payload = dict(payload)
                    payload.setdefault("tag", tag)
                    return self_h._send(200, {"ok": True,
                        **luggage.deliver_item(payload)})
            if resource == "seals":
                if len(parts) == 1:
                    return created(luggage.create_seal(payload))
                seal_id = unquote(parts[1])
                payload = dict(payload)
                payload.setdefault("seal_id", seal_id)
                if len(parts) == 3 and parts[2] == "open":
                    return self_h._send(200, {"ok": True,
                        **luggage.open_seal(payload)})
                if len(parts) == 3 and parts[2] == "scan":
                    result = luggage.scan_tags(payload)
                    return self_h._send(200, {"ok": True, **result})
                if len(parts) == 3 and parts[2] == "close":
                    return self_h._send(200, {"ok": True,
                        **luggage.close_count(payload)})
            if resource == "dispatches" and len(parts) == 1:
                return created(luggage.dispatch_seal(payload))
            if len(parts) == 3 and parts[0] == "dispatches":
                dispatch_id = unquote(parts[1])
                payload = dict(payload)
                payload.setdefault("dispatch_id", dispatch_id)
                if parts[2] == "receive":
                    return self_h._send(200, {"ok": True,
                        **luggage.receive_seal(payload)})
            if resource == "missing":
                if len(parts) == 2 and parts[1] == "recover":
                    return self_h._send(200, {"ok": True,
                        **luggage.recover_item(payload)})
            self_h._error(404, "NOT_FOUND",
                          "no luggage route for /luggage/%s" % "/".join(parts))

        # -- meal routes ---------------------------------------------------
        def _meal_get(self_h, parts, query):
            # ``parts`` are path segments after "meals".
            if not parts:
                return self_h._error(404, "NOT_FOUND",
                                     "use a /meals/<resource> route")
            resource = parts[0]
            if resource == "trains":
                if len(parts) == 1:
                    return self_h._send(200, {"ok": True,
                                              "trains": meals.list_trains()})
                train_id = unquote(parts[1])
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                                             "train": meals.get_train(train_id)})
                if len(parts) == 3 and parts[2] == "orders":
                    status = query.get("status", [None])[0]
                    return self_h._send(200, {"ok": True, "train_id": train_id,
                        "orders": meals.list_orders(train_id=train_id,
                                                     status=status)})
                if len(parts) == 3 and parts[2] == "products":
                    return self_h._send(200, {"ok": True, "train_id": train_id,
                        "products": meals.list_products(train_id=train_id)})
                if len(parts) == 3 and parts[2] == "receipts":
                    lot_no = query.get("lot_no", [None])[0]
                    return self_h._send(200, {"ok": True, "train_id": train_id,
                        "receipts": meals.list_receipts(train_id=train_id,
                                                        lot_no=lot_no)})
            if resource == "orders":
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "order": meals.get_order(unquote(parts[1]))})
            if resource == "products":
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "product": meals.get_product(unquote(parts[1]))})
            if resource == "ingredients":
                if len(parts) == 1:
                    return self_h._send(200, {"ok": True,
                        "ingredients": meals.list_ingredients()})
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "ingredient": meals.get_ingredient(unquote(parts[1]))})
            if resource == "receipts":
                if len(parts) == 2:
                    return self_h._send(200, {"ok": True,
                        "receipt": meals.get_receipt(unquote(parts[1]))})
            if resource == "recalls":
                if len(parts) == 1:
                    return self_h._send(200, {"ok": True,
                        "recalls": meals.list_recalls()})
                if len(parts) == 2:
                    # Flatten the composite recall detail (record plus
                    # affected batches, receipts and notifiable orders).
                    return self_h._send(200, {"ok": True,
                        **meals.get_recall(unquote(parts[1]))})
            self_h._error(404, "NOT_FOUND",
                          "no meal route for /meals/%s" % "/".join(parts))

        def _meal_post(self_h, parts, body):
            if not parts:
                return self_h._error(404, "NOT_FOUND",
                                     "use a /meals/<resource> route")
            resource = parts[0]
            payload = body if isinstance(body, dict) else {}

            def created(result):
                # First acceptance is 201; an idempotent replay of the same
                # request_id is 200.
                return self_h._send(200 if result.get("replayed") else 201,
                                    {"ok": True, **result})

            if resource == "trains":
                if len(parts) == 1:
                    return created(meals.register_train(payload))
                train_id = unquote(parts[1])
                payload = dict(payload)
                payload.setdefault("train_id", train_id)
                if len(parts) == 3 and parts[2] == "serving":
                    return self_h._send(200, {"ok": True,
                        **meals.set_serving_station(payload)})
            if resource == "ingredients" and len(parts) == 1:
                return created(meals.register_ingredient(payload))
            if resource == "products":
                if len(parts) == 1:
                    return created(meals.register_product(payload))
                batch_no = unquote(parts[1])
                payload = dict(payload)
                payload.setdefault("batch_no", batch_no)
                if len(parts) == 3 and parts[2] == "restock":
                    return self_h._send(200, {"ok": True,
                        **meals.restock_product(payload)})
            if resource == "orders":
                if len(parts) == 1:
                    return created(meals.create_order(payload))
                order_id = unquote(parts[1])
                payload = dict(payload)
                payload.setdefault("order_id", order_id)
                if len(parts) == 3 and parts[2] == "cancel":
                    return self_h._send(200, {"ok": True,
                        **meals.cancel_order(payload)})
                if len(parts) == 3 and parts[2] == "handover":
                    result = meals.handover(payload)
                    return self_h._send(
                        200 if result.get("replayed") else 201,
                        {"ok": True, **result})
            if resource == "recalls" and len(parts) == 1:
                return created(meals.recall_ingredient(payload))
            self_h._error(404, "NOT_FOUND",
                          "no meal route for /meals/%s" % "/".join(parts))

        # -- routes -------------------------------------------------------
        def do_GET(self):
            raw_path, _, raw_query = self.path.partition("?")
            path = raw_path.rstrip("/") or "/"
            query = parse_qs(raw_query, keep_blank_values=True)
            try:
                if path == "/health":
                    return self._send(200, {"ok": True, "service": "railguard"})
                if path == "/trains":
                    return self._send(200, {"ok": True,
                                            "trains": service.list_docs()})
                if path.startswith("/refunds"):
                    parts = [p for p in path.split("/") if p]
                    # parts[0] == "refunds"
                    return self._refund_get(parts[1:])
                if path.startswith("/luggage"):
                    parts = [p for p in path.split("/") if p]
                    # parts[0] == "luggage"
                    return self._luggage_get(parts[1:], query)
                if path.startswith("/meals"):
                    parts = [p for p in path.split("/") if p]
                    # parts[0] == "meals"
                    return self._meal_get(parts[1:], query)
                m = _TRAIN.match(path)
                if m:
                    doc_id, rest = m.group(1), (m.group(2) or "")
                    if rest == "" or rest == "/":
                        return self._send(200, {"ok": True,
                                                "train": service.snapshot(doc_id)})
                    if rest == "/doc":
                        return self._send(200, {"ok": True,
                                                "doc": service.get_doc(doc_id)})
                    if rest == "/plan":
                        return self._send(200, {"ok": True,
                                                "plan": service.plan(doc_id)})
                    if rest == "/plan/history":
                        return self._send(200, {"ok": True,
                                                "history": service.history(doc_id)})
                    if rest == "/events":
                        return self._send(200, {"ok": True,
                                                "events": service.events(doc_id)})
                self._error(404, "NOT_FOUND", "no route for %s" % path)
            except LuggageError as exc:
                self._luggage_error(exc)
            except MealError as exc:
                self._meal_error(exc)
            except RefundError as exc:
                self._refund_error(exc)
            except ServiceError as exc:
                status = {"NOT_FOUND": 404, "DOC_EXISTS": 409}.get(exc.code, 400)
                self._error(status, exc.code, exc.message, exc.detail)
            except StoreError as exc:
                self._error(500, "STORE_ERROR", str(exc))
            except Exception as exc:  # pragma: no cover - defensive
                self._error(500, "INTERNAL", "%s: %s" % (type(exc).__name__, exc))

        def do_POST(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                body = self._body()
                if path == "/trains":
                    if not isinstance(body, dict):
                        raise ServiceError("BAD_JSON", "expected a document object")
                    snap = service.create(body)
                    return self._send(201, {"ok": True, "train": snap})
                if path.startswith("/refunds"):
                    parts = [p for p in path.split("/") if p]
                    return self._refund_post(parts[1:], body)
                if path.startswith("/luggage"):
                    parts = [p for p in path.split("/") if p]
                    return self._luggage_post(parts[1:], body)
                if path.startswith("/meals"):
                    parts = [p for p in path.split("/") if p]
                    return self._meal_post(parts[1:], body)
                m = _TRAIN.match(path)
                if not m:
                    self._error(404, "NOT_FOUND", "no route for %s" % path)
                    return
                doc_id, rest = m.group(1), (m.group(2) or "")
                if rest == "/events":
                    if isinstance(body, dict) and "events" in body:
                        events = body["events"]
                        atomic = bool(body.get("atomic", False))
                    else:
                        events = body
                        atomic = False
                    if not isinstance(events, list):
                        events = [events]
                    result = service.submit(doc_id, events, atomic=atomic)
                    return self._send(200, {"ok": True, **result})
                if rest == "/replan":
                    return self._send(200, {"ok": True,
                                            "train": service.replan(doc_id)})
                self._error(404, "NOT_FOUND", "no route for %s" % path)
            except LuggageError as exc:
                self._luggage_error(exc)
            except MealError as exc:
                self._meal_error(exc)
            except RefundError as exc:
                self._refund_error(exc)
            except ServiceError as exc:
                status = {"NOT_FOUND": 404}.get(exc.code, 400)
                self._error(status, exc.code, exc.message, exc.detail)
            except StoreError as exc:
                self._error(500, "STORE_ERROR", str(exc))
            except Exception as exc:  # pragma: no cover - defensive
                self._error(500, "INTERNAL", "%s: %s" % (type(exc).__name__, exc))

    return Handler


def make_server(host, port, root, refund_terminal_url=None):
    service = RailService(root)
    refunds = RefundService(root, terminal_url=refund_terminal_url, rail=service)
    luggage = LuggageService(root, store=service.store)
    meals = MealService(root, store=service.store)
    httpd = ThreadingHTTPServer((host, port),
                                make_handler(service, refunds, luggage, meals))
    httpd.service = service
    httpd.refunds = refunds
    httpd.luggage = luggage
    httpd.meals = meals
    return httpd
