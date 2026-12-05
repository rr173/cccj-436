"""Command line entry point: run the HTTP service or drive it locally."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .http_api import make_server
from .service import RailService, ServiceError


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="railguard")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="run the HTTP JSON service")
    serve.add_argument("--root", required=True, help="state directory")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--refund-terminal-url", default=None,
                       help="base URL of the independent refund terminal "
                            "(default: $RAILGUARD_REFUND_TERMINAL_URL or "
                            "http://127.0.0.1:8766)")

    create = sub.add_parser("create", help="create a train from a JSON doc")
    create.add_argument("--root", required=True)
    create.add_argument("--doc", required=True)
    create.add_argument("--budget", type=float, default=5.0)

    event = sub.add_parser("event", help="submit events (JSON file or inline)")
    event.add_argument("--root", required=True)
    event.add_argument("--doc-id", required=True)
    event.add_argument("--events", required=True,
                       help="path to JSON (list or object) or inline JSON")
    event.add_argument("--budget", type=float, default=5.0)

    show = sub.add_parser("plan", help="print the latest plan")
    show.add_argument("--root", required=True)
    show.add_argument("--doc-id", required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "serve":
            httpd = make_server(args.host, args.port, args.root,
                                 refund_terminal_url=args.refund_terminal_url)
            print("railguard listening on http://%s:%d" % (args.host, args.port),
                  flush=True)
            if httpd.refunds.client.base_url:
                print("refund terminal target: %s"
                      % httpd.refunds.client.base_url, flush=True)
            httpd.serve_forever()
            return 0
        svc = RailService(args.root, budget=getattr(args, "budget", 5.0))
        if args.cmd == "create":
            _print(svc.create(_load(args.doc)))
            return 0
        if args.cmd == "event":
            raw = args.events
            if os.path.isfile(raw):
                payload = _load(raw)
            else:
                payload = json.loads(raw)
            events = payload.get("events", payload) if isinstance(payload, dict) \
                else payload
            if isinstance(events, dict):
                events = [events]
            _print(svc.submit(args.doc_id, events))
            return 0
        if args.cmd == "plan":
            _print(svc.plan(args.doc_id))
            return 0
    except ServiceError as exc:
        _print({"ok": False, "error": exc.as_dict()})
        return 2
    except FileNotFoundError as exc:
        _print({"ok": False, "error": {"code": "FILE_NOT_FOUND",
                                       "message": str(exc)}})
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
