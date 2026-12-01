"""SQLite 持久层：schema、连接/事务、状态快照读取、编号生成。"""

from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config
from .solver import AssignmentRow, FestivalState

ASSIGNMENT_PREFIX = "A"
ASSIGNMENT_WIDTH = 4
CURRENT_ROUND_KEY = "current_round"

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS films (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    seq        INTEGER NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS judges (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    capacity   INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 30),
    is_active  INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 各人的可评片目（多对多）。
CREATE TABLE IF NOT EXISTS judge_films (
    judge_id TEXT NOT NULL REFERENCES judges(id) ON DELETE CASCADE,
    film_id  TEXT NOT NULL REFERENCES films(id)  ON DELETE CASCADE,
    PRIMARY KEY (judge_id, film_id)
);

-- 分工指派（指派号即 assignments.id，凭它交评语）。
-- round_id：该指派所属的“演示轮次”；管理员每重置一次轮次 +1。
-- 评语只能写进指派原属轮次的行（重置后旧行已删除，旧号只能在台账里查到）。
CREATE TABLE IF NOT EXISTS assignments (
    id              TEXT PRIMARY KEY,
    film_id         TEXT NOT NULL REFERENCES films(id),
    judge_id        TEXT NOT NULL REFERENCES judges(id),
    status          TEXT NOT NULL CHECK (status IN ('pending','submitted','revoked')),
    round_id        INTEGER,
    review_text     TEXT,
    score           INTEGER CHECK (score IS NULL OR (score BETWEEN 0 AND 100)),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    submitted_at    TEXT,
    revoked_at      TEXT,
    revoke_reason   TEXT,
    reassignment_id TEXT
);

-- 同一 (片, 评委) 同时至多一条“有效”指派（pending/submitted）；
-- 撤销后旧行保留为历史，新指派可用新号再次建立。
CREATE UNIQUE INDEX IF NOT EXISTS ux_assignments_active_pair
    ON assignments (film_id, judge_id) WHERE status IN ('pending','submitted');

CREATE INDEX IF NOT EXISTS ix_assignments_film  ON assignments(film_id);
CREATE INDEX IF NOT EXISTS ix_assignments_judge ON assignments(judge_id);
CREATE INDEX IF NOT EXISTS ix_assignments_status ON assignments(status);

CREATE TABLE IF NOT EXISTS reassignments (
    id                   TEXT PRIMARY KEY,
    exiting_judge_id     TEXT NOT NULL,
    status               TEXT NOT NULL CHECK (status IN ('applied','infeasible')),
    reason               TEXT,
    revoked_exiting      INTEGER NOT NULL DEFAULT 0,
    revoked_incumbent    INTEGER NOT NULL DEFAULT 0,
    created_new          INTEGER NOT NULL DEFAULT 0,
    plan_json            TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    next INTEGER NOT NULL
);

-- 指派号台账：只要发过的指派号就永久登记，重置演示也不清除。
-- seq 单调递增，发号只取 max(seq)+1，因此任何历史轮次用过的号都不会再发；
-- 重置后 assignments 里的旧行被清空，但台账保留这些号作为“已用过”的墓碑，
-- 交评语时凭它区分“从未发过（404）”与“重置前发过、随轮次作废（410）”。
CREATE TABLE IF NOT EXISTS assignment_ledger (
    seq         INTEGER PRIMARY KEY,
    assignment_id TEXT NOT NULL UNIQUE,
    round_id    INTEGER NOT NULL,
    issued_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = str(db_path or config.DB_PATH)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def immediate_tx(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """串行化写事务：BEGIN IMMEDIATE 立即取写锁。

    评语提交与改派都走这里，保证“先交成的任务”不会被改派撤掉：
    若评语先提交，改派事务读到的就是 submitted 固定边；
    若改派先提交，评语的条件 UPDATE 会在已撤销行上命中 0 行并得到 410。
    """
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：只读/普通请求连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: str | Path | None = None, seed: bool | None = None) -> None:
    """建表；库为空且允许播种时写入演示数据；并对升级库做一次性迁移。"""
    do_seed = config.SEED_DEMO if seed is None else seed
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )
        _migrate_legacy_db(conn)
        if do_seed:
            count = conn.execute("SELECT COUNT(*) AS c FROM judges").fetchone()["c"]
            if count == 0:
                from .seed import seed_demo

                seed_demo(conn)
    finally:
        conn.close()


def _migrate_legacy_db(conn: sqlite3.Connection) -> None:
    """升级旧版库：补 round_id 列、回填指派号台账。

    旧库（v1）里已经发过的号、以及旧 counters 计数器已经预占的号，
    一律视为“已用过”：全部登记进台账，升级后发号从其高水位之后继续，
    绝不再发这些号。已有指派行原样保留、状态不动，round_id 归到第 1 轮。
    """
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(assignments)").fetchall()}
    if "round_id" not in cols:
        conn.execute("ALTER TABLE assignments ADD COLUMN round_id INTEGER")

    ledger_rows = conn.execute("SELECT COUNT(*) AS c FROM assignment_ledger").fetchone()["c"]
    if ledger_rows > 0:
        # 已迁移过（或新库已播种）：仅保证老行的 round_id 有值。
        conn.execute("UPDATE assignments SET round_id=1 WHERE round_id IS NULL")
        return

    # 1) 现有指派行：按号登记，round 取该行轮次（老行统一第 1 轮）。
    max_seq = 0
    for r in conn.execute("SELECT id FROM assignments ORDER BY id").fetchall():
        seq = _seq_from_assignment_id(r["id"])
        if seq is None:
            continue
        max_seq = max(max_seq, seq)
        conn.execute(
            "INSERT OR IGNORE INTO assignment_ledger(seq, assignment_id, round_id) "
            "VALUES (?, ?, 1)",
            (seq, r["id"]),
        )
        conn.execute("UPDATE assignments SET round_id=1 WHERE id=? AND round_id IS NULL", (r["id"],))

    # 2) 旧 counters('assignment') 的高水位：计数器预占但还没落成行的号也算已用过。
    row = conn.execute("SELECT next FROM counters WHERE name='assignment'").fetchone()
    if row is not None:
        max_seq = max(max_seq, int(row["next"]))

    # 补齐中间空号（计数器跳过、但从未建过行的号同样不可再发）。
    for seq in range(1, max_seq + 1):
        conn.execute(
            "INSERT OR IGNORE INTO assignment_ledger(seq, assignment_id, round_id) "
            "VALUES (?, ?, 1)",
            (seq, f"{ASSIGNMENT_PREFIX}-{seq:0{ASSIGNMENT_WIDTH}d}"),
        )

    if conn.execute("SELECT 1 FROM meta WHERE key=?", (CURRENT_ROUND_KEY,)).fetchone() is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO NOTHING",
            (CURRENT_ROUND_KEY,),
        )


def get_current_round(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (CURRENT_ROUND_KEY,)).fetchone()
    return int(row["value"]) if row is not None else 1


def bump_current_round(conn: sqlite3.Connection) -> int:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, '2') "
        "ON CONFLICT(key) DO UPDATE SET value = CAST(meta.value AS INTEGER) + 1",
        (CURRENT_ROUND_KEY,),
    )
    return get_current_round(conn)


def _seq_from_assignment_id(assignment_id: str) -> int | None:
    m = re.fullmatch(rf"{ASSIGNMENT_PREFIX}-(\d+)", assignment_id or "")
    return int(m.group(1)) if m else None


def next_assignment_id(conn: sqlite3.Connection, round_id: int | None = None) -> str:
    """发一个从未用过的指派号，并在永久台账登记。

    序号只从台账 max(seq)+1 取得，与 assignments 当前内容无关——
    重置清空业务表后也不会重发历史轮次的号。
    """
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM assignment_ledger").fetchone()
    seq = int(row["n"])
    aid = f"{ASSIGNMENT_PREFIX}-{seq:0{ASSIGNMENT_WIDTH}d}"
    if round_id is None:
        round_id = get_current_round(conn)
    conn.execute(
        "INSERT INTO assignment_ledger(seq, assignment_id, round_id) VALUES (?, ?, ?)",
        (seq, aid, round_id),
    )
    return aid


def assignment_was_issued(conn: sqlite3.Connection, assignment_id: str) -> bool:
    """该指派号历史上是否发过（含已被重置清掉的旧轮次号）。"""
    return conn.execute(
        "SELECT 1 FROM assignment_ledger WHERE assignment_id=?", (assignment_id,)
    ).fetchone() is not None


def next_id(conn: sqlite3.Connection, counter: str, prefix: str, width: int = 4) -> str:
    """在已持有写事务的连接上分配单调编号，如 F-0001 / R-001。

    注意：指派号（A-xxxx）不走这里，统一走 next_assignment_id 的永久台账，
    以保证重置演示后旧号不重发。
    """
    conn.execute(
        "INSERT INTO counters(name, next) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET next = next + 1",
        (counter,),
    )
    n = conn.execute("SELECT next FROM counters WHERE name=?", (counter,)).fetchone()[0]
    return f"{prefix}-{n:0{width}d}"


def load_state(conn: sqlite3.Connection) -> FestivalState:
    films = [
        {"id": r["id"], "title": r["title"], "seq": r["seq"]}
        for r in conn.execute("SELECT id, title, seq FROM films ORDER BY seq, id")
    ]
    judges = [
        {
            "id": r["id"],
            "name": r["name"],
            "capacity": r["capacity"],
            "is_active": r["is_active"],
        }
        for r in conn.execute("SELECT id, name, capacity, is_active FROM judges ORDER BY id")
    ]
    eligibility: dict[str, set[str]] = {j["id"]: set() for j in judges}
    for r in conn.execute("SELECT judge_id, film_id FROM judge_films"):
        eligibility.setdefault(r["judge_id"], set()).add(r["film_id"])

    assignments = [
        AssignmentRow(
            id=r["id"],
            film_id=r["film_id"],
            judge_id=r["judge_id"],
            status=r["status"],
            review_text=r["review_text"],
            score=r["score"],
            submitted_at=r["submitted_at"],
        )
        for r in conn.execute("SELECT * FROM assignments ORDER BY created_at, id")
    ]
    return FestivalState(films=films, judges=judges, eligibility=eligibility, assignments=assignments)


def assignment_to_dict(r: sqlite3.Row | dict) -> dict:
    keys = (
        "id", "film_id", "judge_id", "status", "round_id", "review_text", "score",
        "created_at", "submitted_at", "revoked_at", "revoke_reason", "reassignment_id",
    )
    return {k: r[k] for k in keys}
