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

Every response is JSON.  Errors use ``{"ok":false,"error":{...}}`` with a
stable machine-readable ``code``.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .service import RailService, ServiceError
from .store import StoreError

_TRAIN = re.compile(r"^/trains/([^/]+)(/.*)?$")


def make_handler(service: RailService):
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

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return None
            raw = self.rfile.read(length)
            try:
                return json.loads(raw)
            except ValueError as exc:
                raise ServiceError("BAD_JSON", "request body is not JSON: %s" % exc)

        # -- routes -------------------------------------------------------
        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                if path == "/health":
                    return self._send(200, {"ok": True, "service": "railguard"})
                if path == "/trains":
                    return self._send(200, {"ok": True,
                                            "trains": service.list_docs()})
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
            except ServiceError as exc:
                status = {"NOT_FOUND": 404}.get(exc.code, 400)
                self._error(status, exc.code, exc.message, exc.detail)
            except StoreError as exc:
                self._error(500, "STORE_ERROR", str(exc))
            except Exception as exc:  # pragma: no cover - defensive
                self._error(500, "INTERNAL", "%s: %s" % (type(exc).__name__, exc))

    return Handler


def make_server(host, port, root):
    service = RailService(root)
    httpd = ThreadingHTTPServer((host, port), make_handler(service))
    httpd.service = service
    return httpd
