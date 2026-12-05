#!/usr/bin/env python3
"""Reproducible end-to-end walkthrough for the RailGuard luggage feature.

Drives the real RailGuard HTTP process (``railguard.cli serve``) over HTTP and
tells the story from the task:

  1. Three pieces are registered at Kunming (昆明) with claim stations and
     pickup credentials, then packed into one sealed box (each sealing gets an
     independent seal id; box numbers are reusable only after a count closes).
  2. The box rides train T901 Kunming -> Dali (大理) and is signed for intact.
  3. At Dali the box must be opened because one piece is claimable there.
     Scanning is done in batches; an off-manifest tag is recorded as an
     anomaly and never gains custody.
  4. One piece continues to Lijiang (丽江): while the original box is still
     being counted it is re-sealed into a new box and leaves on T905.  It still
     counts as *found* in the original seal's count.
  5. The original count closes; the un-scanned piece becomes a missing record
     whose trace shows the last piece-confirmation station (Kunming) and every
     later train/handover, with the whole-box receipt flagged box-level only.
  6. The missing piece is found and recovered against its missing record: it
     returns to manageable loose stock while the original missing history is
     retained; the continued piece is delivered at Lijiang after a credential
     check (a wrong credential is refused).
  7. The service is restarted: item state, the seal count result and the
     missing trace are all still queryable.  Operation-id idempotency
     (replay + reused-id conflict) and a concurrency burst are exercised too.

Every run uses a fresh work directory (``--workdir`` to keep one).  Exit code
is 0 only when every printed check passes.

Run::

    python3 scripts/luggage_demo.py
    python3 scripts/luggage_demo.py --workdir ./luggage-demo --keep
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


class DemoError(RuntimeError):
    pass


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class Http:
    def __init__(self, base, timeout=15):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def call(self, method, path, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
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

    def must_ok(self, method, path, body=None):
        status, payload = self.call(method, path, body)
        if status >= 400 or not payload.get("ok", False):
            raise DemoError("%s %s failed: HTTP %s %s"
                            % (method, path, status,
                               json.dumps(payload, ensure_ascii=False)[:400]))
        return payload

    def expect_error(self, method, path, body, code):
        status, payload = self.call(method, path, body)
        err = payload.get("error") or {}
        if status < 400 or err.get("code") != code:
            raise DemoError("expected error %s on %s %s, got HTTP %s %s"
                            % (code, method, path, status,
                               json.dumps(payload, ensure_ascii=False)[:400]))
        return err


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
            print("    %s✗ %s%s  %s"
                  % (self._red, name, self._reset, detail))

    def section(self, title):
        print("\n" + "=" * 78)
        print("  " + title)
        print("=" * 78)

    def sub(self, title):
        print("\n-- " + title)

    def summary(self):
        passed = len(self.checks) - len(self.failures)
        print("\n" + "-" * 78)
        print("通过 %d / %d 项检查" % (passed, len(self.checks)))
        if self.failures:
            print("失败: " + ", ".join(self.failures))
        return not self.failures


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# Process supervision
# ---------------------------------------------------------------------------
class ServerProc:
    def __init__(self, root, port, log_path):
        self.root = root
        self.port = port
        self.log_path = log_path
        self.proc = None
        self.log_fh = open(log_path, "ab", buffering=0)

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.port

    def start(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        cmd = [sys.executable, "-m", "railguard.cli", "serve",
               "--root", self.root, "--host", "127.0.0.1",
               "--port", str(self.port)]
        self.proc = subprocess.Popen(
            cmd, cwd=REPO_ROOT, env=env, stdout=self.log_fh,
            stderr=subprocess.STDOUT)

    def wait_health(self, http, timeout=25):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise DemoError("server exited early; see %s" % self.log_path)
            try:
                status, payload = http.get("/health")
                if status == 200 and payload.get("ok"):
                    return
            except DemoError:
                pass
            time.sleep(0.2)
        raise DemoError("server did not become healthy; see %s" % self.log_path)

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


def main():
    parser = argparse.ArgumentParser(description="RailGuard luggage demo")
    parser.add_argument("--workdir", default=None,
                        help="keep state/logs in this directory")
    parser.add_argument("--keep", action="store_true",
                        help="do not delete the work directory on exit")
    args = parser.parse_args()
    try:
        return _run(args)
    except DemoError as exc:
        print("\n演示失败: %s" % exc, file=sys.stderr)
        return 1
    except Exception:
        import traceback
        traceback.print_exc()
        return 1


def _run(args):
    workdir = args.workdir or tempfile.mkdtemp(prefix="rg-luggage-demo-")
    os.makedirs(workdir, exist_ok=True)
    root = os.path.join(workdir, "state")
    log_path = os.path.join(workdir, "server.log")
    report = Report()
    proc = ServerProc(root, free_port(), log_path)
    http = Http(proc.base)

    # op ids are stable so a re-run against a fresh state still demonstrates
    # replay deterministically within the process.
    def op(num, **extra):
        body = {"op_id": "LDEMO-%03d" % num}
        body.update(extra)
        return body

    seq_holder = {"n": 0}

    def oid():
        seq_holder["n"] += 1
        return seq_holder["n"]

    try:
        proc.start()
        proc.wait_health(http)
        print("RailGuard luggage demo @ %s (state: %s)" % (proc.base, root))
        # ---------------------------------------------------------------
        report.section("1. 登记车次、行李并封签 (Kunming)")
        http.must_ok("POST", "/luggage/trains", op(oid(), train_id="T901",
            stops=[{"seq": 1, "name": "Kunming"},
                   {"seq": 2, "name": "Dali"},
                   {"seq": 3, "name": "Lijiang"}]))
        http.must_ok("POST", "/luggage/trains", op(oid(), train_id="T905",
            stops=[{"seq": 1, "name": "Dali"},
                   {"seq": 2, "name": "Lijiang"}]))
        print("   车次 T901: Kunming -> Dali -> Lijiang; T905: Dali -> Lijiang")

        items = [
            # tag, claim station, credential
            ("L01", "Lijiang", "PW-L01"),   # continues after the open
            ("L02", "Dali", "PW-L02"),      # due at Dali, delivered there
            ("L03", "Lijiang", "PW-L03"),   # goes missing, later recovered
        ]
        for tag, claim, cred in items:
            http.must_ok("POST", "/luggage/items", op(oid(),
                tag=tag, origin_station="Kunming", claim_station=claim,
                credential=cred))
        stock = http.must_ok("GET", "/luggage/stock/Kunming")["loose_stock"]
        report.check("昆明散件库存为 3 件",
                     sorted(i["tag"] for i in stock) ==
                     ["L01", "L02", "L03"])

        seal = http.must_ok("POST", "/luggage/seals", op(oid(),
            box_no="BOX-A", station="Kunming",
            tags=["L01", "L02", "L03"], seal_no="SEAL-KM-77"))["seal"]
        seal1 = seal["seal_id"]
        print("   封签 %s (箱号 BOX-A, 封签号 SEAL-KM-77), 清单 %s"
              % (seal1, seal["manifest"]))
        report.check("每次封签独立可识别", seal1.startswith("SEAL-"))
        # the box is now locked to this live sealing
        err = http.expect_error("POST", "/luggage/seals", op(oid(),
            box_no="BOX-A", station="Kunming", tags=["L01"]), "BOX_IN_USE")
        report.check("清点结束前箱号不可重用", err["code"] == "BOX_IN_USE")

        # ---------------------------------------------------------------
        report.section("2. 派车 T901 并由 Dali 完好签收")
        # boarding station must equal the box's current station
        http.expect_error("POST", "/luggage/dispatches", op(oid(),
            train_id="T901", seal_id=seal1, boarding_station="Dali",
            alighting_station="Lijiang"), "BOARDING_MISMATCH")
        # with a valid boarding station, an alighting that is not later is
        # rejected on stop order
        http.expect_error("POST", "/luggage/dispatches", op(oid(),
            train_id="T901", seal_id=seal1, boarding_station="Kunming",
            alighting_station="Kunming"), "BAD_STOP_ORDER")
        d1 = http.must_ok("POST", "/luggage/dispatches", op(oid(),
            train_id="T901", seal_id=seal1, boarding_station="Kunming",
            alighting_station="Dali"))["dispatch"]
        print("   派车 %s: Kunming -> Dali" % d1["dispatch_id"])
        report.check("在途行李归属为 in_transit",
                     http.get("/luggage/items/L01")[1]["item"]
                     ["custody"] == "in_transit")
        # only the named destination may sign
        http.expect_error("POST",
            "/luggage/dispatches/%s/receive" % d1["dispatch_id"],
            op(oid(), station="Lijiang", seal_intact=True,
               seal_matches=True), "NOT_DESTINATION")
        recv = http.must_ok("POST",
            "/luggage/dispatches/%s/receive" % d1["dispatch_id"],
            op(oid(), station="Dali", seal_intact=True,
               seal_matches=True, note="封签完好相符"))
        report.check("Dali 完好签收, 箱子回到 sealed",
                     recv["intact_and_matching"]
                     and recv["seal"]["status"] == "sealed")

        # ---------------------------------------------------------------
        report.section("3. 因本站有应交行李, Dali 必须开箱并分批清点")
        # intact seal but L02 is claimable at Dali -> forwarding is blocked
        err = http.expect_error("POST", "/luggage/dispatches", op(oid(),
            train_id="T905", seal_id=seal1, boarding_station="Dali",
            alighting_station="Lijiang"), "DUE_ITEMS_MUST_OPEN")
        report.check("箱内有 Dali 应交行李时禁止原封转运",
                     err["code"] == "DUE_ITEMS_MUST_OPEN"
                     and err["detail"]["due_tags"] == ["L02"])
        opened = http.must_ok("POST", "/luggage/seals/%s/open" % seal1,
                              op(oid(), station="Dali",
                                 reason="Dali 有应交件, 开箱清点"))["seal"]
        report.check("开箱后清单行李转为 pending_count",
                     opened["status"] == "open" and
                     http.get("/luggage/items/L03")[1]["item"]
                     ["custody"] == "pending_count")

        # batch 1: the Dali-due piece only
        b1 = http.must_ok("POST", "/luggage/seals/%s/scan" % seal1,
                          op(oid(), station="Dali", tags=["L02"]))
        report.check("扫到的 L02 立即进入 Dali 散件库存",
                     b1["scanned"] == ["L02"] and
                     http.get("/luggage/items/L02")[1]["item"]
                     ["custody"] == "loose")
        # batch 2: an off-manifest tag -> anomaly, no custody acquired
        anom = http.must_ok("POST", "/luggage/seals/%s/scan" % seal1,
                            op(oid(), station="Dali", tags=["X999"]))
        report.check("清单外扫描记为异常且不取得保管权",
                     [a["tag"] for a in anom["anomalies"]] == ["X999"])
        _, ghost = http.call("GET", "/luggage/items/X999")
        report.check("异常牌号不会被建成本站行李",
                     ghost.get("error", {}).get("code") == "ITEM_NOT_FOUND")
        # batch 3: scan L01 (the piece that will continue)
        http.must_ok("POST", "/luggage/seals/%s/scan" % seal1,
                     op(oid(), station="Dali", tags=["L01"]))
        report.check("其余未扫件 L03 仍待清点",
                     http.get("/luggage/items/L03")[1]["item"]
                     ["custody"] == "pending_count")

        # ---------------------------------------------------------------
        report.section("4. L01 在原箱清点期间重新装箱并随 T905 继续转运")
        seal2 = http.must_ok("POST", "/luggage/seals", op(oid(),
            box_no="BOX-B", station="Dali", tags=["L01"]))["seal"]
        d2 = http.must_ok("POST", "/luggage/dispatches", op(oid(),
            train_id="T905", seal_id=seal2["seal_id"],
            boarding_station="Dali", alighting_station="Lijiang"))["dispatch"]
        http.must_ok("POST",
            "/luggage/dispatches/%s/receive" % d2["dispatch_id"],
            op(oid(), station="Lijiang", seal_intact=True,
               seal_matches=True))
        report.check("L01 已随新封签 %s 到 Lijiang" % seal2["seal_id"],
                     http.get("/luggage/items/L01")[1]["item"]
                     ["current_station"] == "Lijiang")

        # ---------------------------------------------------------------
        report.section("5. 结束原箱清点: L03 列缺件, L01/L02 仍计为实见")
        closed = http.must_ok("POST", "/luggage/seals/%s/close" % seal1,
                              op(oid(), station="Dali"))
        result = closed["result"]
        report.check("结案实见 = L01,L02 (含已转出的 L01)",
                     sorted(result["found_tags"]) == ["L01", "L02"])
        report.check("结案缺件 = L03", result["missing_tags"] == ["L03"])
        report.check("异常扫描随清点结果保留",
                      [a["tag"] for a in result["anomalies"]] == ["X999"])
        missing = closed["missing"][0]
        mid = missing["missing_id"]
        print("   缺件记录 %s, 追踪链路:" % mid)
        for row in missing["trace"]:
            line = "     - %-16s" % row["kind"]
            if row.get("station"):
                line += " station=%s" % row["station"]
            if row.get("train_id"):
                line += " train=%s %s->%s" % (
                    row["train_id"], row.get("from_station"),
                    row.get("to_station"))
            if row.get("box_level_only"):
                line += " [整箱签收, 不证明内件]"
            print(line)
        kinds = [r["kind"] for r in missing["trace"]]
        report.check("缺件可查最后逐件确认站 = Kunming",
                     missing["trace"][0]["kind"] == "last_confirmation"
                     and missing["trace"][0]["station"] == "Kunming")
        report.check("缺件可查之后经手车次与交接站",
                     "dispatched" in kinds and "received" in kinds
                     and "opened" in kinds)
        receipt_rows = [r for r in missing["trace"]
                        if r["kind"] == "received"]
        report.check("整箱签收只证明箱子到达",
                     receipt_rows and receipt_rows[0]["box_level_only"])
        report.check("缺件行李归属为 missing 且不能直接装箱/签领",
                     http.get("/luggage/items/L03")[1]["item"]
                     ["custody"] == "missing")

        # L02 was scanned into Dali loose stock and is claimable here; deliver
        # it straight from loose stock (box reuse is demonstrated later, after
        # the missing piece is recovered).
        d2del = http.must_ok("POST", "/luggage/items/L02/deliver", op(oid(),
            station="Dali", credential="PW-L02"))
        report.check("L02 在 Dali 从中转散件库存直接签领",
                     d2del["item"]["custody"] == "delivered")

        # ---------------------------------------------------------------
        report.section("6. 寻回 L03 并在 Lijiang 交付 L01")
        rec = http.must_ok("POST", "/luggage/missing/recover", op(oid(),
            missing_id=mid, tag="L03", station="Lijiang",
            note="在站台遗失物招领处找到"))
        report.check("寻回后 L03 恢复为 Lijiang 散件库存",
                     rec["item"]["custody"] == "loose"
                     and rec["item"]["current_station"] == "Lijiang"
                     and rec["missing"]["status"] == "resolved")
        history = http.get("/luggage/items/L03")[1]["item"]
        hkinds = [e["kind"] for e in history["history"]]
        report.check("原缺件经过保留 (missing_declared 仍在履历中)",
                     "missing_declared" in hkinds
                     and hkinds[-1] == "recovered")
        # a second recovery against the resolved record is refused
        http.expect_error("POST", "/luggage/missing/recover", op(oid(),
            missing_id=mid, tag="L03", station="Lijiang"),
            "MISSING_ALREADY_RESOLVED")

        # the recovered piece is manageable again; reuse box BOX-A (its first
        # sealing is counted) and confirm it gets a fresh independent seal id
        reused = http.must_ok("POST", "/luggage/seals", op(oid(),
            box_no="BOX-A", station="Lijiang", tags=["L03"]))["seal"]
        report.check("清点后箱号 BOX-A 可重用且封签 id 不同",
                     reused["box_no"] == "BOX-A"
                     and reused["seal_id"] != seal1)

        # deliver L01 at Lijiang: open its seal, scan it, close, credential
        s2 = http.get("/luggage/seals/" + seal2["seal_id"])[1]["seal"]
        http.must_ok("POST", "/luggage/seals/%s/open" % seal2["seal_id"],
                     op(oid(), station="Lijiang"))
        http.must_ok("POST", "/luggage/seals/%s/scan" % seal2["seal_id"],
                     op(oid(), station="Lijiang", tags=["L01"]))
        http.must_ok("POST", "/luggage/seals/%s/close" % seal2["seal_id"],
                     op(oid(), station="Lijiang"))
        http.expect_error("POST", "/luggage/items/L01/deliver", op(oid(),
            station="Lijiang", credential="WRONG"), "CREDENTIAL_MISMATCH")
        delivered = http.must_ok("POST", "/luggage/items/L01/deliver",
                                 op(oid(), station="Lijiang",
                                    credential="PW-L01"))
        report.check("凭据核对通过后 L01 签领一次",
                     delivered["item"]["custody"] == "delivered")
        http.expect_error("POST", "/luggage/items/L01/deliver", op(oid(),
            station="Lijiang", credential="PW-L01"), "ALREADY_DELIVERED")

        # ---------------------------------------------------------------
        report.section("7. 幂等、重启持久化与并发一致性")
        replay_body = op(1, train_id="T901",
                         stops=[{"seq": 1, "name": "Kunming"},
                                {"seq": 2, "name": "Dali"},
                                {"seq": 3, "name": "Lijiang"}])
        replay = http.must_ok("POST", "/luggage/trains", replay_body)
        report.check("相同 op_id+内容返回原办理结果 (replayed)",
                     replay.get("replayed") is True)
        conflict = dict(replay_body)
        conflict["train_id"] = "T999"
        err = http.expect_error("POST", "/luggage/trains", conflict,
                                "OP_ID_CONFLICT")
        report.check("op_id 被不同内容重用时拒绝",
                     err["code"] == "OP_ID_CONFLICT")

        proc.restart(http)
        print("   服务已重启, 重新查询 ...")
        l03 = http.get("/luggage/items/L03")[1]["item"]
        report.check("重启后单件最新状态可查 (L03 sealed@Lijiang)",
                     l03["custody"] == "sealed"
                     and l03["current_station"] == "Lijiang"
                     and any(e["kind"] == "recovered"
                             for e in l03["history"]))
        seal_after = http.get("/luggage/seals/" + seal1)[1]["seal"]
        report.check("重启后封签清点结果可查",
                     seal_after["status"] == "counted"
                     and sorted(seal_after["scanned_tags"]) ==
                     ["L01", "L02"])
        miss_after = http.get("/luggage/missing/" + mid)[1]["missing"]
        report.check("重启后缺件追踪可查, 最后确认站仍为声明时的 Kunming",
                     miss_after["trace"][0]["station"] == "Kunming"
                     and miss_after["status"] == "resolved")
        report.check("寻回作为后续事件保留在实时履历中",
                     miss_after["trace_live"][-1]["kind"] == "recovered")

        # concurrency burst: many threads try to seal one loose piece at once.
        # Register a fresh piece and move it to Lijiang loose stock through a
        # normal sealed trip, so the race is independent of the boxes above.
        http.must_ok("POST", "/luggage/items", op(oid(),
            tag="L04", origin_station="Kunming", claim_station="Lijiang",
            credential="PW-L04"))
        burst_seal = http.must_ok("POST", "/luggage/seals", op(oid(),
            box_no="BOX-C", station="Kunming", tags=["L04"]))["seal"]
        bd = http.must_ok("POST", "/luggage/dispatches", op(oid(),
            train_id="T901", seal_id=burst_seal["seal_id"],
            boarding_station="Kunming",
            alighting_station="Lijiang"))["dispatch"]
        http.must_ok("POST",
            "/luggage/dispatches/%s/receive" % bd["dispatch_id"],
            op(oid(), station="Lijiang", seal_intact=True,
               seal_matches=True))
        http.must_ok("POST", "/luggage/seals/%s/open"
                     % burst_seal["seal_id"], op(oid(), station="Lijiang"))
        http.must_ok("POST", "/luggage/seals/%s/scan"
                     % burst_seal["seal_id"],
                     op(oid(), station="Lijiang", tags=["L04"]))
        http.must_ok("POST", "/luggage/seals/%s/close"
                     % burst_seal["seal_id"], op(oid(), station="Lijiang"))
        barrier = threading.Barrier(6)
        outcomes = []

        def burst(i):
            barrier.wait()
            status, payload = http.call("POST", "/luggage/seals", op(
                900 + i, box_no="BURST-%d" % i, station="Lijiang",
                tags=["L04"]))
            if status < 400:
                outcomes.append(("ok", payload["seal"]["seal_id"]))
            else:
                outcomes.append(("err", payload["error"]["code"]))

        threads = [threading.Thread(target=burst, args=(i,))
                   for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        winners = [o for o in outcomes if o[0] == "ok"]
        report.check("并发抢箱只有一个封签成功, 其余被整洁拒绝",
                     len(winners) == 1
                     and all(o[1] in ("NOT_IN_LOOSE_STOCK", "BOX_IN_USE")
                             for o in outcomes if o[0] == "err"))
        live = [s for s in http.get("/luggage/seals")[1]["seals"]
                if "L04" in s["manifest"] and s["status"] != "counted"]
        report.check("L04 始终只有一份有效保管归属", len(live) == 1)

    finally:
        proc.stop()
        proc.close_log()
    # reaching here means no exception escaped; the report decides the code
    ok = report.summary()
    if not args.keep and not args.workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    elif args.keep or args.workdir:
        print("工作目录保留在: %s (日志: %s)" % (workdir, log_path))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
