"""SQLite 持久化层：轨道目录、列车车位、通行牌、操作事件。

设计要点
--------
* 每个请求/服务调用各自打开连接，短事务；写操作一律 ``BEGIN IMMEDIATE``，
  配合 ``busy_timeout`` 与 WAL，保证两端同时领牌时的占用核对串行且正确。
* 同一列车只允许一张在途牌，除服务层检查外，还用 SQLite 部分唯一索引兜底。
* 到达确认后不删除牌，只把状态置为 ``arrived``，因此旧回执可反复重交、可审计。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

# 轨道目录（与 railway.CATALOG 保持同一份编码；这里落库供界面/查询使用）
TRACK_SEED: list[tuple[str, str, str, str]] = [
    # code, name, kind(parking|single|passing), end(west|middle|east)
    ("W1", "西端一股停车轨", "parking", "west"),
    ("W2", "西端二股停车轨", "parking", "west"),
    ("SW", "西单线区间", "single", "west"),
    ("M1", "会让站一股", "passing", "middle"),
    ("M2", "会让站二股", "passing", "middle"),
    ("SE", "东单线区间", "single", "east"),
    ("E1", "东端一股停车轨", "parking", "east"),
    ("E2", "东端二股停车轨", "parking", "east"),
]

# 标准演示局面：西端两股停两列车（含一列为争用单线的配角），
# 东端一股停一列车，东端二股留空作为对开换端后的停靠位。
SEED_TRAINS: list[tuple[str, str, str]] = [
    ("T01", "展车·甲（东风号）", "W1"),
    ("T02", "展车·乙（建设号）", "W2"),
    ("T03", "展车·丙（上游号）", "E1"),
]

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS tracks (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('parking','single','passing')),
    end_side TEXT NOT NULL CHECK (end_side IN ('west','middle','east'))
);

CREATE TABLE IF NOT EXISTS trains (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    position TEXT NOT NULL REFERENCES tracks(code)
);

CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_no TEXT NOT NULL UNIQUE,          -- 通行牌号，如 TP-20261204-0001
    receipt_no TEXT NOT NULL UNIQUE,        -- 到达回执号，如 RC-20261204-0001
    train_code TEXT NOT NULL REFERENCES trains(code),
    mode TEXT NOT NULL CHECK (mode IN ('direct','leg')),
    leg_dir TEXT NOT NULL,                  -- WE/EW/WM/MW/EM/ME
    mode_label TEXT NOT NULL,
    origin_code TEXT NOT NULL REFERENCES tracks(code),
    destination_code TEXT NOT NULL REFERENCES tracks(code),
    meeting_code TEXT,                      -- 本程使用的会让股（直达与换领段都记录）
    route_json TEXT NOT NULL,               -- 有序经过的全部轨道编码
    resources_json TEXT NOT NULL,           -- 发牌后留住的全部资源（= route）
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','arrived')),
    seq INTEGER NOT NULL,
    issued_at TEXT NOT NULL,
    arrived_at TEXT,
    -- 到达确认的单调次序：同一秒内的多张牌也按“确认先后”归档排序（001 迁移补齐）
    arrived_seq INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 同一列车至多一张在途牌（数据库级兜底，防并发/重复提交穿透）
CREATE UNIQUE INDEX IF NOT EXISTS ux_tokens_active_train
    ON tokens(train_code) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    action TEXT NOT NULL,
    token_no TEXT,
    train_code TEXT,
    detail_json TEXT
);
"""

# 牌簿归档按“确认先后”排序需要的索引；老库先补列再由 init_db 建索引。
ARRIVED_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS ix_tokens_arrived
    ON tokens(status, arrived_seq)
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """向后兼容旧库：补 arrived_seq 列并按 arrived_at/id 一次性回填。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(tokens)")}
    if "arrived_seq" not in columns:
        conn.execute("ALTER TABLE tokens ADD COLUMN arrived_seq INTEGER")
        # 旧数据没有逐次确认序号：同一秒内按牌 id 近似还原确认先后，之后新确认的
        # 牌从 MAX(arrived_seq)+1 继续递增，仍保证“最新确认在前”。
        conn.execute(
            """
            UPDATE tokens SET arrived_seq = (
                SELECT COUNT(*) FROM tokens AS o
                WHERE o.status = 'arrived'
                  AND (COALESCE(o.arrived_at,'') < COALESCE(tokens.arrived_at,'')
                       OR (COALESCE(o.arrived_at,'') = COALESCE(tokens.arrived_at,'')
                           AND o.id <= tokens.id))
            ) WHERE status = 'arrived'
            """
        )
    conn.execute(ARRIVED_INDEX_SQL)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开一个启用外键与忙等的 SQLite 连接（autocommit，事务由调用方显式开启）。"""
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str | Path) -> None:
    """建表并写入轨道目录与初始列车（幂等）；旧库自动补 ``arrived_seq``。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.executemany(
            "INSERT OR IGNORE INTO tracks(code,name,kind,end_side) VALUES (?,?,?,?)",
            TRACK_SEED,
        )
        conn.commit()
        count = conn.execute("SELECT COUNT(*) AS c FROM trains").fetchone()["c"]
        if count == 0:
            conn.executemany(
                "INSERT INTO trains(code,name,position) VALUES (?,?,?)",
                SEED_TRAINS,
            )
            conn.execute(
                "INSERT INTO events(action,detail_json) VALUES ('seed',?)",
                (json.dumps({"trains": [t[0] for t in SEED_TRAINS]}, ensure_ascii=False),),
            )
            conn.commit()
    finally:
        conn.close()


def reset_database(db_path: str | Path) -> dict[str, Any]:
    """清空牌簿/事件并把列车恢复到标准初始车位（演示与自测用）。"""
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM events")
        conn.execute("DELETE FROM tokens")
        conn.execute("DELETE FROM trains")
        conn.executemany(
            "INSERT INTO trains(code,name,position) VALUES (?,?,?)",
            SEED_TRAINS,
        )
        conn.execute(
            "INSERT INTO events(action,detail_json) VALUES ('reset',?)",
            (json.dumps({"seed_trains": [t[0] for t in SEED_TRAINS]}, ensure_ascii=False),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"reset": True, "seed_trains": [t[0] for t in SEED_TRAINS]}
