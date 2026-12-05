"""Independent local refund terminal (simulated payout side).

This is a *separate* HTTP service from RailGuard (``python3 -m
railguard.refund_terminal serve``).  It simulates the out-pay side of the
refund flow and is deliberately dumb about ticket orders: it only knows
payment instructions.

Operations
----------
``POST /instructions``              accept (register) an instruction
                                    ``{instruction_id, amount, memo?}``
``POST /instructions/<id>/pay``     simulate payout
``POST /instructions/<id>/cancel``  simulate cancellation (may arrive first)
``GET  /instructions/<id>``         verify the result by instruction number
``GET  /instructions``              list every instruction
``GET  /health``                    liveness

Terminal-state rule
-------------------
An instruction has exactly one terminal state, ``paid`` or ``cancelled``;
whichever of pay/cancel is completed first wins, and the other terminal
operation is refused with ``409 TERMINAL_FINAL``.  A cancel may arrive
*before* the original instruction: the terminal keeps a cancel tombstone and
the late ``POST /instructions`` is registered already ``cancelled``, so a
late pay can never move money.

State is persisted atomically under ``--root`` and survives an independent
restart of this process.  Stdlib only, Python 3.8+.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

# Instruction lifecycle.  ``cancel_pending`` is the tombstone for a cancel
# that reached the terminal before the instruction itself.
ACCEPTED = "accepted"
PAID = "paid"
CANCELLED = "cancelled"
CANCEL_PENDING = "cancel_pending"
TERMINAL_STATES = {PAID, CANCELLED}


class TerminalError(Exception):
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


def _checksum(payload):
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def is_positive_int(x):
    return isinstance(x, int) and not isinstance(x, bool) and x > 0


class TerminalLedger:
    """Persistent instruction store with an in-process lock."""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.path = os.path.join(self.root, "terminal-state.json")
        self._lock = threading.RLock()
        self.state = {"version": 1, "instructions": {}}
        self._load()

    # -- persistence ------------------------------------------------------
    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                snapshot = json.load(fh)
        except (OSError, ValueError):
            # A corrupt/partial file must not silently lose the terminal's
            # truth; but the temp+replace writer makes this essentially
            # impossible.  Start empty only for a genuinely unreadable file
            # after renaming it aside for inspection.
            raise
        if snapshot.get("checksum") != _checksum(snapshot.get("body")):
            raise TerminalError("STORE_CORRUPT",
                                "terminal state checksum mismatch", 500)
        body = snapshot.get("body") or {}
        if not isinstance(body.get("instructions"), dict):
            raise TerminalError("STORE_CORRUPT", "terminal state shape invalid",
                                500)
        self.state = body

    def _save(self):
        snapshot = {"version": 1, "written_at": time.time(),
                    "checksum": _checksum(self.state), "body": self.state}
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".terminal-",
                                    suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # -- operations -------------------------------------------------------
    def _record(self, iid):
        return self.state["instructions"].get(iid)

    def accept(self, iid, amount, memo=""):
        """Register (idempotently) an instruction.

        Returns ``(record, created)``.  If a cancel tombstone exists the
        arriving instruction is immediately terminal-cancelled.
        """
        if not isinstance(iid, str) or not iid.strip():
            raise TerminalError("BAD_INSTRUCTION_ID",
                                "instruction_id must be a non-empty string")
        iid = iid.strip()
        if not is_positive_int(amount):
            raise TerminalError("BAD_AMOUNT",
                                "amount must be a positive integer of fen")
        with self._lock:
            now = time.time()
            rec = self._record(iid)
            if rec is not None:
                if rec.get("amount") is not None and rec["amount"] != amount:
                    raise TerminalError(
                        "INSTRUCTION_AMOUNT_MISMATCH",
                        "instruction %r already registered with amount %d; "
                        "cannot accept %d" % (iid, rec["amount"], amount),
                        409,
                        {"instruction_id": iid, "existing_amount": rec["amount"],
                         "submitted_amount": amount})
                rec["last_seen_at"] = now
                rec["history"].append({"at": now, "op": "accept_replay",
                                       "ok": True})
                self._save()
                return copy.deepcopy(rec), False
            if rec is None and iid in self.state.get("cancel_tombstones", {}):
                # Cancel arrived first and was recorded as a tombstone.
                tomb = self.state["cancel_tombstones"][iid]
                rec = {
                    "instruction_id": iid,
                    "amount": amount,
                    "memo": memo or "",
                    "status": CANCELLED,
                    "created_at": now,
                    "updated_at": now,
                    "decided_by": "cancel",
                    "decided_at": tomb.get("requested_at", now),
                    "cancel_requested_at": tomb.get("requested_at", now),
                    "cancel_reason": tomb.get("reason", ""),
                    "cancel_before_arrival": True,
                    "history": [
                        {"at": tomb.get("requested_at", now), "op": "cancel",
                         "ok": True, "detail": "cancel before instruction"},
                        {"at": now, "op": "accept", "ok": True,
                         "detail": "late instruction registered; cancel wins"},
                    ],
                }
                self.state["instructions"][iid] = rec
                self.state["cancel_tombstones"].pop(iid, None)
                self._save()
                return copy.deepcopy(rec), True
            rec = {
                "instruction_id": iid,
                "amount": amount,
                "memo": memo or "",
                "status": ACCEPTED,
                "created_at": now,
                "updated_at": now,
                "decided_by": None,
                "decided_at": None,
                "cancel_requested_at": None,
                "cancel_reason": "",
                "cancel_before_arrival": False,
                "history": [{"at": now, "op": "accept", "ok": True}],
            }
            self.state["instructions"][iid] = rec
            self._save()
            return copy.deepcopy(rec), True

    def pay(self, iid, note=""):
        with self._lock:
            rec = self._record(iid)
            now = time.time()
            if rec is None:
                raise TerminalError("INSTRUCTION_NOT_FOUND",
                                   "no instruction %r; accept it first" % iid,
                                   404, {"instruction_id": iid})
            status = rec["status"]
            if status == PAID:
                rec["history"].append({"at": now, "op": "pay_replay", "ok": True})
                self._save()
                return copy.deepcopy(rec)
            if status in (CANCELLED, CANCEL_PENDING):
                raise TerminalError(
                    "TERMINAL_FINAL",
                    "instruction %r is already %s; payout refused"
                    % (iid, status), 409,
                    {"instruction_id": iid, "current_state": status})
            rec["status"] = PAID
            rec["decided_by"] = "pay"
            rec["decided_at"] = now
            rec["updated_at"] = now
            rec["history"].append({"at": now, "op": "pay", "ok": True,
                                   "note": note or ""})
            self._save()
            return copy.deepcopy(rec)

    def cancel(self, iid, reason=""):
        """Cancel an instruction; create a tombstone if it is unknown."""
        if not isinstance(iid, str) or not iid.strip():
            raise TerminalError("BAD_INSTRUCTION_ID",
                                "instruction_id must be a non-empty string")
        iid = iid.strip()
        with self._lock:
            now = time.time()
            rec = self._record(iid)
            if rec is None:
                tombstones = self.state.setdefault("cancel_tombstones", {})
                if iid in tombstones:
                    tom = tombstones[iid]
                    tom["history"].append({"at": now, "op": "cancel_replay",
                                           "ok": True})
                    self._save()
                    return {"instruction_id": iid, "status": CANCEL_PENDING,
                            "amount": None, "cancel_before_arrival": True,
                            "decided_by": "cancel", "decided_at":
                            tom.get("requested_at", now)}
                tom = {"requested_at": now, "reason": reason or "",
                       "history": [{"at": now, "op": "cancel", "ok": True,
                                    "detail": "cancel before instruction"}]}
                tombstones[iid] = tom
                self._save()
                return {"instruction_id": iid, "status": CANCEL_PENDING,
                        "amount": None, "cancel_before_arrival": True,
                        "decided_by": "cancel", "decided_at": now}
            status = rec["status"]
            if status == CANCELLED:
                rec["history"].append({"at": now, "op": "cancel_replay",
                                       "ok": True})
                self._save()
                return copy.deepcopy(rec)
            if status == PAID:
                raise TerminalError(
                    "TERMINAL_FINAL",
                    "instruction %r was already paid; cancel refused" % iid,
                    409, {"instruction_id": iid, "current_state": PAID})
            rec["status"] = CANCELLED
            rec["decided_by"] = "cancel"
            rec["decided_at"] = now
            rec["cancel_requested_at"] = rec.get("cancel_requested_at") or now
            rec["cancel_reason"] = reason or rec.get("cancel_reason", "")
            rec["updated_at"] = now
            rec["history"].append({"at": now, "op": "cancel", "ok": True,
                                   "reason": reason or ""})
            self._save()
            return copy.deepcopy(rec)

    def get(self, iid):
        with self._lock:
            rec = self._record(iid)
            if rec is not None:
                return copy.deepcopy(rec)
            tom = self.state.get("cancel_tombstones", {}).get(iid)
            if tom is not None:
                return {"instruction_id": iid, "amount": None,
                        "status": CANCEL_PENDING,
                        "cancel_before_arrival": True,
                        "decided_by": "cancel",
                        "decided_at": tom.get("requested_at")}
            raise TerminalError("INSTRUCTION_NOT_FOUND",
                                "no instruction %r" % iid, 404,
                                {"instruction_id": iid})

    def list(self):
        with self._lock:
            return copy.deepcopy(list(self.state["instructions"].values()))


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

def make_terminal_handler(ledger: TerminalLedger):
    class TerminalHandler(BaseHTTPRequestHandler):
        server_version = "RefundTerminal/1.0"

        def log_message(self, fmt, *args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, exc):
            self._send(exc.status,
                       {"ok": False, "error": exc.as_dict()})

        def _body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise TerminalError("BAD_JSON",
                                    "request body is not JSON: %s" % exc)
            if not isinstance(data, dict):
                raise TerminalError("BAD_REQUEST", "body must be a JSON object")
            return data

        def _iid(self, path):
            parts = [p for p in path.split("?", 1)[0].split("/") if p]
            if len(parts) >= 2 and parts[0] == "instructions":
                return unquote(parts[1])
            return None

        def do_GET(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                if path == "/health":
                    return self._send(200, {"ok": True,
                                            "service": "refund-terminal",
                                            "instructions": len(
                                                ledger.state["instructions"])})
                if path == "/instructions":
                    return self._send(200, {"ok": True,
                                            "instructions": ledger.list()})
                if path.startswith("/instructions/"):
                    iid = self._iid(path)
                    return self._send(200, {"ok": True,
                                            "instruction": ledger.get(iid)})
                self._send(404, {"ok": False, "error": {
                    "code": "NOT_FOUND", "message": "no route for %s" % path}})
            except TerminalError as exc:
                self._error(exc)
            except Exception as exc:  # pragma: no cover
                self._send(500, {"ok": False, "error": {
                    "code": "INTERNAL",
                    "message": "%s: %s" % (type(exc).__name__, exc)}})

        def do_POST(self):
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            try:
                body = self._body()
                if path == "/instructions":
                    rec, created = ledger.accept(
                        body.get("instruction_id"), body.get("amount"),
                        body.get("memo", ""))
                    return self._send(201 if created else 200,
                                      {"ok": True, "instruction": rec})
                if path.startswith("/instructions/"):
                    iid = self._iid(path)
                    if path.endswith("/pay"):
                        rec = ledger.pay(iid, body.get("note", ""))
                        return self._send(200, {"ok": True,
                                                "instruction": rec})
                    if path.endswith("/cancel"):
                        rec = ledger.cancel(iid, body.get("reason", ""))
                        return self._send(200, {"ok": True,
                                                "instruction": rec})
                self._send(404, {"ok": False, "error": {
                    "code": "NOT_FOUND", "message": "no route for %s" % path}})
            except TerminalError as exc:
                self._error(exc)
            except Exception as exc:  # pragma: no cover
                self._send(500, {"ok": False, "error": {
                    "code": "INTERNAL",
                    "message": "%s: %s" % (type(exc).__name__, exc)}})

    return TerminalHandler


def make_terminal_server(host, port, root):
    ledger = TerminalLedger(root)
    httpd = ThreadingHTTPServer((host, port), make_terminal_handler(ledger))
    httpd.terminal_ledger = ledger
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(prog="railguard.refund_terminal")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the simulated refund terminal")
    serve.add_argument("--root", required=True, help="terminal state directory")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8766)
    args = parser.parse_args(argv)
    if args.cmd == "serve":
        httpd = make_terminal_server(args.host, args.port, args.root)
        print("refund-terminal listening on http://%s:%d (state: %s)"
              % (args.host, args.port, os.path.abspath(args.root)), flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
