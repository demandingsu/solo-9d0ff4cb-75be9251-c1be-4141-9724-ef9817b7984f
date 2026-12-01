"""管理员重置演示（轮次切换）后的发号与收评语流程。

覆盖需求：
- 重置清掉上一轮分工与评语、恢复演示数据，但永久保留“已用过的指派号”；
- 恢复演示 / 手工派片 / 改派新建的指派一律发没用过的号；
- 重置后凭重置前发过的号交评语 -> 410；从未发过的号 -> 404；重启后同样成立；
- 评语只能写进指派原属的那一轮；
- 重置失败整体回滚，原分工、评语、指派号状态不变；
- 旧版库升级：已有指派按原状态处理，已有号与升级后新发的号都算已用过。
"""

from __future__ import annotations

import sqlite3
import threading

import httpx
import pytest

from app import config, db


# --------------------------------------------------------------------------- #
# 重置发号：新一轮全部是没用过的新号，旧号不重发
# --------------------------------------------------------------------------- #

def test_reset_issues_brand_new_ids_and_keeps_demo_shape(client):
    # 第一轮先制造一些额外已发号（改派新发 7 个：A-0017..A-0023）。
    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r.status_code == 200
    round1_ids = {a["id"] for a in client.get("/api/assignments").json()}
    assert "A-0023" in round1_ids

    rr = client.post("/api/admin/reset")
    assert rr.status_code == 200, rr.text
    body = rr.json()
    assert body["round"] == 2
    assert body["counts"] == {"films": 8, "judges": 6, "assignments": 16}

    state = client.get("/api/state").json()
    assert state["current_round"] == 2
    round2_ids = [a["id"] for a in state["assignments"]]
    assert len(round2_ids) == 16
    # 新一轮的号一个都没在历史上出现过。
    assert not (set(round2_ids) & round1_ids)
    # 高水位之后连续发号：A-0024..A-0039。
    assert round2_ids == [f"A-{n:04d}" for n in range(24, 40)]
    # 新行全部盖第二轮轮次戳。
    assert {a["round_id"] for a in state["assignments"]} == {2}

    # 演示分工结构恢复：每片两名不同评委，J6 恢复在任且自带两条已交评语（新号）。
    for f in state["films"]:
        ids = f["assigned_judge_ids"]
        assert len(ids) == 2 and len(set(ids)) == 2
    j6 = next(j for j in state["judges"] if j["id"] == "J6")
    assert j6["is_active"] == 1
    j6_submitted = [a for a in state["assignments"]
                    if a["judge_id"] == "J6" and a["status"] == "submitted"]
    assert len(j6_submitted) == 2
    # 改派审计随业务数据清空。
    assert client.get("/api/reassignments").json() == []


def test_manual_and_reassignment_creates_never_reuse_after_reset(client, db_path):
    client.post("/api/admin/reset")  # 第二轮：A-0017..A-0032
    state2 = client.get("/api/state").json()
    round2_ids = {a["id"] for a in state2["assignments"]}
    high_water = max(int(aid.split("-")[1]) for aid in round2_ids)

    # 改派新建：号必须全新。
    r = client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    assert r.status_code == 200
    created_by_reassign = {c["id"] for c in r.json()["changes"]["created"]}
    assert not (created_by_reassign & round2_ids)

    # 手工派片：白盒撤一条 pending 腾出名额（与 test_api 既有白盒风格一致），
    # 再走真实 POST /api/assignments 链路，号同样必须全新且接续高水位。
    victim = next(a for a in client.get("/api/state").json()["assignments"]
                  if a["status"] == "pending")
    with db.immediate_tx(db_path) as conn:
        conn.execute(
            "UPDATE assignments SET status='revoked', revoked_at=datetime('now'), "
            "revoke_reason='test:free-slot' WHERE id=?", (victim["id"],))
    m = client.post("/api/assignments",
                    json={"film_id": victim["film_id"], "judge_id": victim["judge_id"]})
    assert m.status_code == 201, m.text
    manual_id = m.json()["id"]
    assert manual_id not in round2_ids and manual_id not in created_by_reassign
    assert int(manual_id.split("-")[1]) > high_water
    assert m.json()["round_id"] == 2

    # 台账里所有号互不重复，且 assignments 现存号都是台账的子集。
    with db.connect(config.DB_PATH) as conn:
        ledger_ids = {r["assignment_id"] for r in conn.execute(
            "SELECT assignment_id FROM assignment_ledger")}
    live_ids = {a["id"] for a in client.get("/api/assignments").json()}
    assert live_ids <= ledger_ids
    assert len(ledger_ids) == len(set(ledger_ids))


def test_multiple_resets_keep_advancing_ids(client):
    seen: set[str] = set()
    # 初始为第 1 轮；连续三次重置应依次进入第 2、3、4 轮，且号从不重复。
    for expected_round in (2, 3, 4):
        rr = client.post("/api/admin/reset")
        assert rr.status_code == 200
        assert rr.json()["round"] == expected_round
        ids = set(rr.json()["assignment_ids"])
        assert not (ids & seen), f"round {expected_round} reused an old number"
        seen |= ids
    state = client.get("/api/state").json()
    assert state["current_round"] == 4
    assert {a["round_id"] for a in state["assignments"]} == {4}


# --------------------------------------------------------------------------- #
# 重置后交评语：旧号 410、没用过的号 404、新号 200
# --------------------------------------------------------------------------- #

def test_old_numbers_return_410_and_unknown_numbers_404_after_reset(client):
    # 第一轮：交一条评语、再改派产生 revoked 号与新号。
    client.post("/api/assignments/A-0002/reviews", json={"review": "第一轮评语", "score": 80})
    client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    old_pending = "A-0006"          # 第一轮的在任 pending
    old_revoked = "A-0005"          # 第一轮改派撤销号
    old_created = "A-0017"          # 第一轮改派新发号
    old_submitted = "A-0002"        # 第一轮已交评语号

    client.post("/api/admin/reset")

    for aid in [old_pending, old_revoked, old_created, old_submitted, "A-0001", "A-0016"]:
        resp = client.post(f"/api/assignments/{aid}/reviews", json={"review": "迟到"})
        assert resp.status_code == 410, (aid, resp.status_code, resp.text)
        assert resp.json()["detail"]["error"] == "assignment_round_reset"

    # 从未发过的号：404，而不是 410。
    for aid in ["A-9999", "A-0000", "NOPE-1"]:
        resp = client.post(f"/api/assignments/{aid}/reviews", json={"review": "x"})
        assert resp.status_code == 404, (aid, resp.status_code)

    # 新一轮新号可正常交评语（取一条 pending，避开种子自带的 submitted 行）。
    new_id = next(a["id"] for a in client.get("/api/state").json()["assignments"]
                  if a["status"] == "pending")
    ok = client.post(f"/api/assignments/{new_id}/reviews",
                     json={"review": "第二轮评语", "score": 70})
    assert ok.status_code == 200 and ok.json()["status"] == "submitted"
    assert ok.json()["round_id"] == 2

    # 单条查询接口对已清除的旧号仍是 404（资源行已不存在）。
    assert client.get(f"/api/assignments/{old_pending}").status_code == 404


def test_410_and_404_survive_restart(db_path, client):
    client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    client.post("/api/admin/reset")
    # 再做一轮，制造第二轮号也作废的情形。
    second_round_id = client.get("/api/state").json()["assignments"][0]["id"]
    client.post("/api/admin/reset")

    # 模拟进程重启：丢弃所有连接与应用状态，重新 init_db（lifespan 等价）。
    db.init_db(db_path, seed=True)
    from fastapi.testclient import TestClient
    from app.main import app
    restarted = TestClient(app)

    state = restarted.get("/api/state").json()
    assert state["current_round"] == 3
    # 第一轮号、第二轮号 -> 410；从未发过的号 -> 404。
    assert restarted.post("/api/assignments/A-0001/reviews",
                          json={"review": "x"}).status_code == 410
    assert restarted.post(f"/api/assignments/{second_round_id}/reviews",
                          json={"review": "x"}).status_code == 410
    assert restarted.post("/api/assignments/A-9999/reviews",
                          json={"review": "x"}).status_code == 404
    # 当前轮号正常（取 pending，避开种子 submitted 行）。
    cur = next(a["id"] for a in state["assignments"] if a["status"] == "pending")
    assert restarted.post(f"/api/assignments/{cur}/reviews",
                          json={"review": "重启后新轮评语"}).status_code == 200


# --------------------------------------------------------------------------- #
# 评语只能写进指派原属的那一轮
# --------------------------------------------------------------------------- #

def test_review_never_crosses_rounds(client):
    # 第一轮给 A-0002 交评语并记下内容；重置后同 (片,评委) 由新号承担。
    client.post("/api/assignments/A-0002/reviews",
                json={"review": "第一轮专属评语", "score": 11})
    client.post("/api/admin/reset")

    state = client.get("/api/state").json()
    # 找到新一轮承担 F01/J1 的指派（演示分工中 A-0002 原对应 F01/J1）。
    new_row = next(a for a in state["assignments"]
                   if a["film_id"] == "F01" and a["judge_id"] == "J1")
    assert new_row["round_id"] == 2 and new_row["status"] == "pending"
    assert new_row["review_text"] is None

    # 旧号无法把评语写到新一轮行上。
    blocked = client.post("/api/assignments/A-0002/reviews",
                          json={"review": "想串到新一轮", "score": 99})
    assert blocked.status_code == 410
    again = client.get("/api/state").json()
    row = next(a for a in again["assignments"] if a["id"] == new_row["id"])
    assert row["review_text"] is None and row["status"] == "pending"

    # 新号交评语只落在第二轮行。
    ok = client.post(f"/api/assignments/{new_row['id']}/reviews",
                     json={"review": "第二轮自己的评语", "score": 77})
    assert ok.status_code == 200
    final = next(a for a in client.get("/api/state").json()["assignments"]
                 if a["id"] == new_row["id"])
    assert final["review_text"] == "第二轮自己的评语" and final["round_id"] == 2


# --------------------------------------------------------------------------- #
# 重置失败：整体回滚，原分工、评语、指派号状态不变
# --------------------------------------------------------------------------- #

def test_failed_reset_rolls_back_everything(client, monkeypatch):
    # 第一轮先改派 + 交评语，制造非初始状态。
    client.post("/api/reassignments", json={"exiting_judge_id": "J6"})
    target = next(a for a in client.get("/api/state").json()["assignments"]
                  if a["status"] == "pending")
    client.post(f"/api/assignments/{target['id']}/reviews",
                json={"review": "重置失败也得留住我", "score": 66})

    before = client.get("/api/state").json()
    before_ids = {a["id"] for a in before["assignments"]}
    before_round = before["current_round"]
    ledger_before = _ledger_snapshot()

    # 让重置在“删完业务表、重新播种”阶段抛错。
    import app.seed as seed_mod
    original = seed_mod.seed_demo

    def boom(conn):  # noqa: ANN001
        raise RuntimeError("simulated reseed failure")

    monkeypatch.setattr(seed_mod, "seed_demo", boom)
    with pytest.raises(Exception):
        client.post("/api/admin/reset")
    monkeypatch.setattr(seed_mod, "seed_demo", original)

    after = client.get("/api/state").json()
    assert after["current_round"] == before_round
    after_ids = {a["id"] for a in after["assignments"]}
    assert after_ids == before_ids
    # 评语原样保留。
    kept = next(a for a in after["assignments"] if a["id"] == target["id"])
    assert kept["status"] == "submitted" and kept["review_text"] == "重置失败也得留住我"
    # 评委活跃状态、分工规模也都没变。
    j6 = next(j for j in after["judges"] if j["id"] == "J6")
    assert j6["is_active"] == 0
    # 台账（已用号状态）未新增、未变化。
    assert _ledger_snapshot() == ledger_before

    # 服务仍可正常服务，且之后能成功重置。
    ok = client.post("/api/admin/reset")
    assert ok.status_code == 200 and ok.json()["round"] == before_round + 1


def _ledger_snapshot() -> list[tuple]:
    with db.connect(config.DB_PATH) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT seq, assignment_id, round_id FROM assignment_ledger ORDER BY seq")]


# --------------------------------------------------------------------------- #
# 交评语撞上重置：写锁串行，结局自洽，旧轮评语绝不落到新一轮
# --------------------------------------------------------------------------- #

def test_concurrent_review_vs_reset_is_serialized(live_server):
    base = live_server
    # 先重置到一个已知轮次，取本轮 J6 的全部 pending 号。
    httpx.post(base + "/api/admin/reset", timeout=10)
    state0 = httpx.get(base + "/api/state", timeout=10).json()
    targets = sorted(a["id"] for a in state0["assignments"]
                     if a["judge_id"] == "J6" and a["status"] == "pending")
    assert len(targets) == 6

    barrier = threading.Barrier(len(targets) + 1)
    outcomes: dict[str, int] = {}
    lock = threading.Lock()

    def submit(aid: str) -> None:
        barrier.wait()
        try:
            code = httpx.post(f"{base}/api/assignments/{aid}/reviews",
                              json={"review": f"reset-race-{aid}", "score": 71},
                              timeout=30).status_code
        except Exception:  # noqa: BLE001
            code = -1
        with lock:
            outcomes[aid] = code

    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
        futs = [pool.submit(submit, aid) for aid in targets]
        barrier.wait()
        reset_resp = httpx.post(base + "/api/admin/reset", timeout=30)
        for f in futs:
            f.result(timeout=40)

    assert reset_resp.status_code == 200
    state = httpx.get(base + "/api/state", timeout=10).json()
    new_round = state["current_round"]
    new_rows = {a["id"]: a for a in state["assignments"]}

    for aid in targets:
        code = outcomes[aid]
        if code == 200:
            # 评语先交成：重置随后仍会把它随旧轮清掉——重置后该旧号只能 410，
            # 且新一轮对应行是干净的 pending，绝不带着旧评语。
            again = httpx.post(f"{base}/api/assignments/{aid}/reviews",
                               json={"review": "after"}, timeout=10)
            assert again.status_code == 410, (aid, again.status_code)
        else:
            # 重置先提交：旧号立即随轮次作废。
            assert code == 410, (aid, code)
        assert aid not in new_rows

    # 新一轮 16 条全是新号、全部 pending（除种子两条 submitted），无串轮评语。
    assert len(new_rows) == 16
    for a in state["assignments"]:
        assert a["round_id"] == new_round
        if a["status"] == "pending":
            assert a["review_text"] is None
        else:
            assert a["judge_id"] == "J6"  # 仅种子自带的两条已交评语


# --------------------------------------------------------------------------- #
# 旧版（v1）库升级迁移
# --------------------------------------------------------------------------- #

LEGACY_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE films (id TEXT PRIMARY KEY, title TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE judges (id TEXT PRIMARY KEY, name TEXT NOT NULL,
                     capacity INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 30),
                     is_active INTEGER NOT NULL DEFAULT 1,
                     created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE judge_films (judge_id TEXT NOT NULL, film_id TEXT NOT NULL,
                          PRIMARY KEY (judge_id, film_id));
CREATE TABLE assignments (
    id TEXT PRIMARY KEY, film_id TEXT NOT NULL, judge_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','submitted','revoked')),
    review_text TEXT, score INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    submitted_at TEXT, revoked_at TEXT, revoke_reason TEXT, reassignment_id TEXT
);
CREATE UNIQUE INDEX ux_assignments_active_pair
    ON assignments (film_id, judge_id) WHERE status IN ('pending','submitted');
CREATE TABLE reassignments (
    id TEXT PRIMARY KEY, exiting_judge_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('applied','infeasible')),
    reason TEXT, revoked_exiting INTEGER NOT NULL DEFAULT 0,
    revoked_incumbent INTEGER NOT NULL DEFAULT 0, created_new INTEGER NOT NULL DEFAULT 0,
    plan_json TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE counters (name TEXT PRIMARY KEY, next INTEGER NOT NULL);
"""


def _build_legacy_db(path, counter_next):  # noqa: ANN001
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.execute("INSERT INTO films VALUES ('F1','片一',1,datetime('now'))")
        conn.execute("INSERT INTO judges VALUES ('A','甲',5,1,datetime('now'))")
        conn.execute("INSERT INTO judges VALUES ('B','乙',5,1,datetime('now'))")
        conn.execute("INSERT INTO judge_films VALUES ('A','F1')")
        conn.execute("INSERT INTO judge_films VALUES ('B','F1')")
        # 一条 pending、一条 submitted、一条 revoked：升级后状态必须原样保留。
        conn.execute(
            "INSERT INTO assignments(id,film_id,judge_id,status) VALUES "
            "('A-0001','F1','A','pending')")
        conn.execute(
            "INSERT INTO assignments(id,film_id,judge_id,status,review_text,score,submitted_at) "
            "VALUES ('A-0002','F1','B','submitted','旧库已交评语',90,datetime('now'))")
        conn.execute(
            "INSERT INTO assignments(id,film_id,judge_id,status,revoked_at,revoke_reason) "
            "VALUES ('A-0003','F1','A','revoked',datetime('now'),'legacy')")
        if counter_next is not None:
            conn.execute("INSERT INTO counters(name,next) VALUES ('assignment',?)",
                         (counter_next,))
        conn.commit()
    finally:
        conn.close()


def test_upgrade_backfills_ledger_and_keeps_existing_status(db_path):
    _build_legacy_db(db_path, counter_next=5)  # 旧计数器已占到 A-0005
    db.init_db(db_path, seed=False)

    with db.connect(db_path) as conn:
        # 已有指派按原状态保留，并补上 round_id=1。
        rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM assignments")}
        assert rows["A-0001"]["status"] == "pending" and rows["A-0001"]["round_id"] == 1
        assert rows["A-0002"]["status"] == "submitted" and rows["A-0002"]["round_id"] == 1
        assert rows["A-0002"]["review_text"] == "旧库已交评语"
        assert rows["A-0003"]["status"] == "revoked" and rows["A-0003"]["round_id"] == 1
        # 库里已有号 + 计数器预占号都登记为已用过（含中间空号 A-0004/A-0005）。
        ledger = {r["assignment_id"] for r in conn.execute(
            "SELECT assignment_id FROM assignment_ledger")}
        assert {f"A-{n:04d}" for n in range(1, 6)} <= ledger
        assert conn.execute("SELECT value FROM meta WHERE key='current_round'").fetchone()[0] == "1"

    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)

    # 旧库已交评语不可覆盖；旧 revoked 号交评语 410（原状态语义不变）。
    assert c.post("/api/assignments/A-0002/reviews",
                  json={"review": "x"}).status_code == 409
    assert c.post("/api/assignments/A-0003/reviews",
                  json={"review": "x"}).status_code == 410

    # 升级后新建指派：从高水位 A-0005 之后发 A-0006，旧号一个不重发。
    c.post("/api/films", json={"id": "F2", "title": "片二"})
    c.put("/api/judges/A", json={"eligible_film_ids": ["F1", "F2"], "capacity": 5})
    r = c.post("/api/assignments", json={"film_id": "F2", "judge_id": "A"})
    assert r.status_code == 201 and r.json()["id"] == "A-0006"
    assert r.json()["round_id"] == 1

    # 升级 + 新建之后再重置：A-0001..A-0006 全部算旧号 -> 410；新轮发 A-0007 起。
    rr = c.post("/api/admin/reset")
    assert rr.status_code == 200
    assert rr.json()["assignment_ids"] == [f"A-{n:04d}" for n in range(7, 23)]
    for aid in ["A-0001", "A-0004", "A-0006"]:
        assert c.post(f"/api/assignments/{aid}/reviews",
                      json={"review": "x"}).status_code == 410
    assert c.post("/api/assignments/A-9999/reviews",
                  json={"review": "x"}).status_code == 404


def test_upgrade_without_counter_still_backfills_existing_ids(db_path):
    _build_legacy_db(db_path, counter_next=None)
    db.init_db(db_path, seed=False)
    with db.connect(db_path) as conn:
        ledger = {r["assignment_id"] for r in conn.execute(
            "SELECT assignment_id FROM assignment_ledger")}
    assert ledger == {"A-0001", "A-0002", "A-0003"}

    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    c.post("/api/films", json={"id": "F2", "title": "片二"})
    c.put("/api/judges/A", json={"eligible_film_ids": ["F1", "F2"], "capacity": 5})
    r = c.post("/api/assignments", json={"film_id": "F2", "judge_id": "A"})
    # 没有旧计数器时，高水位取现存最大号 A-0003，下一个为 A-0004。
    assert r.status_code == 201 and r.json()["id"] == "A-0004"
