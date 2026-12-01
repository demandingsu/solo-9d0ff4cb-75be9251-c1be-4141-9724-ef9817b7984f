"""演示数据集（8 部片、6 名评委的上限内）。

场景
----
- 电影节共 8 部短片 F01..F08，评委 J1..J6。
- J6（方远）是本次要换掉的评委：他在每部片上都有一个指派，
  其中 F01、F02 的评语已经提交（A-0001 / A-0003），照算并保留；
  其余 6 个未交任务在改派时作废。
- 每位在任评委的可评片目与上限经过刻意设计：直接“保住所有在任任务、
  再补 6 个新名额”会因容量与片目冲突而不可行，求解器必须撤销
  尽可能少的在任未交任务来完成全局重排。
"""

from __future__ import annotations

import sqlite3

DEMO_FILMS = [
    ("F01", "潮汐之间", 1),
    ("F02", "末班地铁", 2),
    ("F03", "山那边", 3),
    ("F04", "镜中客", 4),
    ("F05", "夏日回路", 5),
    ("F06", "灯塔守夜人", 6),
    ("F07", "小满", 7),
    ("F08", "纸飞机", 8),
]

# id, 姓名, 评片上限
DEMO_JUDGES = [
    ("J1", "周岚", 3),
    ("J2", "陈默", 3),
    ("J3", "林可", 3),
    ("J4", "赵衡", 3),
    ("J5", "苏晓", 2),
    ("J6", "方远", 8),  # 退出者
]

# 可评片目
DEMO_ELIGIBILITY: dict[str, list[str]] = {
    "J1": ["F01", "F03", "F04", "F06"],
    "J2": ["F02", "F03", "F07", "F08"],
    "J3": ["F03", "F05", "F08"],
    "J4": ["F04", "F05", "F06"],
    "J5": ["F05", "F06", "F07", "F08"],
    "J6": ["F01", "F02", "F03", "F04", "F05", "F06", "F07", "F08"],
}

# 初始分工：(片, 评委, 已交评语 or None)，顺序即演示分工的指派顺序。
# 指派号不再硬编码：首次播种时台账为空，自然发 A-0001..A-0016；
# 重置后再次播种时，台账保留了历史轮次所有已发号，会从高水位之后发全新号。
DEMO_ASSIGNMENTS: list[tuple[str, str, dict | None]] = [
    ("F01", "J6", {
        "review_text": "影像克制而有力量，潮汐声与人物呼吸形成很好的节奏；结尾的留白尤其出色。建议入围。",
        "score": 88,
    }),
    ("F01", "J1", None),
    ("F02", "J6", {
        "review_text": "末班地铁的空间调度老练，冷暖光对比准确；中段略有冗余，整体完成度高。",
        "score": 91,
    }),
    ("F02", "J2", None),
    ("F03", "J6", None),
    ("F03", "J3", None),
    ("F04", "J6", None),
    ("F04", "J4", None),
    ("F05", "J6", None),
    ("F05", "J5", None),
    ("F06", "J6", None),
    ("F06", "J1", None),
    ("F07", "J6", None),
    ("F07", "J2", None),
    ("F08", "J6", None),
    ("F08", "J3", None),
]

EXITING_JUDGE_ID = "J6"


def seed_demo(conn: sqlite3.Connection) -> None:
    """在已持有写事务（或 autocommit 连接）上写入演示数据。

    指派号经 db.next_assignment_id 从永久台账发放：空库首播为 A-0001..A-0016；
    重置后再播则从历史高水位之后发全新号，绝不重发旧轮次用过的号。
    幂等性由调用方保证（仅在业务表为空时调用）。
    """
    from . import db

    round_id = db.get_current_round(conn)

    for fid, title, seq in DEMO_FILMS:
        conn.execute(
            "INSERT INTO films(id, title, seq) VALUES (?, ?, ?)",
            (fid, title, seq),
        )

    for jid, name, capacity in DEMO_JUDGES:
        conn.execute(
            "INSERT INTO judges(id, name, capacity, is_active) VALUES (?, ?, ?, 1)",
            (jid, name, capacity),
        )

    for jid, films in DEMO_ELIGIBILITY.items():
        for fid in films:
            conn.execute(
                "INSERT INTO judge_films(judge_id, film_id) VALUES (?, ?)",
                (jid, fid),
            )

    for fid, jid, review in DEMO_ASSIGNMENTS:
        aid = db.next_assignment_id(conn, round_id=round_id)
        if review is None:
            conn.execute(
                "INSERT INTO assignments(id, film_id, judge_id, status, round_id) "
                "VALUES (?, ?, ?, 'pending', ?)",
                (aid, fid, jid, round_id),
            )
        else:
            conn.execute(
                "INSERT INTO assignments("
                "id, film_id, judge_id, status, round_id, review_text, score, submitted_at"
                ") VALUES (?, ?, ?, 'submitted', ?, ?, ?, datetime('now'))",
                (aid, fid, jid, round_id, review["review_text"], review["score"]),
            )

    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('seed_version', 'demo-2') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )


def reset_to_demo(conn: sqlite3.Connection) -> None:
    """清空全部业务数据并在新一轮重新播种（在调用方事务内执行）。

    关键：指派号台账 assignment_ledger 与轮次 meta 不在清理范围内——
    历史轮次发过的号永久保留为“已用过”，新一轮播种只会发没用过的新号；
    旧轮次的分工与评语随 assignments 一并清除。整个过程在调用方的
    BEGIN IMMEDIATE 事务内，任何一步失败都会整体回滚，原分工、评语与
    指派号状态原样保留。
    """
    from . import db

    new_round = db.bump_current_round(conn)
    conn.execute("DELETE FROM assignments")
    conn.execute("DELETE FROM reassignments")
    conn.execute("DELETE FROM judge_films")
    conn.execute("DELETE FROM films")
    conn.execute("DELETE FROM judges")
    # 业务编号计数器随演示数据重置（R-/F-/J- 重新计数）；
    # 指派号计数器本就不再使用，清掉也无影响——指派号只认 assignment_ledger。
    conn.execute("DELETE FROM counters")
    conn.execute("DELETE FROM meta WHERE key='seed_version'")
    seed_demo(conn)
    return new_round
