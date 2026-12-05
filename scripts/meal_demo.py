#!/usr/bin/env python3
"""Reproducible end-to-end walkthrough for the RailGuard meal feature.

Drives the real RailGuard HTTP process (``railguard.cli serve``) over HTTP
and tells the two stories from the task:

  1. **保住有忌口的后站旅客的一份** — Train T901 runs 昆明 -> 大理 -> 丽江.
     The only allergen-free special batch (PB-GF-01, one portion) is the
     sole batch the later 丽江 passenger 林女士 can eat (she avoids GLUTEN
     and SOY).  The earlier 昆明 passenger 陈先生 has no restrictions and
     could also eat that special box.  The acceptance-order greedy allocation
     confirms both bookings with a feasible re-arrangement; when the clerk at
     Kunming tries to hand the special GF box to 陈先生 first, the
     look-ahead verification refuses it (HANDOVER_WOULD_STRAND, naming
     M-LJ-02).  He instead gets the standard batch; 赵同学 gets the tofu box
     at Dali; at Lijiang 林女士 receives the protected GF portion with a
     receipt carrying the actual batch and every ingredient lot.  The script
     also exercises cancellation (钱女士) and station-pass expiry
     (孙先生's Kunming order is closed when the car advances to Dali).

  2. **一次召回分别处置已发与未发的餐** — On T902 (广州 -> 长沙 -> 武汉) the
     lettuce lot LOT-LETTUCE-33 is recalled.  One salad was already issued
     to 赵先生 at Guangzhou: its receipt is preserved and the recall query
     returns his pre-order as the one to notify; his order stays delivered
     and is never re-queued.  The remaining salad/wrap portions leave stock
     immediately; 孙女士's salad-only Changsha order drops to waitlist while
     周先生's Wuhan order is re-arranged to the safe noodle batch.  A new
     batch using the recalled lot is refused; a same-dish batch made from a
     fresh safe lettuce lot promotes 孙女士 back to confirmed and she is
     served at Changsha; 周先生 gets the noodle at Wuhan.

Also covered: request-number replay + reused-number conflict, a server
restart with state and the operation ledger intact (a retried handover
returns the original receipt), and a concurrency burst of competing
handovers that can issue each order exactly once.

Every run uses a fresh work directory (``--workdir`` to keep one).  Exit
code is 0 only when every printed check passes.

Run::

    python3 scripts/meal_demo.py
    python3 scripts/meal_demo.py --workdir ./meal-demo --keep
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
                               json.dumps(payload, ensure_ascii=False)[:500]))
        return payload

    def expect_error(self, method, path, body, code):
        status, payload = self.call(method, path, body)
        err = payload.get("error") or {}
        if status < 400 or err.get("code") != code:
            raise DemoError("expected error %s on %s %s, got HTTP %s %s"
                            % (code, method, path, status,
                               json.dumps(payload, ensure_ascii=False)[:500]))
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


def R(rid, **kw):
    """A write payload carrying its client request number."""
    body = {"request_id": rid}
    body.update(kw)
    return body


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
    parser = argparse.ArgumentParser(description="RailGuard meal demo")
    parser.add_argument("--workdir", default=None,
                        help="keep state/logs/summary in this directory")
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
    workdir = args.workdir or tempfile.mkdtemp(prefix="rg-meal-demo-")
    os.makedirs(workdir, exist_ok=True)
    root = os.path.join(workdir, "state")
    log_path = os.path.join(workdir, "server.log")
    report = Report()
    proc = ServerProc(root, free_port(), log_path)
    http = Http(proc.base)
    story = {"receipts": {}}

    try:
        proc.start()
        proc.wait_health(http)
        print("RailGuard 餐食预订与出餐核验演示 @ %s" % proc.base)
        print("状态目录: %s" % root)

        # ---------------------------------------------------------------
        report.section("1. 登记餐车车次、停站顺序与原料过敏原标签")
        t901_body = R("MDEMO-TRAIN-T901", train_id="T901", stops=[
            {"seq": 1, "name": "昆明"},
            {"seq": 2, "name": "大理"},
            {"seq": 3, "name": "丽江"}])
        http.must_ok("POST", "/meals/trains", t901_body)
        t902_body = R("MDEMO-TRAIN-T902", train_id="T902", stops=[
            {"seq": 1, "name": "广州"},
            {"seq": 2, "name": "长沙"},
            {"seq": 3, "name": "武汉"}])
        http.must_ok("POST", "/meals/trains", t902_body)
        report.check("两个餐车车次按停站顺序登记 (T901 昆明-大理-丽江, "
                     "T902 广州-长沙-武汉)",
                     [t["train_id"] for t in
                      http.get("/meals/trains")[1]["trains"]] ==
                     ["T901", "T902"])

        # T901 ingredient lots and their allergen labels
        for rid, lot, name, labels in [
                ("MDEMO-ING-RICE1", "LOT-RICE-01", "东北大米", []),
                ("MDEMO-ING-CHK1", "LOT-CHICKEN-01", "鸡胸肉", []),
                ("MDEMO-ING-SAUCE1", "LOT-SAUCE-01", "酱香汁",
                 ["SOY", "GLUTEN"]),
                ("MDEMO-ING-TOFU1", "LOT-TOFU-01", "北豆腐", ["SOY"]),
                ("MDEMO-ING-VEG1", "LOT-VEG-01", "时令蔬菜", [])]:
            http.must_ok("POST", "/meals/ingredients",
                         R(rid, lot_no=lot, name=name, allergens=labels))
        # T902 ingredient lots (the lettuce lot is the recall target)
        for rid, lot, name, labels in [
                ("MDEMO-ING-RICE2", "LOT-RICE-02", "丝苗米", []),
                ("MDEMO-ING-BEEF2", "LOT-BEEF-02", "牛肉片", []),
                ("MDEMO-ING-LET33", "LOT-LETTUCE-33", "生菜(供货批号33)", []),
                ("MDEMO-ING-CHK2", "LOT-CHICKEN-02", "鸡腿肉", []),
                ("MDEMO-ING-WRAP51", "LOT-WRAP-51", "卷饼皮", ["GLUTEN"]),
                ("MDEMO-ING-NOODLE41", "LOT-NOODLE-41", "面条", ["GLUTEN"]),
                ("MDEMO-ING-MUSH42", "LOT-MUSH-42", "菌菇", []),
                ("MDEMO-ING-LET44", "LOT-LETTUCE-44", "生菜(安全新批44)", [])]:
            http.must_ok("POST", "/meals/ingredients",
                         R(rid, lot_no=lot, name=name, allergens=labels))
        report.check("原料批次与过敏原标签可查 (LOT-SAUCE-01 = SOY+GLUTEN)",
                     set(http.get("/meals/ingredients/LOT-SAUCE-01")[1]
                         ["ingredient"]["allergens"]) == {"SOY", "GLUTEN"})

        # ---------------------------------------------------------------
        report.section("2. T901 登记成品批次: 一份无麸质特餐是后站旅客的唯一选择")
        gf = http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-GF", batch_no="PB-GF-01", meal="无麸质鸡胸餐",
            train_id="T901",
            ingredient_lots=["LOT-RICE-01", "LOT-CHICKEN-01", "LOT-VEG-01"],
            prepared=1, start_station="昆明", end_station="丽江"))["product"]
        std = http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-STD", batch_no="PB-STD-01", meal="酱香鸡肉饭",
            train_id="T901",
            ingredient_lots=["LOT-RICE-01", "LOT-CHICKEN-01",
                             "LOT-SAUCE-01"],
            prepared=3, start_station="昆明", end_station="丽江"))["product"]
        veg = http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-VEG", batch_no="PB-VEG-01", meal="豆腐素食便当",
            train_id="T901",
            ingredient_lots=["LOT-RICE-01", "LOT-TOFU-01", "LOT-VEG-01"],
            prepared=1, start_station="大理", end_station="丽江"))["product"]
        print("   PB-GF-01 无麸质鸡胸餐: 备好 %d 份, 窗口 %s..%s, 过敏原 %s"
              % (gf["prepared"], gf["window_start_station"],
                 gf["window_end_station"], gf["allergen_labels"] or "无"))
        print("   PB-STD-01 酱香鸡肉饭: 备好 %d 份 (含 SOY/GLUTEN)"
              % std["prepared"])
        print("   PB-VEG-01 豆腐素食便当: 备好 %d 份, 窗口 大理..丽江 (含 SOY)"
              % veg["prepared"])
        report.check("同批每份相同且余量按批登记 (GF 剩余 1)",
                     gf["available_qty"] == 1 and std["available_qty"] == 3
                     and veg["available_qty"] == 1)

        # ---------------------------------------------------------------
        report.section("3. 开车前录入预订: 受理顺序决定确认/候补")
        # Bookings are entered BEFORE the current serving station is set,
        # as allowed before departure.
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-KM", order_id="M-KM-01", train_id="T901",
            pickup_station="昆明", passenger_name="陈先生",
            acceptable_meals=["无麸质鸡胸餐", "酱香鸡肉饭", "豆腐素食便当"],
            avoid_allergens=[]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-LJ", order_id="M-LJ-02", train_id="T901",
            pickup_station="丽江", passenger_name="林女士",
            acceptable_meals=["无麸质鸡胸餐"],
            avoid_allergens=["GLUTEN", "SOY"]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-DL", order_id="M-DL-03", train_id="T901",
            pickup_station="大理", passenger_name="赵同学",
            acceptable_meals=["豆腐素食便当"], avoid_allergens=["PEANUT"]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-CXL", order_id="M-CXL-04", train_id="T901",
            pickup_station="大理", passenger_name="钱女士",
            acceptable_meals=["酱香鸡肉饭"], avoid_allergens=[]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-EXP", order_id="M-EXP-05", train_id="T901",
            pickup_station="昆明", passenger_name="孙先生",
            acceptable_meals=["酱香鸡肉饭"], avoid_allergens=[]))
        plan0 = http.get("/meals/trains/T901")[1]["train"]["plan"]
        print("   首轮名单: 确认 %s" % plan0["confirmed"])
        print("             候补 %s" % plan0["waitlisted"])
        print("   建议批次: %s"
              % json.dumps(plan0["assignments"], ensure_ascii=False,
                           sort_keys=True))
        report.check("五单全部确认 ( greedy 联合可行性 )",
                     plan0["confirmed"] ==
                     ["M-KM-01", "M-LJ-02", "M-DL-03", "M-CXL-04",
                      "M-EXP-05"] and plan0["waitlisted"] == [])
        report.check("后站忌口旅客 M-LJ-02 被保住: 唯一可吃的 PB-GF-01 "
                     "分配给她",
                     plan0["assignments"].get("M-LJ-02") == "PB-GF-01")
        report.check("大理素食单 M-DL-03 分配到窗口起点即大理的 PB-VEG-01",
                     plan0["assignments"].get("M-DL-03") == "PB-VEG-01")

        # cancellation of a not-yet-collected booking rebuilds the lists
        canc = http.must_ok("POST", "/meals/orders/M-CXL-04/cancel",
                            R("MDEMO-CANCEL-CXL", reason="旅客临时改签"))
        report.check("撤销尚未领取的预订后状态为 cancelled 且名单重建",
                     canc["order"]["status"] == "cancelled"
                     and "M-CXL-04" not in canc["plan"]["confirmed"])
        http.expect_error("POST", "/meals/orders/M-CXL-04/cancel",
                          R("MDEMO-CANCEL-CXL2"), "ORDER_CANCELLED")

        # request-number idempotency: same number + same content replays the
        # original registration; same number + changed content is refused.
        replay = http.must_ok("POST", "/meals/trains", dict(t901_body))
        report.check("写请求号重送取回原办理结果 (replayed=true)",
                     replay.get("replayed") is True
                     and replay["train"]["train_id"] == "T901")
        conflict_body = dict(t901_body)
        conflict_body["stops"] = [
            {"seq": 1, "name": "昆明"}, {"seq": 2, "name": "大理"}]
        err = http.expect_error("POST", "/meals/trains", conflict_body,
                                "REQUEST_ID_CONFLICT")
        report.check("请求号改内容重用被拒绝 (REQUEST_ID_CONFLICT)",
                     err["code"] == "REQUEST_ID_CONFLICT")

        # ---------------------------------------------------------------
        report.section("4. 核心故事: 眼前这盒无麸质特餐能不能交给昆明的陈先生?")
        http.must_ok("POST", "/meals/trains/T901/serving",
                     R("MDEMO-SRV-KM", station="昆明"))
        print("   餐车登记当前发餐站 = 昆明 (开车后第一站)")
        # The tempting but wrong handover: GF special box to the early,
        # unrestricted passenger.  The look-ahead guard must block it because
        # the later Lijiang allergic order would have nothing compatible.
        err = http.expect_error(
            "POST", "/meals/orders/M-KM-01/handover",
            R("MDEMO-HAND-KM-GF", batch_no="PB-GF-01"),
            "HANDOVER_WOULD_STRAND")
        report.check("把唯一 GF 盒先发给无忌口的早站旅客被出餐核验拒绝",
                     err["code"] == "HANDOVER_WOULD_STRAND"
                     and err["detail"]["stranded_orders"] == ["M-LJ-02"])
        print("   拒绝详情: 发出 PB-GF-01 后, 其余已确认单中 "
              "%s 无法兑现" % err["detail"]["stranded_orders"])
        report.check("被拒后不产生回执、GF 批次余量仍为 1、M-KM-01 仍确认",
                     http.get("/meals/trains/T901/receipts")[1]["receipts"]
                     == []
                     and http.get("/meals/products/PB-GF-01")[1]["product"]
                     ["available_qty"] == 1
                     and http.get("/meals/orders/M-KM-01")[1]["order"]
                     ["status"] == "confirmed")
        # The correct choice: the standard batch for the early passenger.
        h_km = http.must_ok("POST", "/meals/orders/M-KM-01/handover",
                             R("MDEMO-HAND-KM-STD", batch_no="PB-STD-01",
                               staff="餐车员小周"))
        rc_km = h_km["receipt"]
        story["receipts"]["M-KM-01"] = rc_km["receipt_id"]
        print("   改发 PB-STD-01 酱香鸡肉饭 -> 回执 %s" % rc_km["receipt_id"])
        print("     实际成品批号=%s; 所用原料批号=%s"
              % (rc_km["batch_no"], rc_km["ingredient_lots"]))
        report.check("陈先生拿到标准餐, 回执保留实际批号与全部原料批号",
                     rc_km["batch_no"] == "PB-STD-01"
                     and rc_km["ingredient_lots"] ==
                     ["LOT-RICE-01", "LOT-CHICKEN-01", "LOT-SAUCE-01"]
                     and rc_km["allergen_labels"] == ["GLUTEN", "SOY"])

        # Advance to Dali: the never-collected Kunming order M-EXP-05 ends.
        srv_dl = http.must_ok("POST", "/meals/trains/T901/serving",
                              R("MDEMO-SRV-DL", station="大理"))
        exp = http.get("/meals/orders/M-EXP-05")[1]["order"]
        report.check("越过领取站昆明的未领单 M-EXP-05 自动结束 (expired), "
                     "不再补排",
                     exp["status"] == "expired"
                     and "M-EXP-05" in srv_dl["plan"]["expired_now"])
        # Dali: 赵同学's tofu box is served at the window's first stop.
        h_dl = http.must_ok("POST", "/meals/orders/M-DL-03/handover",
                            R("MDEMO-HAND-DL-VEG", batch_no="PB-VEG-01"))
        story["receipts"]["M-DL-03"] = h_dl["receipt"]["receipt_id"]
        report.check("大理站为 M-DL-03 核验发出 PB-VEG-01 (窗口首站包含)",
                     h_dl["receipt"]["batch_no"] == "PB-VEG-01"
                     and h_dl["order"]["status"] == "delivered")
        # A waitlisted/cancelled order can never be handed; a wrong station
        # for the Lijiang order is also refused before reaching Lijiang.
        http.expect_error("POST", "/meals/orders/M-LJ-02/handover",
                          R("MDEMO-HAND-LJ-EARLY", batch_no="PB-GF-01"),
                          "PICKUP_STATION_NOT_CURRENT")

        # Advance to Lijiang and hand the protected GF portion to 林女士.
        http.must_ok("POST", "/meals/trains/T901/serving",
                      R("MDEMO-SRV-LJ", station="丽江"))
        h_lj = http.must_ok("POST", "/meals/orders/M-LJ-02/handover",
                            R("MDEMO-HAND-LJ-GF", batch_no="PB-GF-01"))
        rc_lj = h_lj["receipt"]
        story["receipts"]["M-LJ-02"] = rc_lj["receipt_id"]
        story["lj_request"] = "MDEMO-HAND-LJ-GF"
        story["lj_receipt_id"] = rc_lj["receipt_id"]
        print("   丽江站为林女士发出 PB-GF-01 -> 回执 %s" % rc_lj["receipt_id"])
        print("     原料批号=%s 过敏原标签=%s"
              % (rc_lj["ingredient_lots"], rc_lj["allergen_labels"] or "无"))
        report.check("有忌口的后站旅客林女士保住了可领的一份并完成出餐核验",
                     rc_lj["batch_no"] == "PB-GF-01"
                     and rc_lj["ingredient_lots"] ==
                     ["LOT-RICE-01", "LOT-CHICKEN-01", "LOT-VEG-01"]
                     and rc_lj["allergen_labels"] == []
                     and h_lj["order"]["status"] == "delivered")
        t901 = http.get("/meals/trains/T901")[1]["train"]
        report.check("T901 终态: 领毕 3 / 撤销 1 / 过站结束 1",
                     t901["counts"]["delivered"] == 3
                     and t901["counts"]["cancelled"] == 1
                     and t901["counts"]["expired"] == 1)

        # ---------------------------------------------------------------
        report.section("5. 召回故事: 同一批召回原料, 已发餐与未发餐分别处置")
        http.must_ok("POST", "/meals/trains", t902_body)
        http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-SALAD", batch_no="PB-SALAD-02",
            meal="牛肉生菜沙拉便当", train_id="T902",
            ingredient_lots=["LOT-RICE-02", "LOT-BEEF-02",
                              "LOT-LETTUCE-33"],
            prepared=3, start_station="广州", end_station="武汉"))
        http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-WRAP", batch_no="PB-WRAP-02",
            meal="鸡肉生菜卷", train_id="T902",
            ingredient_lots=["LOT-CHICKEN-02", "LOT-LETTUCE-33",
                             "LOT-WRAP-51"],
            prepared=2, start_station="广州", end_station="长沙"))
        http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-NOODLE", batch_no="PB-NOODLE-02",
            meal="菌菇汤面", train_id="T902",
            ingredient_lots=["LOT-NOODLE-41", "LOT-MUSH-42"],
            prepared=1, start_station="长沙", end_station="武汉"))
        http.must_ok("POST", "/meals/trains/T902/serving",
                     R("MDEMO-SRV-GZ", station="广州"))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-GZ", order_id="M-GZ-10", train_id="T902",
            pickup_station="广州", passenger_name="赵先生",
            acceptable_meals=["牛肉生菜沙拉便当"]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-CS", order_id="M-CS-11", train_id="T902",
            pickup_station="长沙", passenger_name="孙女士",
            acceptable_meals=["牛肉生菜沙拉便当"]))
        http.must_ok("POST", "/meals/orders", R(
            "MDEMO-ORD-WH", order_id="M-WH-12", train_id="T902",
            pickup_station="武汉", passenger_name="周先生",
            acceptable_meals=["牛肉生菜沙拉便当", "菌菇汤面"]))
        # Zhao's salad is issued at Guangzhou BEFORE the recall.
        h_gz = http.must_ok("POST", "/meals/orders/M-GZ-10/handover",
                            R("MDEMO-HAND-GZ", batch_no="PB-SALAD-02"))
        rc_gz = h_gz["receipt"]
        story["receipts"]["M-GZ-10"] = rc_gz["receipt_id"]
        print("   召回前赵先生在广州已领 %s (回执 %s, 含原料 LOT-LETTUCE-33)"
              % (rc_gz["batch_no"], rc_gz["receipt_id"]))
        # move the car to Changsha, where Sun's order is waiting
        http.must_ok("POST", "/meals/trains/T902/serving",
                     R("MDEMO-SRV-CS", station="长沙"))

        recall_body = R("MDEMO-RCL-LETTUCE", lot_no="LOT-LETTUCE-33",
                        reason="供货方召回: 生菜批次微生物超标",
                        staff="餐车主任")
        rc = http.must_ok("POST", "/meals/recalls", recall_body)
        recall_id = rc["recall"]["recall_id"]
        story["recall_id"] = recall_id
        impacts = {a["batch_no"]: a for a in rc["affected_products"]}
        print("   召回 %s 针对原料批 LOT-LETTUCE-33" % recall_id)
        for b, a in impacts.items():
            print("     - 成品 %s 退出余量 %d 份, 现剩余 %d"
                  % (b, a["withdrawn_qty"], a["now_remaining"]))
        rplan = rc["plans"]["T902"]
        print("   召回后 T902 名单: 确认 %s / 候补 %s; 建议 %s"
              % (rplan["confirmed"], rplan["waitlisted"],
                 json.dumps(rplan["assignments"], ensure_ascii=False,
                            sort_keys=True)))
        report.check("召回立即退出未发余量: 沙拉 2 份、生菜卷 2 份",
                     impacts["PB-SALAD-02"]["withdrawn_qty"] == 2
                     and impacts["PB-SALAD-02"]["now_remaining"] == 0
                     and impacts["PB-WRAP-02"]["withdrawn_qty"] == 2
                     and impacts["PB-WRAP-02"]["now_remaining"] == 0)
        report.check("召回立即更新名单: 孙女士(仅沙拉)候补, 周先生改排菌菇面",
                     rplan["waitlisted"] == ["M-CS-11"]
                     and rplan["confirmed"] == ["M-WH-12"]
                     and rplan["assignments"]["M-WH-12"] == "PB-NOODLE-02")

        # The recall query finds the already-issued receipt and the order to
        # notify — the issued meal is NOT touched.
        detail = http.must_ok("GET", "/meals/recalls/LOT-LETTUCE-33")
        report.check("按召回批号可查到所涉交餐回执与需通知预订单 (赵先生)",
                     [r["receipt_id"] for r in detail["receipts"]] ==
                     [rc_gz["receipt_id"]]
                     and [n["order_id"] for n in
                           detail["notifiable_orders"]] == ["M-GZ-10"]
                     and detail["notifiable_orders"][0]["passenger_name"]
                     == "赵先生")
        gz_after = http.get("/meals/orders/M-GZ-10")[1]["order"]
        report.check("已发餐保留原回执、订单仍领毕, 不恢复份数也不重新候补",
                     gz_after["status"] == "delivered"
                     and gz_after["receipt_id"] == rc_gz["receipt_id"]
                     and gz_after["assigned_batch_no"] is None
                     and http.get("/meals/products/PB-SALAD-02")[1]
                     ["product"]["delivered_count"] == 1)
        # the recalled lot can no longer be used in any new finished batch
        http.expect_error("POST", "/meals/products", R(
            "MDEMO-PROD-BADREC", batch_no="PB-BAD-REC", meal="违规新批",
            train_id="T902", ingredient_lots=["LOT-LETTUCE-33"],
            prepared=1, start_station="长沙", end_station="武汉"),
            "RECALLED_INGREDIENT")
        report.check("召回后不得再用该原料批号登记成品", True)
        # recall request id replay + conflict
        rc_replay = http.must_ok("POST", "/meals/recalls", dict(recall_body))
        report.check("召回请求号重送返回同一召回记录",
                     rc_replay.get("replayed") is True
                     and rc_replay["recall"]["recall_id"] == recall_id)
        conflict_recall = dict(recall_body)
        conflict_recall["reason"] = "different content"
        http.expect_error("POST", "/meals/recalls", conflict_recall,
                          "REQUEST_ID_CONFLICT")
        report.check("召回请求号改内容重用被拒绝", True)

        # Rescue the waitlisted Changsha passenger with a same-dish batch made
        # from a brand-new, safe lettuce lot; the round rebuild promotes her.
        safe = http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-SAFE", batch_no="PB-SALAD-SAFE-03",
            meal="牛肉生菜沙拉便当", train_id="T902",
            ingredient_lots=["LOT-RICE-02", "LOT-BEEF-02",
                             "LOT-LETTUCE-44"],
            prepared=1, start_station="长沙", end_station="长沙"))["product"]
        cs_order = http.get("/meals/orders/M-CS-11")[1]["order"]
        report.check("安全新批同名餐登记后, 孙女士重新确认并分配新批",
                     cs_order["status"] == "confirmed"
                     and cs_order["assigned_batch_no"] == "PB-SALAD-SAFE-03"
                     and safe["available_qty"] == 1)
        h_cs = http.must_ok("POST", "/meals/orders/M-CS-11/handover",
                             R("MDEMO-HAND-CS-SAFE",
                               batch_no="PB-SALAD-SAFE-03"))
        story["receipts"]["M-CS-11"] = h_cs["receipt"]["receipt_id"]
        report.check("孙女士在长沙领到不含召回原料的替代沙拉 (回执原料为新批44)",
                     h_cs["receipt"]["ingredient_lots"] ==
                     ["LOT-RICE-02", "LOT-BEEF-02", "LOT-LETTUCE-44"]
                     and "LOT-LETTUCE-33" not in
                     h_cs["receipt"]["ingredient_lots"])
        # Wuhan: Zhou gets the rearranged safe noodle meal.
        http.must_ok("POST", "/meals/trains/T902/serving",
                     R("MDEMO-SRV-WH", station="武汉"))
        h_wh = http.must_ok("POST", "/meals/orders/M-WH-12/handover",
                             R("MDEMO-HAND-WH-NOODLE",
                               batch_no="PB-NOODLE-02"))
        story["receipts"]["M-WH-12"] = h_wh["receipt"]["receipt_id"]
        report.check("周先生在武汉领到重新安排的菌菇汤面",
                     h_wh["receipt"]["batch_no"] == "PB-NOODLE-02"
                     and h_wh["order"]["status"] == "delivered")
        t902 = http.get("/meals/trains/T902")[1]["train"]
        report.check("T902 终态: 三单全部领毕; 召回余量已清零但已发份数保留",
                     t902["counts"]["delivered"] == 3
                     and t902["counts"]["recalled_portions"] == 4
                     and t902["counts"]["remaining"] == 0)

        # ---------------------------------------------------------------
        report.section("6. 重启恢复: 状态、回执、召回与请求号台账都在")
        proc.restart(http)
        print("   HTTP 服务已重启, 重新查询 ...")
        t901b = http.get("/meals/trains/T901")[1]["train"]
        report.check("重启后 T901 订单终态与余量可查",
                     t901b["counts"]["delivered"] == 3
                     and t901b["counts"]["cancelled"] == 1
                     and t901b["counts"]["expired"] == 1
                     and t901b["counts"]["remaining"] == 2)
        recall_b = http.get("/meals/recalls/LOT-LETTUCE-33")[1]
        report.check("重启后召回记录与涉事回执可查",
                     recall_b["recall"]["recall_id"] == recall_id
                     and len(recall_b["receipts"]) == 1)
        # Re-send the Lijiang handover request number after restart: the
        # persisted operation ledger returns the original receipt.
        lj_replay = http.must_ok(
            "POST", "/meals/orders/M-LJ-02/handover",
            R(story["lj_request"], order_id="M-LJ-02",
              batch_no="PB-GF-01"))
        report.check("重启后用原请求号重送出餐, 取回同一回执且不二次出餐",
                     lj_replay.get("replayed") is True
                     and lj_replay["receipt"]["receipt_id"]
                     == story["lj_receipt_id"])
        gf_after = http.get("/meals/products/PB-GF-01")[1]["product"]
        report.check("重放没有多扣一份 (PB-GF-01 已发 1、剩余 0)",
                     gf_after["delivered_count"] == 1
                     and gf_after["available_qty"] == 0)

        # ---------------------------------------------------------------
        report.section("7. 并发突发: 同一批稀缺份数的竞争领餐顺序一致")
        http.must_ok("POST", "/meals/trains", R(
            "MDEMO-TRAIN-T903", train_id="T903",
            stops=[{"seq": 1, "name": "始发站"}]))
        http.must_ok("POST", "/meals/ingredients",
                     R("MDEMO-ING-BURST", lot_no="LOT-BURST",
                       name="突发原料", allergens=[]))
        http.must_ok("POST", "/meals/products", R(
            "MDEMO-PROD-BURST", batch_no="PB-BURST-01",
            meal="并发盒饭", train_id="T903",
            ingredient_lots=["LOT-BURST"], prepared=3,
            start_station="始发站", end_station="始发站"))
        http.must_ok("POST", "/meals/trains/T903/serving",
                     R("MDEMO-SRV-BURST", station="始发站"))
        for i, oid in enumerate(("B1", "B2", "B3"), start=1):
            http.must_ok("POST", "/meals/orders", R(
                "MDEMO-BURST-ORD-%d" % i, order_id=oid, train_id="T903",
                pickup_station="始发站", acceptable_meals=["并发盒饭"]))
        barrier = threading.Barrier(6)
        outcomes = []
        out_lock = threading.Lock()

        def burst_worker(idx, oid):
            barrier.wait()
            status, payload = http.call(
                "POST", "/meals/orders/%s/handover" % oid,
                R("MDEMO-BURST-H-%d" % idx, batch_no="PB-BURST-01"))
            with out_lock:
                if status < 400 and payload.get("ok"):
                    outcomes.append(("ok", oid,
                                      payload["receipt"]["receipt_id"]))
                else:
                    outcomes.append(("err", oid,
                                     (payload.get("error") or {})
                                     .get("code", "HTTP_%s" % status)))

        threads = []
        idx = 0
        for oid in ("B1", "B2", "B3"):
            for _ in range(2):  # two competing submissions per order
                threads.append(threading.Thread(
                    target=burst_worker, args=(idx, oid)))
                idx += 1
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        oks = [o for o in outcomes if o[0] == "ok"]
        errs = [o for o in outcomes if o[0] == "err"]
        report.check("6 个并发领餐请求恰好 3 个成功 (每单一份)",
                     len(oks) == 3 and len({o[2] for o in oks}) == 3)
        per_order = {oid: [o for o in outcomes if o[1] == oid]
                     for oid in ("B1", "B2", "B3")}
        report.check("每个订单的第二次竞争被整洁拒绝 "
                     "(ORDER_ALREADY_DELIVERED), 无 5xx",
                     all(sum(1 for o in rows if o[0] == "ok") == 1
                         and {o[2] for o in rows if o[0] == "err"}
                         == {"ORDER_ALREADY_DELIVERED"}
                         for rows in per_order.values())
                     and all(o[2] != "HTTP_500" for o in errs))
        burst_prod = http.get("/meals/products/PB-BURST-01")[1]["product"]
        burst_receipts = http.get("/meals/trains/T903/receipts")[1]["receipts"]
        report.check("并发后批次发出 3 份、剩余 0、回执 3 张且互不重复",
                     burst_prod["delivered_count"] == 3
                     and burst_prod["available_qty"] == 0
                     and len(burst_receipts) == 3
                     and len({r["receipt_id"] for r in burst_receipts}) == 3)

    finally:
        proc.stop()
        proc.close_log()

    ok = report.summary()
    summary = {
        "passed": len(report.checks) - len(report.failures),
        "total": len(report.checks),
        "failures": report.failures,
        "story": story,
        "workdir": workdir,
        "server_log": log_path,
    }
    with open(os.path.join(workdir, "meal_summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2, sort_keys=True)
    print("摘要写入: %s" % os.path.join(workdir, "meal_summary.json"))
    if not args.keep and not args.workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    else:
        print("工作目录保留在: %s (日志: %s)" % (workdir, log_path))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
