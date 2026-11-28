"""SQLite 连接、表结构与并发控制。

并发模型：进程内用一把可重入锁把所有写操作串行化（SQLite 同一时刻也
只允许一个写者），每个写操作在一个事务内完成「改动原始上车 → 重算该
乘客计费 → 写净差 → 写/读日结」。这样两家公司同时补登、撤销或日结时，
乘客扣款与按运营方归集的应收总额始终对应，不会出现读到半截重算结果
的情况。多进程部署时应改为 WAL + BEGIN IMMEDIATE 或外部分布式锁。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import config

# 全局写锁：保证一次请求内的「写原始数据 + 重算 + 写调整记录」原子可见。
write_lock = threading.RLock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS boardings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no        TEXT NOT NULL UNIQUE,          -- 唯一刷卡号
    passenger_id   TEXT NOT NULL,
    operator_id    TEXT NOT NULL,
    line_id        TEXT NOT NULL,
    boarded_at     TEXT NOT NULL,                 -- ISO8601 当地日期时刻
    full_fare      INTEGER NOT NULL,
    is_revoked     INTEGER NOT NULL DEFAULT 0,    -- 1 = 已撤销（误记）
    revoke_reason  TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS charges (
    -- 每个未撤销上车一行，重算时整乘客整日期重建
    boarding_id     INTEGER PRIMARY KEY REFERENCES boardings(id),
    passenger_id    TEXT NOT NULL,
    local_date      TEXT NOT NULL,
    operator_id     TEXT NOT NULL,
    group_seq       INTEGER NOT NULL,             -- 当日换乘组序号（从 1 起）
    position_in_group INTEGER NOT NULL,           -- 组内序号（从 1 起）
    gross_charge    INTEGER NOT NULL,             -- 上限前的组内应收
    net_charge      INTEGER NOT NULL,             -- 日上限顺序扣减后的实际应收
    capped          INTEGER NOT NULL              -- 是否被日上限截断
);
CREATE INDEX IF NOT EXISTS idx_charges_passenger_date
    ON charges(passenger_id, local_date);
CREATE INDEX IF NOT EXISTS idx_charges_operator
    ON charges(operator_id);

CREATE TABLE IF NOT EXISTS adjustments (
    -- 每次补登/撤销给乘客带来的净差（乘客视角，正数=多扣）
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    passenger_id    TEXT NOT NULL,
    change_type     TEXT NOT NULL,                -- late_report / revoke / retransmit / revoke_idempotent
    boarding_id     INTEGER REFERENCES boardings(id),
    card_no         TEXT,
    reason          TEXT NOT NULL,
    net_delta       INTEGER NOT NULL,
    before_total    INTEGER NOT NULL,
    after_total     INTEGER NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_adjustments_passenger
    ON adjustments(passenger_id, created_at);

CREATE TABLE IF NOT EXISTS settlements (
    -- 运营方日结，一旦出具即不可修改、不可删除。
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_id     TEXT NOT NULL,
    business_date   TEXT NOT NULL,
    settlement_type TEXT NOT NULL,                -- base（首次基础）/ supplement（补差）
    current_receivable INTEGER NOT NULL,          -- 出具时该方当前全部应收
    signed_base     INTEGER NOT NULL,             -- 出具时累计已签基础
    signed_supplement INTEGER NOT NULL,           -- 出具时累计已签补差
    amount          INTEGER NOT NULL,             -- 本次实际签署（可为负）
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_settlements_operator
    ON settlements(operator_id, id);
"""


def connect(database: str | None = None) -> sqlite3.Connection:
    path = database or config.sqlite_path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL 让读不阻塞写；配合进程内写锁串行化所有写事务。
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """在全局写锁保护下执行一个写事务。"""
    with write_lock:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
