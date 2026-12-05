#!/usr/bin/env python3
"""Reproducible end-to-end walkthrough for the RailGuard refund feature.

This script starts TWO independent local processes from this repository:

  1. the existing RailGuard HTTP service (``railguard.cli serve``) with the
     new ``/refunds/*`` ledger API;
  2. the independent refund terminal (``railguard.refund_terminal serve``)
     that simulates accept / payout / cancel / query and persists its own
     state, so it can be restarted on its own.

It then drives the full story from the task:

  * register a paid order (segment 实收 + ordered payment flows, totals agree);
  * record versioned fulfillment conclusions (待核 -> 未履行);
  * submit order-local refund numbers; allocation spans payment flows in
    payment order; same number + same content replays, changed content is
    refused;
  * Scenario A (出款终态): the terminal actually pays first, the result reply
    is treated as lost, RailGuard is restarted, the late supplementary ride
    report arrives and corrects the segment to *connection fulfilled*;
    reconciliation books the payout as 已退 and flags the amount that should
    not have been refunded for finance review (no clawback);
  * Scenario B (撤销终态): a correction drives cancel; the terminal's cancel
    wins and the quota is released and reusable (a later correction back to
    未履行 allows a new request); a second lost-cancel case survives a
    RailGuard restart and is cleared by reconcile;
  * the terminal's cancel-before-instruction tombstone rule;
  * a concurrent burst that cannot over-refund.

Nothing here touches a real payment channel.  Every run uses a fresh work
directory (pass ``--workdir`` to keep/reuse one) and stops both processes at
the end unless ``--keep`` is given.

Run::

    python3 scripts/refund_demo.py
    python3 scripts/refund_demo.py --workdir ./demo-run --keep
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Small HTTP helper
# ---------------------------------------------------------------------------

class Http:
    def __init__(self, base, timeout=15):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def call(self, method, path, body=None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = {"error": {"code": "BAD_RESPONSE",
                                     "message": raw[:200]}}
            return exc.code, payload
        except (urllib.error.URLError, OSError) as exc:
            raise DemoError("HTTP %s %s failed: %s" % (method, path, exc))

    def get(self, path):
        return self.call("GET", path)

    def post(self, path, body=None):
        return self.call("POST", path, body)

    def expect_error(self, method, path, body, code):
        status, payload = self.call(method, path, body)
        err = payload.get("error") or {}
        if status < 400 or err.get("code") != code:
            raise DemoError("expected error %s (HTTP 4xx) on %s %s, got "
                           "HTTP %s %s" % (code, method, path, status,
                                            json.dumps(payload, ensure_ascii=False)[:400]))
        return err


class DemoError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Process supervision
# ---------------------------------------------------------------------------

def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Proc:
    def __init__(self, name, module, root, port, log_path, extra=None):
        self.name = name
        self.module = module
        self.root = root
        self.port = port
        self.log_path = log_path
        self.extra = extra or []
        self.log_fh = open(log_path, "ab", buffering=0)
        self.proc = None

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.port

    def start(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        cmd = [sys.executable, "-m", self.module, "serve",
               "--root", self.root, "--host", "127.0.0.1",
               "--port", str(self.port)] + self.extra
        self.proc = subprocess.Popen(
            cmd, cwd=REPO_ROOT, env=env, stdout=self.log_fh,
            stderr=subprocess.STDOUT)

    def wait_health(self, http, timeout=25):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise DemoError("%s exited early (code %s); see %s"
                                % (self.name, self.proc.returncode,
                                   self.log_path))
            try:
                status, payload = http.get("/health")
                if status == 200 and payload.get("ok"):
                    return
            except DemoError as exc:
                last = exc
            time.sleep(0.2)
        raise DemoError("%s did not become healthy at %s (last: %s; log: %s)"
                        % (self.name, self.base, last, self.log_path))

    def restart(self, http):
        self.stop()
        time.sleep(0.3)
        self.start()
        self.wait_health(http)

    def stop(self):
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=8)
        self.proc = None

    def close_log(self):
        try:
            self.log_fh.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Reporting / output
# ---------------------------------------------------------------------------

class Report:
    def __init__(self):
        self.checks = []
        self.failures = []
        self.color = bool(getattr(sys.stdout, "isatty", lambda: False)())
        self._green = "\033[32m" if self.color else ""
        self._red = "\033[31m" if self.color else ""
        self._reset = "\033[0m" if self.color else ""

    def check(self, name, cond, detail=""):
        self.checks.append((name, bool(cond), detail))
        if cond:
            print("    %s✓%s %s" % (self._green, self._reset, name))
        else:
            self.failures.append(name)
            print("    %s✗ %s%s  %s" % (self._red, name, self._reset, detail))

    def section(self, title):
        print("\n" + "=" * 78)
        print("  " + title)
        print("=" * 78)

    def sub(self, title):
        print("\n-- %s" % title)


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# Demo data
# ---------------------------------------------------------------------------

DEMO_DOC = {
    "doc_id": "demo-line",
    "label": "Demo Line (refund walkthrough)",
    "stops": [
        {"seq": 1, "name": "Beicheng", "name_zh": "北城",
         "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3], [2, 1], [2, 2]],
                        "wheelchair": {}}},
        {"seq": 2, "name": "Qinghe", "name_zh": "清河",
         "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3], [2, 1], [2, 2]],
                        "wheelchair": {}}},
        {"seq": 3, "name": "Nanshan", "name_zh": "南山",
         "seat_graph": {"seat_set": [[1, 1], [1, 2], [1, 3], [2, 1], [2, 2]],
                        "wheelchair": {}}},
        {"seq": 4, "name": "Haigang", "name_zh": "海港",
         "seat_graph": {"seat_set": [[1, 1]], "wheelchair": {}}},
    ],
    "passengers": [
        {"pid": "zhang", "origin": 1, "dest": 3, "group": "solo-z"},
        {"pid": "li", "origin": 2, "dest": 4, "group": "solo-l"},
        {"pid": "zhao", "origin": 3, "dest": 4, "group": "solo-zhao"},
        {"pid": "wang", "origin": 1, "dest": 2, "group": "solo-w"},
    ],
    "current_stop": 1,
    "connection": {"train": "B-DEMO", "note": "demo connection"},
}

ORDER_PAID = {
    "order_id": "ORD-PAID",
    "label": "Scenario A — payout completed before the late ride report",
    "staff": "clerk-wang",
    "segments": [
        {"pid": "zhang", "passenger_name": "张(zhang)",
         "train_id": "demo-line", "origin": 1, "dest": 3, "amount": 800},
    ],
    "payments": [
        {"payment_id": "P1", "amount": 500, "method": "wechat",
         "memo": "original payment #1 (oldest)"},
        {"payment_id": "P2", "amount": 300, "method": "alipay",
         "memo": "original payment #2"},
    ],
}

ORDER_CANCEL = {
    "order_id": "ORD-CANCEL",
    "label": "Scenario B — cancel wins, quota released and reused",
    "staff": "clerk-wang",
    "segments": [
        {"pid": "li", "passenger_name": "李(li)",
         "train_id": "demo-line", "origin": 2, "dest": 4, "amount": 600},
        {"pid": "zhao", "passenger_name": "赵(zhao)",
         "train_id": "demo-line", "origin": 3, "dest": 4, "amount": 100},
        {"pid": "wang", "passenger_name": "王(wang)",
         "train_id": "demo-line", "origin": 1, "dest": 2, "amount": 300},
    ],
    "payments": [
        {"payment_id": "Q1", "amount": 200, "method": "wechat"},
        {"payment_id": "Q2", "amount": 400, "method": "bank-card"},
        {"payment_id": "Q3", "amount": 100, "method": "alipay"},
        {"payment_id": "Q4", "amount": 300, "method": "wechat"},
    ],
}

ORDER_RACE = {
    "order_id": "ORD-RACE",
    "label": "Concurrency guard",
    "staff": "clerk-wang",
    "segments": [
        {"pid": "zhang", "passenger_name": "张(zhang)",
         "train_id": "demo-line", "origin": 1, "dest": 2, "amount": 500},
    ],
    "payments": [{"payment_id": "R1", "amount": 500, "method": "wechat"}],
}


def seg_view(order, sid):
    for s in order["segments"]:
        if s["segment_id"] == sid:
            return s
    raise DemoError("segment %s missing" % sid)


def instruction_ids(request_resp):
    return list(request_resp["request"]["instruction_ids"])


# ---------------------------------------------------------------------------
# Main scenario
# ---------------------------------------------------------------------------

def run(workdir, keep):
    rep = Report()
    os.makedirs(workdir, exist_ok=True)
    rg_root = os.path.join(workdir, "railguard-root")
    term_root = os.path.join(workdir, "refund-terminal-root")
    for d in (rg_root, term_root):
        if os.path.isdir(d):
            shutil.rmtree(d)
    os.makedirs(rg_root, exist_ok=True)
    os.makedirs(term_root, exist_ok=True)

    rg_port, tt_port = free_port(), free_port()
    rg_log = os.path.join(workdir, "railguard.log")
    tt_log = os.path.join(workdir, "refund-terminal.log")

    terminal = Proc("refund-terminal", "railguard.refund_terminal",
                    term_root, tt_port, tt_log)
    rail = Proc("railguard", "railguard.cli", rg_root, rg_port, rg_log,
                extra=["--refund-terminal-url",
                       "http://127.0.0.1:%d" % tt_port])
    procs = [terminal, rail]
    rg = Http("http://127.0.0.1:%d" % rg_port)
    tt = Http("http://127.0.0.1:%d" % tt_port)

    summary = {"workdir": workdir, "railguard_url": rg.base,
               "terminal_url": tt.base, "checks": [], "totals": {}}
    try:
        print("RailGuard refund walkthrough")
        print("  workdir : %s" % workdir)
        print("  railguard : %s (log %s)" % (rg.base, rg_log))
        print("  terminal  : %s (log %s)" % (tt.base, tt_log))

        terminal.start()
        terminal.wait_health(tt)
        rail.start()
        rail.wait_health(rg)
        rep.check("both services healthy", True)

        # ---- 0. train document so seat plans/vouchers can be consulted ----
        rep.section("0. 建立车次档案（座位计划/候补凭证可供核对）")
        status, out = rg.post("/trains", DEMO_DOC)
        rep.check("POST /trains demo-line -> 201", status == 201,
                  "HTTP %s %s" % (status, json.dumps(out)[:300]))

        # ---- 1. register paid orders -------------------------------------
        rep.section("1. 登记已付订单：站间实收 + 按支付先后的流水")
        for payload in (ORDER_PAID, ORDER_CANCEL, ORDER_RACE):
            status, out = rg.post("/refunds/orders", payload)
            rep.check("register %s -> 201" % payload["order_id"],
                      status == 201, "HTTP %s %s"
                      % (status, json.dumps(out, ensure_ascii=False)[:300]))
            if status != 201:
                raise DemoError("order registration failed for %s"
                                % payload["order_id"])

        paid_order = rg.get("/refunds/orders/ORD-PAID")[1]["order"]
        cancel_order = rg.get("/refunds/orders/ORD-CANCEL")[1]["order"]
        race_order = rg.get("/refunds/orders/ORD-RACE")[1]["order"]
        rep.check("ORD-PAID 两边合计均为 800 分",
                  paid_order["totals"]["segment_amount"] == 800
                  and paid_order["totals"]["payment_amount"] == 800)
        rep.check("ORD-CANCEL 两边合计均为 1000 分",
                  cancel_order["totals"]["segment_amount"] == 1000
                  and cancel_order["totals"]["payment_amount"] == 1000)
        rep.check("付款流水按原顺序编号 P1<P2 / Q1..Q4",
                  [p["payment_id"] for p in paid_order["payments"]] == ["P1", "P2"]
                  and [p["payment_id"] for p in cancel_order["payments"]]
                  == ["Q1", "Q2", "Q3", "Q4"])

        # evidence cross-check is advisory and live against the train plan
        status, ev = rg.get(
            "/refunds/orders/ORD-PAID/segments/S1/evidence")
        hints = ev.get("evidence", {}).get("hints", {})
        rep.check("核对接口返回车次座位计划线索（仅作依据，不自动定论）",
                  status == 200 and ev["evidence"].get("train_known")
                  and len(hints.get("planned_seats", [])) >= 1,
                  json.dumps(hints, ensure_ascii=False)[:300])

        # amount mismatch / duplicate guards (quick negative checks)
        bad = json.loads(json.dumps(ORDER_PAID))
        bad["order_id"] = "ORD-BAD"
        bad["payments"][0]["amount"] = 499  # 500+300 != 800
        err = rg.expect_error("POST", "/refunds/orders", bad,
                              "AMOUNT_MISMATCH")
        rep.check("金额两边不一致被拒绝 AMOUNT_MISMATCH", True,
                  json.dumps(err.get("detail"), ensure_ascii=False))

        # ---- 2. conclusions ---------------------------------------------
        rep.section("2. 逐段登记履行结论（版本化，保留各次依据）")
        c = rg.post("/refunds/orders/ORD-PAID/conclusions", {
            "segment": "S1", "status": "not_fulfilled",
            "basis": "行程结束后票务员核实：zhang 未乘 demo-line 1->3，"
                     "当时无可用接续记录", "base_version": 0,
            "staff": "clerk-wang"})[1]
        rep.check("ORD-PAID/S1 首次结论 v1=未履行",
                  c["conclusion"]["version"] == 1
                  and c["conclusion"]["status"] == "not_fulfilled")

        for sid, who in (("S1", "li 2->4"), ("S2", "zhao 3->4"),
                         ("S3", "wang 1->2")):
            out = rg.post("/refunds/orders/ORD-CANCEL/conclusions", {
                "segment": sid, "status": "not_fulfilled",
                "basis": "核实未履行：%s 区间无原车乘降、无已用候补凭证" % who,
                "base_version": 0, "staff": "clerk-wang"})[1]
            rep.check("ORD-CANCEL/%s 结论 v1=未履行" % sid,
                      out["conclusion"]["version"] == 1)

        out = rg.post("/refunds/orders/ORD-RACE/conclusions", {
            "segment": "S1", "status": "not_fulfilled",
            "basis": "race segment verified unfulfilled",
            "base_version": 0})[1]
        rep.check("ORD-RACE/S1 结论 v1", out["conclusion"]["version"] == 1)

        # stale base version must be refused
        err = rg.expect_error(
            "POST", "/refunds/orders/ORD-PAID/conclusions",
            {"segment": "S1", "status": "not_fulfilled",
             "basis": "stale write", "base_version": 0},
            "CONCLUSION_VERSION_STALE")
        rep.check("更正必须基于当前版本：base=0 被拒（当前 v1）", True,
                  json.dumps(err.get("detail")))

        # ---- 3. ORD-PAID request: cross-flow allocation + idempotency ----
        rep.section("3. ORD-PAID 退款申请 R-PAID-1（一笔跨两条流水）")
        status, req = rg.post("/refunds/orders/ORD-PAID/requests", {
            "ref_no": "R-PAID-1", "segments": ["S1"], "staff": "clerk-wang"})
        rep.check("申请受理 -> 201", status == 201)
        allocs = req["request"]["items"][0]["allocations"]
        rep.check("按原支付顺序分摊 P1=500 / P2=300",
                  [(a["payment_id"], a["amount"]) for a in allocs]
                  == [("P1", 500), ("P2", 300)],
                  jdump(allocs))
        paid_iids = instruction_ids(req)
        rep.check("受理后每条指令金额/流水/站间固定（2 条指令）",
                  len(paid_iids) == 2
                  and all(i["segment_id"] == "S1" for i in req["order"]["instructions"]))
        rep.check("指令已送达退款端且为 accepted",
                  all(i["dispatch"]["state"] == "sent"
                      and i["terminal_state"] == "accepted"
                      for i in req["order"]["instructions"]))

        status, replay = rg.post("/refunds/orders/ORD-PAID/requests", {
            "ref_no": "R-PAID-1", "segments": ["S1"]})
        rep.check("同号同内容重送 -> 原申请及进度（replayed，同指令号）",
                  status == 200 and replay.get("replayed") is True
                  and instruction_ids(replay) == paid_iids)

        # ---- 4. Scenario A: paid at terminal, lost reply, restart, report
        rep.section("4. 情形 A：退款端先出款，回包丢失；重启后补报乘车")
        for iid in paid_iids:
            st, out = tt.post("/instructions/%s/pay" % iid,
                              {"note": "simulated payout A"})
            rep.check("退款端出款 %s -> paid" % iid[-12:],
                      st == 200 and out["instruction"]["status"] == "paid",
                      jdump(out)[:200])

        view = rg.get("/refunds/orders/ORD-PAID")[1]["order"]
        s1 = seg_view(view, "S1")
        rep.check("回包丢失：RailGuard 仍记在途 800 / 已退 0",
                  s1["inflight"] == 800 and s1["refunded"] == 0,
                  json.dumps({k: s1[k] for k in
                              ("refunded", "inflight")}))

        rail.restart(rg)
        view = rg.get("/refunds/orders/ORD-PAID")[1]["order"]
        s1 = seg_view(view, "S1")
        rep.check("RailGuard 重启后账本恢复，仍显示在途 800",
                  s1["inflight"] == 800 and s1["refunded"] == 0)

        current_version = s1["conclusion_version"]
        rep.sub("补报记录到达：更正为『接续已履行』(base_version=%d)"
                % current_version)
        status, corr = rg.post("/refunds/orders/ORD-PAID/conclusions", {
            "segment": "S1", "status": "connection_fulfilled",
            "basis": "退款发出后补报：旅客持接续凭证实际乘坐 B-DEMO 接续列车"
                     "完成 1->3（补报记录 SUPP-2026-A，票务补录）",
            "evidence": [{"type": "supplement_record", "ref": "SUPP-2026-A",
                         "detail": "B-DEMO used, interval 1-3, reported post-refund"}],
            "base_version": current_version, "staff": "clerk-wang"})
        rep.check("更正受理 -> 结论 v%d=接续已履行" % (current_version + 1),
                  status == 200
                  and corr["conclusion"]["version"] == current_version + 1
                  and corr["segment"]["status"] == "connection_fulfilled")
        seg = corr["segment"]
        rep.check("已出款 800 转为已退，在途清零",
                  seg["refunded"] == 800 and seg["inflight"] == 0)
        rep.check("其中当前不应退的 800 被标出为财务复核金额（不自动追回）",
                  seg["review_amount"] == 800
                  and corr["order"]["totals"]["review_amount"] == 800,
                  jdump({"segment_review": seg["review_amount"],
                         "order_review": corr["order"]["totals"]["review_amount"]}))
        rep.check("更正触发的撤销撞上已出款终态，对账查实 paid",
                  set(corr["reconcile"]["settled_paid"]) == set(paid_iids),
                  jdump(corr["reconcile"]))

        status, rec = rg.post("/refunds/orders/ORD-PAID/reconcile", {})
        rep.check("再次对账幂等：无新结算、无重复记账",
                  status == 200 and rec["report"]["settled_paid"] == []
                  and rec["report"]["settled_cancelled"] == []
                  and rec["report"]["errors"] == [])
        view = rg.get("/refunds/orders/ORD-PAID")[1]["order"]
        rep.check("对应关系：P1 已退 500、P2 已退 300，可用均为 0",
                  [(p["payment_id"], p["refunded"], p["available"])
                   for p in view["payments"]] == [("P1", 500, 0), ("P2", 300, 0)])
        rows = {(r["instruction_id"]): r for r in view["correspondence"]}
        rep.check("每条指令可查 站间↔流水↔金额↔终态",
                  all(rows[i]["terminal_state"] == "paid"
                      and rows[i]["accounting"] == "refunded"
                      and rows[i]["segment_status"] == "connection_fulfilled"
                      for i in paid_iids))
        rep.check("未自动追回：指令仍只有原 2 条",
                  len(view["instructions"]) == 2)
        finance_review = [
            {"order_id": o["order_id"], "segment_id": s["segment_id"],
             "pid": s["pid"], "interval": [s["origin"], s["dest"]],
             "review_amount_fen": s["review_amount"],
             "current_status": s["status"],
             "basis_latest": s["conclusion_history"][-1]["basis"]}
            for o in [view] for s in o["segments"] if s["review_amount"] > 0]
        summary["finance_review"] = finance_review
        print("\n    财务复核清单（需人工处理，系统不自动追回）:")
        print("    " + jdump(finance_review).replace("\n", "\n    "))

        # ---- 5. Scenario B: service-driven cancel, terminal restart, reuse
        rep.section("5. 情形 B：更正触发撤销，撤销终态先成立；释放占额后可重申请")
        status, req = rg.post("/refunds/orders/ORD-CANCEL/requests", {
            "ref_no": "R-CAN-1", "segments": ["S1"], "staff": "clerk-wang"})
        rep.check("ORD-CANCEL/S1 申请 R-CAN-1 -> 201", status == 201)
        can_allocs = req["request"]["items"][0]["allocations"]
        rep.check("分摊 Q1=200 / Q2=400",
                  [(a["payment_id"], a["amount"]) for a in can_allocs]
                  == [("Q1", 200), ("Q2", 400)])
        can_iids = instruction_ids(req)

        err = rg.expect_error(
            "POST", "/refunds/orders/ORD-CANCEL/requests",
            {"ref_no": "R-CAN-1", "segments": ["S2"]}, "REF_NO_CONFLICT")
        rep.check("同号改内容被拒绝 REF_NO_CONFLICT", True,
                  json.dumps(err.get("detail"), ensure_ascii=False))

        current_version = seg_view(
            rg.get("/refunds/orders/ORD-CANCEL")[1]["order"], "S1")["conclusion_version"]
        status, corr = rg.post("/refunds/orders/ORD-CANCEL/conclusions", {
            "segment": "S1", "status": "original_ridden",
            "basis": "补报原车次记录 SUPP-2026-B：检票/乘降数据显示 li 实际"
                     "乘坐 demo-line 2->4，退款资格丧失",
            "evidence": [{"type": "original_train_record", "ref": "SUPP-2026-B",
                          "detail": "boarding record demo-line leg 2-3"}],
            "base_version": current_version})
        rep.check("更正为『原车已乘』受理", status == 200
                  and corr["segment"]["status"] == "original_ridden")
        rep.check("已发出且结果未明的指令被撤销并查实：占额释放 600",
                  corr["segment"]["released"] == 600
                  and corr["segment"]["inflight"] == 0
                  and set(corr["reconcile"]["settled_cancelled"]) == set(can_iids),
                  jdump(corr["reconcile"]))

        rep.sub("退款端独立重启（同一状态目录）")
        terminal.restart(tt)
        st, out = tt.get("/instructions/%s" % can_iids[0])
        rep.check("退款端重启后指令终态仍为 cancelled",
                  st == 200 and out["instruction"]["status"] == "cancelled")

        rep.sub("再次更正：补报记录经复核为邻车误挂，恢复『未履行』(版本链保留)")
        view = rg.get("/refunds/orders/ORD-CANCEL")[1]["order"]
        current_version = seg_view(view, "S1")["conclusion_version"]
        status, corr2 = rg.post("/refunds/orders/ORD-CANCEL/conclusions", {
            "segment": "S1", "status": "not_fulfilled",
            "basis": "复核 SUPP-2026-B：记录属于邻车 B-DEMO 的同名区间，"
                     "本车乘降记录缺失；S1 恢复未履行，可重新申请",
            "base_version": current_version})
        rep.check("恢复未履行 -> 新版本 v%d，历史共 3 条结论"
                  % (current_version + 1),
                  status == 200
                  and len(corr2["segment"]["conclusion_history"]) == 3)

        status, req2 = rg.post("/refunds/orders/ORD-CANCEL/requests", {
            "ref_no": "R-CAN-2", "segments": ["S1"]})
        rep.check("释放后重新申请 R-CAN-2 受理", status == 201)
        new_allocs = req2["request"]["items"][0]["allocations"]
        rep.check("重新占用已释放的 Q1/Q2 可用额度（仍按支付顺序 200/400）",
                  [(a["payment_id"], a["amount"]) for a in new_allocs]
                  == [("Q1", 200), ("Q2", 400)])
        new_iids = instruction_ids(req2)
        rep.check("新指令号与已撤销的旧指令不同",
                  set(new_iids).isdisjoint(set(can_iids)))
        for iid in new_iids:
            tt.post("/instructions/%s/pay" % iid, {"note": "re-applied payout"})
        rec = rg.post("/refunds/orders/ORD-CANCEL/reconcile", {})[1]
        rep.check("重申请指令对账出款",
                  set(rec["report"]["settled_paid"]) == set(new_iids))
        view = rg.get("/refunds/orders/ORD-CANCEL")[1]["order"]
        s1 = seg_view(view, "S1")
        rep.check("S1 最终：已退 600（新指令）、已释放 600（旧撤销指令），无重复记账",
                  s1["refunded"] == 600 and s1["released"] == 600
                  and s1["inflight"] == 0)
        pq = {p["payment_id"]: p for p in view["payments"]}
        rep.check("流水 Q1/Q2 各计一次已退 200/400（撤销额已释放）",
                  pq["Q1"]["refunded"] == 200 and pq["Q2"]["refunded"] == 400
                  and pq["Q1"]["available"] == 0 and pq["Q2"]["available"] == 0)

        # ---- 6. still-eligible sibling segment processes normally --------
        rep.section("6. 同订单仍符合条件的 S2 正常退款")
        status, req3 = rg.post("/refunds/orders/ORD-CANCEL/requests", {
            "ref_no": "R-CAN-3", "segments": ["S2"]})
        rep.check("R-CAN-3 [S2] -> 201，分摊 Q3=100",
                  status == 201
                  and [(a["payment_id"], a["amount"])
                       for a in req3["request"]["items"][0]["allocations"]]
                  == [("Q3", 100)])
        c3_iid = instruction_ids(req3)[0]
        tt.post("/instructions/%s/pay" % c3_iid)
        rg.post("/refunds/orders/ORD-CANCEL/reconcile", {})
        s2 = seg_view(rg.get("/refunds/orders/ORD-CANCEL")[1]["order"], "S2")
        rep.check("S2 已退 100", s2["refunded"] == 100 and s2["inflight"] == 0)

        # ---- 7. Scenario B2: cancel terminal state + lost ack + RG restart
        rep.section("7. 情形 B（丢失撤销回包）：终端先撤销，RailGuard 重启后查实释放")
        status, req4 = rg.post("/refunds/orders/ORD-CANCEL/requests", {
            "ref_no": "R-CAN-4", "segments": ["S3"]})
        rep.check("R-CAN-4 [S3] -> 201，分摊 Q4=300", status == 201)
        c4_iid = instruction_ids(req4)[0]
        st, out = tt.post("/instructions/%s/cancel" % c4_iid,
                          {"reason": "correction workflow cancel (ack lost)"})
        rep.check("退款端撤销该指令 -> cancelled",
                  st == 200 and out["instruction"]["status"] == "cancelled")
        s3 = seg_view(rg.get("/refunds/orders/ORD-CANCEL")[1]["order"], "S3")
        rep.check("回包丢失：RailGuard 仍占额在途 300",
                  s3["inflight"] == 300 and s3["refunded"] == 0)

        rail.restart(rg)
        s3 = seg_view(rg.get("/refunds/orders/ORD-CANCEL")[1]["order"], "S3")
        rep.check("RailGuard 再次重启后 S3 仍显示在途 300",
                  s3["inflight"] == 300)

        version = s3["conclusion_version"]
        status, corr3 = rg.post("/refunds/orders/ORD-CANCEL/conclusions", {
            "segment": "S3", "status": "connection_fulfilled",
            "basis": "补报接续记录 SUPP-2026-C：wang 由接续列车完成 1->2，"
                     "该站间由接续完成即视为已履行",
            "evidence": [{"type": "connection_record", "ref": "SUPP-2026-C",
                          "detail": "connecting train completed interval"}],
            "base_version": version})
        rep.check("补报接续更正受理（S3 v%d）" % (version + 1),
                  status == 200
                  and corr3["segment"]["status"] == "connection_fulfilled")
        rep.check("对账查实撤销 -> 占额释放 300，无出款、无复核金额",
                  corr3["segment"]["released"] == 300
                  and corr3["segment"]["refunded"] == 0
                  and corr3["segment"]["review_amount"] == 0
                  and c4_iid in corr3["reconcile"]["settled_cancelled"],
                  jdump(corr3["reconcile"]))

        # ---- 8. terminal cancel-before-instruction rule ------------------
        rep.section("8. 退款端规则：撤销可先于原指令到达，迟到指令不能出款")
        tomb_id = "ins-cancel-first-%s" % uuid_hex()
        st, out = tt.post("/instructions/%s/cancel" % tomb_id,
                          {"reason": "cancel arrived before instruction"})
        rep.check("先到的撤销建立墓碑状态 cancel_pending",
                  st == 200 and out["instruction"]["status"] == "cancel_pending")
        st, out = tt.post("/instructions",
                          {"instruction_id": tomb_id, "amount": 999,
                           "memo": "late original instruction"})
        rep.check("迟到的原指令受理即终态 cancelled（撤销先完成）",
                  st == 201 and out["instruction"]["status"] == "cancelled"
                  and out["instruction"]["cancel_before_arrival"] is True,
                  jdump(out)[:300])
        status, payload = tt.call("POST",
                                  "/instructions/%s/pay" % tomb_id, {"note": "late pay"})
        code = (payload.get("error") or {}).get("code")
        cur = ((payload.get("error") or {}).get("detail") or {}).get("current_state")
        rep.check("之后的出款被拒绝 TERMINAL_FINAL/cancelled",
                  status == 409 and code == "TERMINAL_FINAL" and cur == "cancelled",
                  jdump(payload)[:300])
        st, out = tt.get("/instructions/%s" % tomb_id)
        rep.check("按指令号查实结果为 cancelled",
                  st == 200 and out["instruction"]["status"] == "cancelled")

        # ---- 9. concurrency burst over HTTP ------------------------------
        rep.section("9. 并发申请：10 个同段不同编号同时提交，最多一笔成立")
        race_results = []
        race_lock = threading.Lock()

        def race_worker(i):
            status, payload = rg.post("/refunds/orders/ORD-RACE/requests", {
                "ref_no": "RACE-%02d" % i, "segments": ["S1"]})
            with race_lock:
                race_results.append((i, status,
                                     (payload.get("error") or {}).get("code"),
                                     instruction_ids({"request": payload.get("request")})
                                     if status == 201 else []))

        threads = [threading.Thread(target=race_worker, args=(i,))
                   for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [r for r in race_results if r[1] == 201]
        losers = [r for r in race_results if r[1] != 201]
        rep.check("恰好 1 笔并发申请受理，其余 9 笔 409",
                  len(winners) == 1 and len(losers) == 9,
                  jdump([(r[0], r[1], r[2]) for r in race_results]))
        rep.check("落败原因均为 NO_REFUNDABLE_BALANCE（在途占满）",
                  all(r[2] == "NO_REFUNDABLE_BALANCE" for r in losers))
        winner_iids = winners[0][3]
        rep.check("胜出版申请金额为整段 500（无多退）",
                  len(winner_iids) == 1)
        for iid in winner_iids:
            tt.post("/instructions/%s/pay" % iid)
        rg.post("/refunds/orders/ORD-RACE/reconcile", {})
        race_view = rg.get("/refunds/orders/ORD-RACE")[1]["order"]
        rep.check("并发订单最终已退 500、在途 0、指令仅 1 条",
                  race_view["totals"]["refunded"] == 500
                  and race_view["totals"]["inflight"] == 0
                  and len(race_view["instructions"]) == 1)

        # ---- 10. final reconciliation snapshot ----------------------------
        rep.section("10. 最终对账快照")
        final = {oid: rg.get("/refunds/orders/%s" % oid)[1]["order"]
                 for oid in ("ORD-PAID", "ORD-CANCEL", "ORD-RACE")}
        paid_total = sum(o["totals"]["refunded"] for o in final.values())
        inflight_total = sum(o["totals"]["inflight"] for o in final.values())
        review_total = sum(o["totals"]["review_amount"] for o in final.values())
        rep.check("三单合计已退 2000 分（800+700+500），在途 0",
                  paid_total == 2000 and inflight_total == 0,
                  "paid=%d inflight=%d" % (paid_total, inflight_total))
        rep.check("财务复核标记合计 800 分（情形 A 先出款后补报）",
                  review_total == 800)

        st, term_list = tt.get("/instructions")
        term_paid = sum(r["amount"] for r in term_list["instructions"]
                        if r["status"] == "paid")
        rep.check("退款端实际出款终态金额合计 2000 分，与 RailGuard 已退一致",
                  st == 200 and term_paid == 2000,
                  "terminal paid total=%d" % term_paid)

        for oid, order in final.items():
            print("\n  %s  totals=%s" % (oid, jdump(order["totals"])))
            for s in order["segments"]:
                print("    %s %-6s %s->%s 实收%5d | 结论=%-20s v%d | "
                      "已退%5d 在途%5d 释放%5d 复核%5d"
                      % (s["segment_id"], s["pid"], s["origin"], s["dest"],
                         s["amount"], s["status"], s["conclusion_version"],
                         s["refunded"], s["inflight"], s["released"],
                         s["review_amount"]))
            for p in order["payments"]:
                print("      flow %-4s seq%d 金额%5d 已退%5d 在途%5d 可用%5d"
                      % (p["payment_id"], p["seq"], p["amount"],
                         p["refunded"], p["inflight"], p["available"]))

        summary["totals"] = {"railguard_refunded_fen": paid_total,
                             "railguard_inflight_fen": inflight_total,
                             "finance_review_fen": review_total,
                             "terminal_paid_fen": term_paid}
        summary["checks"] = [{"name": n, "ok": ok} for n, ok, _ in rep.checks]
        with open(os.path.join(workdir, "summary.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(summary, fh, ensure_ascii=False, indent=2, sort_keys=True)
        print("\n  对账摘要已写入 %s" % os.path.join(workdir, "summary.json"))

        rep.section("结果")
        passed = len(rep.checks) - len(rep.failures)
        print("  通过 %d / %d 项检查" % (passed, len(rep.checks)))
        if rep.failures:
            print("  失败项:")
            for name in rep.failures:
                print("   - %s" % name)
            return 1
        print("  \033[32m全部检查通过：两种终态（出款/撤销）、回包丢失后重启"
              "核清、版本化更正、占额释放与重申请、同号幂等、并发不超退均"
              "已覆盖。\033[0m")
        if keep:
            print("\n  --keep: 两个本地服务仍在运行，可手工查询:")
            print("    RailGuard   %s  (logs: %s)" % (rg.base, rg_log))
            print("    refund term %s  (log: %s)" % (tt.base, tt_log))
            print("    示例: curl -s %s/refunds/orders/ORD-PAID | python3 -m json.tool"
                  % rg.base)
        return 0
    finally:
        if not keep:
            for p in procs:
                try:
                    p.stop()
                except Exception:
                    pass
        for p in procs:
            p.close_log()


def uuid_hex():
    import uuid
    return uuid.uuid4().hex[:10]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Reproducible RailGuard refund end-to-end demo")
    parser.add_argument("--workdir", default=None,
                        help="directory for state/logs/summary "
                             "(default: fresh temp dir)")
    parser.add_argument("--keep", action="store_true",
                        help="leave both demo servers running after the run")
    args = parser.parse_args(argv)
    workdir = args.workdir or tempfile.mkdtemp(prefix="railguard-refund-demo-")
    try:
        return run(workdir, args.keep)
    except DemoError as exc:
        print("\n\033[31mDEMO FAILED: %s\033[0m" % exc, file=sys.stderr)
        print("  workdir: %s" % workdir, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
