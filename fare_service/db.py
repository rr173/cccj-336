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

-- 家庭预存交通钱包：只做服务端内部记账，不接支付/车载设备/登录。
-- 钱包不冗余存余额：可用余额/仍预留/净实付全部由 wallet_ledger 流水加总得到。
CREATE TABLE IF NOT EXISTS wallets (
    id              TEXT PRIMARY KEY,               -- 钱包编号
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wallet_members (
    -- 开户时确定；每人最多归属一个钱包（passenger_id 全局唯一）。
    wallet_id       TEXT NOT NULL REFERENCES wallets(id),
    passenger_id    TEXT NOT NULL PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS wallet_allowances (
    -- 预留乘车额度：发放时只可用可用余额；一笔额度只接受一笔报回。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id           TEXT NOT NULL REFERENCES wallets(id),
    passenger_id        TEXT NOT NULL,
    operator_id         TEXT NOT NULL,
    reserved_amount     INTEGER NOT NULL,          -- 预留金额（发放时从可用余额冻结）
    ride_start          TEXT NOT NULL,             -- 允许乘车时段起点（含）
    ride_end            TEXT NOT NULL,             -- 允许乘车时段终点（不含）
    report_deadline     TEXT NOT NULL,             -- 报回截止时刻（>= ride_end）
    status              TEXT NOT NULL,             -- reserved / used / cancelled / expired
    boarding_id         INTEGER REFERENCES boardings(id),  -- 报回成功后绑定的上车
    reported_at         TEXT,
    used_seq            INTEGER,                   -- 本钱包报回成功先后序号（FIFO 补缴排序）
    cancel_reason       TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_allowances_wallet
    ON wallet_allowances(wallet_id, id);
CREATE INDEX IF NOT EXISTS idx_allowances_status
    ON wallet_allowances(status, report_deadline);

CREATE TABLE IF NOT EXISTS wallet_ledger (
    -- 钱包流水：每条记录一类资金变动，delta_* 为带符号整数，便于加总守恒。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id           TEXT NOT NULL REFERENCES wallets(id),
    entry_type          TEXT NOT NULL,   -- recharge / grant / release_cancel / release_expire
                                         -- / report_settle / refund / arrears_pay
    amount_delta        INTEGER NOT NULL,             -- 可用余额变动（+ 入账 / - 出账）
    reserved_delta      INTEGER NOT NULL,             -- 预留总额变动（+ 冻结 / - 释放）
    paid_delta          INTEGER NOT NULL,             -- 累计净实付变动（+ 实付增加 / - 退款）
    allowance_id        INTEGER REFERENCES wallet_allowances(id),
    boarding_id         INTEGER REFERENCES boardings(id),
    payment_id          INTEGER,
    request_no          TEXT,
    note                TEXT NOT NULL,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_wallet
    ON wallet_ledger(wallet_id, id);

CREATE TABLE IF NOT EXISTS wallet_payments (
    -- 每笔报回上车一行：应扣随重算同步，已付=自预留抵扣+按报回顺序补缴。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    wallet_id           TEXT NOT NULL REFERENCES wallets(id),
    boarding_id         INTEGER NOT NULL UNIQUE REFERENCES boardings(id),
    allowance_id        INTEGER NOT NULL REFERENCES wallet_allowances(id),
    used_seq            INTEGER NOT NULL,             -- 报回成功先后（本钱包内唯一递增）
    due_amount          INTEGER NOT NULL,             -- 当前应扣（与 charges.net_charge 同步）
    paid_amount         INTEGER NOT NULL DEFAULT 0,   -- 已由钱包支付的金额
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_wallet_seq
    ON wallet_payments(wallet_id, used_seq);

CREATE TABLE IF NOT EXISTS idempotent_requests (
    -- 充值/发放/报回的请求号幂等：同号同内容返回原结果，同号改内容 409。
    request_no          TEXT PRIMARY KEY,
    scope               TEXT NOT NULL,                -- recharge / grant / report
    fingerprint         TEXT NOT NULL,                -- 规范化后的请求内容
    result_ref_id       INTEGER,                      -- 对应业务行 id（流水/额度等）
    created_at          TEXT NOT NULL
);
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
