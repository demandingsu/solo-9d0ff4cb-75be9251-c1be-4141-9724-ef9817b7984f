#!/usr/bin/env python3
"""端到端实测脚本：以子进程启动真实 uvicorn（与 Dockerfile CMD 相同），
对 HTTP 接口跑“交评语 × 改派交错”的完整场景，并做独立最优性校验。

运行：
    /tmp/venv/bin/python scripts/live_interleave_check.py
（在装有 fastapi/uvicorn/httpx 的环境中亦可：python scripts/live_interleave_check.py）

退出码 0 表示全部断言通过。
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.db import connect, load_state  # noqa: E402
from tests.oracle import brute_force_optimum  # noqa: E402


class Report:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, bool(ok), detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))

    def section(self, title: str) -> None:
        print(f"\n=== {title} ===")

    def all_passed(self) -> bool:
        return all(ok for _, ok, _ in self.checks)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(base: str, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = httpx.get(base + "/api/health", timeout=2)
            if r.status_code == 200:
                return True
        except httpx.HTTPError:
            time.sleep(0.2)
    return False


def assert_global_invariants(rep: Report, state: dict, tag: str) -> None:
    judges = {j["id"]: j for j in state["judges"]}
    ok = True
    details = []
    for f in state["films"]:
        active = f["active_assignments"]
        if len(active) != 2:
            ok = False
            details.append(f"{f['id']} active={len(active)}")
        jids = [a["judge_id"] for a in active]
        if len(set(jids)) != 2:
            ok = False
            details.append(f"{f['id']} duplicate judges")
        for a in active:
            if f["id"] not in judges[a["judge_id"]]["eligible_film_ids"]:
                ok = False
                details.append(f"ineligible {a['judge_id']}->{f['id']}")
            if judges[a["judge_id"]]["active_assignment_count"] > judges[a["judge_id"]]["capacity"]:
                ok = False
                details.append(f"cap exceeded {a['judge_id']}")
    rep.check(f"{tag} 全局不变量（每片 2 名不同评委/片目/上限）", ok, "; ".join(details))


def main() -> int:
    rep = Report()
    workdir = Path(tempfile.mkdtemp(prefix="festival-live-"))
    db_path = workdir / "festival.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"

    env = {
        **os.environ,
        "FESTIVAL_DB": str(db_path),
        "SEED_DEMO": "1",
        "ALLOW_RESET": "1",
        "FESTIVAL_HOST": "127.0.0.1",
        "FESTIVAL_PORT": str(port),
        "PYTHONUNBUFFERED": "1",
    }
    print(f"启动子进程 uvicorn（cwd={PROJECT_ROOT}, db={db_path}, port={port}）")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        if not wait_health(base):
            out = server.stdout.read(2000) if server.stdout else ""
            print("服务器未就绪。进程输出:\n", out)
            return 2
        rep.check("uvicorn 子进程 /api/health 200", True, base)

        # ---- Phase 0: /docs 与 OpenAPI ------------------------------------
        rep.section("Phase 0  /docs 演示入口")
        docs = httpx.get(base + "/docs", timeout=10)
        rep.check("GET /docs 返回 Swagger UI", docs.status_code == 200 and "swagger" in docs.text.lower(),
                  f"status={docs.status_code}")
        spec = httpx.get(base + "/openapi.json", timeout=10).json()
        paths = set(spec["paths"].keys())
        required = {
            "/api/state", "/api/reassignments",
            "/api/assignments/{assignment_id}/reviews", "/api/admin/reset",
        }
        rep.check("OpenAPI 包含改派/评语/快照/重置接口", required <= paths,
                  f"paths={len(paths)}")

        # ---- Phase 1: 顺序交错（先交 J3/F03 的 pending，再改派）+ 独立 oracle 校验 ---
        rep.section("Phase 1  顺序交错：先交评语（J3/F03），再改派 J6")
        httpx.post(base + "/api/admin/reset", timeout=10)
        state_p1 = httpx.get(base + "/api/state", timeout=10).json()
        id_p1 = {("F03", "J3"): next(
            a["id"] for a in state_p1["assignments"]
            if a["film_id"] == "F03" and a["judge_id"] == "J3" and a["status"] == "pending")}
        a_j3_f03 = id_p1[("F03", "J3")]
        r = httpx.post(base + f"/api/assignments/{a_j3_f03}/reviews",
                        json={"review": "Live 实测：J3 提前交 F03 评语", "score": 84}, timeout=10)
        rep.check(f"提前交 {a_j3_f03} -> 200", r.status_code == 200, f"status={r.status_code}")

        # 用独立暴力 oracle 校验“交完 A-0006 后”的最优撤销数
        conn = connect(db_path)
        try:
            state_pre = load_state(conn)
        finally:
            conn.close()
        oracle_feasible, oracle_r, _ = brute_force_optimum(state_pre, "J6")

        dry = httpx.post(base + "/api/reassignments",
                         json={"exiting_judge_id": "J6", "dry_run": True}, timeout=15).json()
        rep.check("dry-run feasible", dry["status"] == "feasible",
                  f"oracle_feasible={oracle_feasible}, oracle_min_R={oracle_r}")
        rep.check("dry-run 最小撤销数与暴力 oracle 一致",
                  dry["plan"]["metrics"]["revoked_incumbent_pending"] == oracle_r,
                  f"api_R={dry['plan']['metrics']['revoked_incumbent_pending']} oracle_R={oracle_r}")

        appr = httpx.post(base + "/api/reassignments",
                          json={"exiting_judge_id": "J6"}, timeout=15)
        rep.check("正式改派 -> 200 applied", appr.status_code == 200, f"status={appr.status_code}")
        body = appr.json()
        m = body["metrics"]
        print("    改派指标:", json.dumps(m, ensure_ascii=False))
        rep.check("应用方案与 dry-run 一致（R 相同）",
                  m["revoked_incumbent_pending"] == dry["plan"]["metrics"]["revoked_incumbent_pending"])
        rep.check("退出者 6 条未交全部撤销", m["revoked_exiting_pending"] == 6)

        a_j3 = httpx.get(base + f"/api/assignments/{a_j3_f03}", timeout=10).json()
        rep.check(f"先交成的 {a_j3_f03} 保留为 submitted",
                  a_j3["status"] == "submitted" and "Live 实测" in a_j3["review_text"])

        state_p1b = httpx.get(base + "/api/state", timeout=10).json()
        a_dead_p1 = next(
            a["id"] for a in state_p1b["assignments"]
            if a["judge_id"] == "J6" and a["film_id"] == "F04" and a["status"] == "revoked")
        r_dead = httpx.post(base + f"/api/assignments/{a_dead_p1}/reviews",
                             json={"review": "撤后再交"}, timeout=10)
        rep.check(f"被撤号 {a_dead_p1} 交评语 -> 410", r_dead.status_code == 410,
                  f"status={r_dead.status_code}")

        new_id = body["changes"]["created"][0]["id"]
        r_new = httpx.post(base + f"/api/assignments/{new_id}/reviews",
                           json={"review": "新指派号首条评语（Live）", "score": 79}, timeout=10)
        rep.check(f"新号 {new_id} 交评语 -> 200", r_new.status_code == 200,
                  f"status={r_new.status_code}")

        state = httpx.get(base + "/api/state", timeout=10).json()
        assert_global_invariants(rep, state, "Phase1 改派后")

        # ---- Phase 2: 关键任务先交 -> 排不齐 -> 原分工保留 ------------------
        rep.section("Phase 2  关键在任任务（J5/F05）先交，改派排不齐 -> 保留原分工")
        httpx.post(base + "/api/admin/reset", timeout=10)
        state_p2 = httpx.get(base + "/api/state", timeout=10).json()
        a_j5_f05 = next(
            a["id"] for a in state_p2["assignments"]
            if a["film_id"] == "F05" and a["judge_id"] == "J5" and a["status"] == "pending")
        r = httpx.post(base + f"/api/assignments/{a_j5_f05}/reviews",
                       json={"review": "J5 抢先交 F05（导致容量紧张）", "score": 90}, timeout=10)
        rep.check(f"{a_j5_f05} 先交 -> 200", r.status_code == 200)
        inf = httpx.post(base + "/api/reassignments",
                         json={"exiting_judge_id": "J6"}, timeout=15)
        rep.check("改派 -> 409 infeasible", inf.status_code == 409, f"status={inf.status_code}")
        ib = inf.json()
        rep.check("响应标明 infeasible 且带原分工",
                  ib.get("status") == "infeasible" and "original_division" in ib)
        state2 = httpx.get(base + "/api/state", timeout=10).json()
        revoked_now = [a["id"] for a in state2["assignments"] if a["status"] == "revoked"]
        j6 = next(j for j in state2["judges"] if j["id"] == "J6")
        rep.check("未撤销任何指派、J6 仍在任", revoked_now == [] and j6["is_active"] == 1,
                  f"revoked={revoked_now}")
        a_j6_f04 = next(
            a["id"] for a in state2["assignments"]
            if a["film_id"] == "F04" and a["judge_id"] == "J6" and a["status"] == "pending")
        r_orig = httpx.post(base + f"/api/assignments/{a_j6_f04}/reviews",
                            json={"review": "排不齐时原指派号照常可用"}, timeout=10)
        rep.check(f"原号 {a_j6_f04} 仍可交评语 -> 200", r_orig.status_code == 200,
                  f"status={r_orig.status_code}")

        # ---- Phase 3: 真实并发竞态 ----------------------------------------
        rep.section("Phase 3  6 个退出者未交号并发交评 vs 同时改派")
        httpx.post(base + "/api/admin/reset", timeout=10)
        state_p3 = httpx.get(base + "/api/state", timeout=10).json()
        targets = sorted(a["id"] for a in state_p3["assignments"]
                         if a["judge_id"] == "J6" and a["status"] == "pending")
        assert len(targets) == 6, targets
        barrier = threading.Barrier(len(targets) + 1)
        results: dict[str, int] = {}
        lock = threading.Lock()

        def submit(aid: str) -> None:
            barrier.wait()
            try:
                code = httpx.post(
                    base + f"/api/assignments/{aid}/reviews",
                    json={"review": f"live-race-{aid}", "score": 70}, timeout=30,
                ).status_code
            except Exception as exc:  # noqa: BLE001
                code = -1
                print(f"    worker {aid} error: {exc}")
            with lock:
                results[aid] = code

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futs = [pool.submit(submit, aid) for aid in targets]
            barrier.wait()
            race_reassign = httpx.post(base + "/api/reassignments",
                                       json={"exiting_judge_id": "J6"}, timeout=30)
            for f in futs:
                f.result(timeout=40)

        rep.check("竞态改派仍成功 applied", race_reassign.status_code == 200,
                  f"status={race_reassign.status_code}")
        rb = race_reassign.json()
        revoked_set = {x["assignment_id"] for x in rb["changes"]["revoked"]}
        state3 = httpx.get(base + "/api/state", timeout=10).json()
        rows = {a["id"]: a for a in state3["assignments"]}
        kept = dead = weird = 0
        for aid in targets:
            code = results[aid]
            row = rows[aid]
            if code == 200 and row["status"] == "submitted" and aid not in revoked_set:
                kept += 1
            elif code == 410 and row["status"] == "revoked" and aid in revoked_set:
                dead += 1
            else:
                weird += 1
                rep.check(f"竞态结局自洽 {aid}", False, f"http={code} db={row['status']}")
        rep.check(f"6 个交错任务结局全部自洽（先交成保留 {kept}，撞撤号 410 {dead}）",
                   weird == 0, f"kept={kept} revoked={dead}")
        seed_reviews = {a["film_id"] for a in state3["assignments"]
                        if a["judge_id"] == "J6" and a["status"] == "submitted"
                        and a["score"] in (88, 91)}
        rep.check("种子两条 J6 已交评语始终保留", seed_reviews == {"F01", "F02"},
                  f"films={sorted(seed_reviews)}")
        assert_global_invariants(rep, state3, "Phase3 竞态后")

        # ---- Phase 4: 重置接口与新轮次发号 --------------------------------
        rep.section("Phase 4  重置演示数据：清分工/评语，发全新指派号")
        pre_state = httpx.get(base + "/api/state", timeout=10).json()
        pre_ids = {a["id"] for a in pre_state["assignments"]}
        pre_round = pre_state["current_round"]
        rr = httpx.post(base + "/api/admin/reset", timeout=10)
        rep.check("POST /api/admin/reset -> 200 且回到 16 条",
                  rr.status_code == 200 and rr.json()["counts"]["assignments"] == 16,
                  rr.text[:120])
        reset_body = rr.json()
        new_ids = set(reset_body["assignment_ids"])
        rep.check("新一轮轮次号 +1", reset_body["round"] == pre_round + 1,
                  f"{pre_round} -> {reset_body.get('round')}")
        rep.check("新一轮 16 个号全部未在历史轮次用过",
                  len(new_ids) == 16 and not (new_ids & pre_ids),
                  f"overlap={sorted(new_ids & pre_ids)}")

        state4 = httpx.get(base + "/api/state", timeout=10).json()
        rep.check("新行全部盖新一轮 round_id",
                  {a["round_id"] for a in state4["assignments"]} == {reset_body["round"]})

        # 旧号交评语 -> 410；从未发过的号 -> 404；新轮 pending 号 -> 200。
        old_id = next(iter(pre_ids))
        c410 = httpx.post(base + f"/api/assignments/{old_id}/reviews",
                          json={"review": "重置后凭旧号"}, timeout=10)
        rep.check(f"重置前旧号 {old_id} 交评语 -> 410", c410.status_code == 410,
                  c410.text[:120])
        c404 = httpx.post(base + "/api/assignments/A-9999/reviews",
                          json={"review": "从没发过的号"}, timeout=10)
        rep.check("从未发过的号 A-9999 交评语 -> 404", c404.status_code == 404)
        fresh_pending = next(a["id"] for a in state4["assignments"] if a["status"] == "pending")
        c200 = httpx.post(base + f"/api/assignments/{fresh_pending}/reviews",
                          json={"review": "新轮次新号评语", "score": 76}, timeout=10)
        rep.check(f"新轮号 {fresh_pending} 交评语 -> 200", c200.status_code == 200)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)

    # ---- Phase 5: 重启后旧号 410 / 未知号 404 依旧成立 ---------------------
    rep.section("Phase 5  重启进程：号状态持久化，判定不变")
    # 在同一数据库文件上重启第二个 uvicorn 进程，验证台账跨进程持久化。
    server2 = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        if not wait_health(base):
            out = server2.stdout.read(2000) if server2.stdout else ""
            print("重启后服务器未就绪。进程输出:\n", out)
            return 2
        rep.check("重启后 /api/health 200", True)
        st = httpx.get(base + "/api/state", timeout=10).json()
        rep.check("重启后轮次号保持", st["current_round"] == reset_body["round"])
        c410b = httpx.post(base + f"/api/assignments/{old_id}/reviews",
                           json={"review": "重启后旧号"}, timeout=10)
        rep.check(f"重启后旧号 {old_id} 仍 -> 410", c410b.status_code == 410)
        c404b = httpx.post(base + "/api/assignments/A-9999/reviews",
                           json={"review": "重启后未知号"}, timeout=10)
        rep.check("重启后未知号 A-9999 仍 -> 404", c404b.status_code == 404)
        pending2 = next(a["id"] for a in st["assignments"] if a["status"] == "pending")
        c200b = httpx.post(base + f"/api/assignments/{pending2}/reviews",
                           json={"review": "重启后新轮评语"}, timeout=10)
        rep.check(f"重启后当前轮号 {pending2} -> 200", c200b.status_code == 200)
    finally:
        server2.terminate()
        try:
            server2.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server2.kill()
            server2.wait(timeout=5)

    print("\n================ 实测汇总 ================")
    passed = sum(1 for _, ok, _ in rep.checks if ok)
    total = len(rep.checks)
    print(f"通过 {passed}/{total}")
    for name, ok, detail in rep.checks:
        if not ok:
            print(f"  FAILED: {name} — {detail}")
    print(f"临时数据库目录: {workdir}")
    return 0 if rep.all_passed() else 1


if __name__ == "__main__":
    raise SystemExit(main())
