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

# sqlite3.Connection 既不能挂自定义属性也不能弱引用，用 id() 做键记录
# 每个连接的事务嵌套深度（服务内连接长生命周期，条目量与连接数同阶）。
_tx_depths: dict[int, int] = {}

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

-- ============================================================ 接驳车拼车调度
-- 每个调度批次属于一个运营方与一条线路，含一条双向走廊（站点按顺序排列，
-- 相邻站间给定正整数行驶分钟数）。规划只描述「后续停站动作」，真实进度只
-- 由司机确认推进；已确认事实在重排时作为不可回滚的起点。
CREATE TABLE IF NOT EXISTS shuttle_batches (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_id         TEXT NOT NULL,
    line_id             TEXT NOT NULL,
    stations_json       TEXT NOT NULL,                -- 站点编号列表（按走廊顺序）
    travel_minutes_json TEXT NOT NULL,                -- 相邻站行驶分钟（正整数，长度=站点数-1）
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shuttle_vehicles (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES shuttle_batches(id),
    vehicle_code        TEXT NOT NULL,                -- 批次内车辆标识
    capacity            INTEGER NOT NULL,             -- 载客上限（正整数）
    start_station_index INTEGER NOT NULL,             -- 起始站下标
    available_from      TEXT NOT NULL,                -- 可出发时刻 ISO8601
    UNIQUE(batch_id, vehicle_code)
);

CREATE TABLE IF NOT EXISTS shuttle_orders (
    -- 一笔订单 = 一位乘客的一段行程。发单顺序由自增 id 固定。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES shuttle_batches(id),
    passenger_id        TEXT NOT NULL,
    card_no             TEXT NOT NULL UNIQUE,         -- 唯一刷卡号（与票款 boardings 对齐）
    origin_index        INTEGER NOT NULL,
    destination_index   INTEGER NOT NULL,
    pickup_start        TEXT NOT NULL,                -- 允许接客闭区间起点（含）
    pickup_end          TEXT NOT NULL,                -- 允许接客闭区间终点（含）
    latest_dropoff      TEXT NOT NULL,                -- 最晚送达时刻
    full_fare           INTEGER NOT NULL,             -- 该次全价
    status              TEXT NOT NULL,                -- pending/scheduled/onboard/delivered/cancelled
    boarding_id         INTEGER REFERENCES boardings(id),  -- 接客确认后写入原票款系统的上车
    scheduled_vehicle_id INTEGER,                     -- 当前方案安排的车辆（未安排为 NULL）
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shuttle_orders_batch
    ON shuttle_orders(batch_id, id);

CREATE TABLE IF NOT EXISTS shuttle_plans (
    -- 每次（重新）规划生成一个新版本；同一批次至多一个 active 方案。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES shuttle_batches(id),
    version             INTEGER NOT NULL,
    is_active           INTEGER NOT NULL,             -- 1 = 当前方案
    feasible            INTEGER NOT NULL,             -- 1 = 找到可行方案
    note                TEXT,                         -- 不可行原因/规划说明
    created_at          TEXT NOT NULL,
    UNIQUE(batch_id, version)
);
CREATE INDEX IF NOT EXISTS idx_shuttle_plans_batch
    ON shuttle_plans(batch_id, id);

CREATE TABLE IF NOT EXISTS shuttle_plan_actions (
    -- 方案中每辆车的后续停站动作，按 seq 从 0 递增；确认按 seq 顺序推进。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id             INTEGER NOT NULL REFERENCES shuttle_plans(id),
    vehicle_id          INTEGER NOT NULL REFERENCES shuttle_vehicles(id),
    seq                 INTEGER NOT NULL,
    station_index       INTEGER NOT NULL,
    action_time         TEXT NOT NULL,                -- 方案时刻（服务以此记到站）
    action_type         TEXT NOT NULL,                -- pickup / dropoff
    order_id            INTEGER NOT NULL REFERENCES shuttle_orders(id),
    UNIQUE(plan_id, vehicle_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_plan_actions_plan_vehicle
    ON shuttle_plan_actions(plan_id, vehicle_id, seq);

CREATE TABLE IF NOT EXISTS shuttle_confirmations (
    -- 司机确认事实：永久保留。idempotency_key 唯一保证相同确认重试返回同一次。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES shuttle_batches(id),
    vehicle_id          INTEGER NOT NULL REFERENCES shuttle_vehicles(id),
    plan_id             INTEGER NOT NULL REFERENCES shuttle_plans(id),
    action_id           INTEGER NOT NULL REFERENCES shuttle_plan_actions(id),
    order_id            INTEGER NOT NULL REFERENCES shuttle_orders(id),
    action_type         TEXT NOT NULL,                -- pickup / dropoff
    station_index       INTEGER NOT NULL,
    planned_time        TEXT NOT NULL,                -- 方案时刻（服务以此记到站/乘车时刻）
    confirmed_at        TEXT NOT NULL,                -- 司机确认的真实墙钟时刻
    idempotency_key     TEXT NOT NULL UNIQUE,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_confirmations_vehicle
    ON shuttle_confirmations(vehicle_id, id);

-- ============================================================ 票款复核单
-- 客服按「乘客 + 当地日期」开案，把当日未撤销上车的账务明细固化为版本，
-- 由该版明细中出现的运营方分别会签；收齐会签后客服对当前有效版出单。
-- 复核单只记录各方认可的账务事实，不改 charges / settlements / 钱包任何账。
CREATE TABLE IF NOT EXISTS review_cases (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    passenger_id    TEXT NOT NULL,
    local_date      TEXT NOT NULL,                 -- YYYY-MM-DD（乘客当地日期）
    status          TEXT NOT NULL,                 -- open（未结案）/ closed（已出单）
    created_at      TEXT NOT NULL,
    closed_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_cases_passenger
    ON review_cases(passenger_id, local_date, status);

CREATE TABLE IF NOT EXISTS review_versions (
    -- 每版依据生成即固定：items 与 fingerprint 此后不再改写。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id             INTEGER NOT NULL REFERENCES review_cases(id),
    version_no          INTEGER NOT NULL,          -- 案内递增（从 1 起）
    status              TEXT NOT NULL,             -- active / invalidated / issued
    fingerprint         TEXT NOT NULL,             -- 生成时明细的规范化指纹
    created_at          TEXT NOT NULL,
    invalidated_at      TEXT,
    invalidation_reason TEXT,
    UNIQUE(case_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_review_versions_case
    ON review_versions(case_id, version_no);

CREATE TABLE IF NOT EXISTS review_version_items (
    -- 依据快照：逐笔上车的刷卡号、运营方、线路、上车时刻与当前应扣；
    -- 家庭钱包报回的票款另存实付与欠款（普通上车两列为 NULL）。
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id          INTEGER NOT NULL REFERENCES review_versions(id),
    boarding_id         INTEGER NOT NULL,
    card_no             TEXT NOT NULL,
    operator_id         TEXT NOT NULL,
    line_id             TEXT NOT NULL,
    boarded_at          TEXT NOT NULL,
    due_amount          INTEGER NOT NULL,
    is_wallet_reported  INTEGER NOT NULL DEFAULT 0,
    paid_amount         INTEGER,
    outstanding_amount  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_review_items_version
    ON review_version_items(version_id, id);
CREATE INDEX IF NOT EXISTS idx_review_items_operator
    ON review_version_items(version_id, operator_id);

CREATE TABLE IF NOT EXISTS review_signatures (
    -- 同一运营方对同一版本重复会签只保留一次（唯一约束）。
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id      INTEGER NOT NULL REFERENCES review_versions(id),
    operator_id     TEXT NOT NULL,
    signed_at       TEXT NOT NULL,
    UNIQUE(version_id, operator_id)
);
CREATE INDEX IF NOT EXISTS idx_review_signatures_version
    ON review_signatures(version_id, id);

CREATE TABLE IF NOT EXISTS review_sheets (
    -- 已出复核单：一案一单，永久保留。version_id 指向不可变快照。
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id         INTEGER NOT NULL REFERENCES review_cases(id),
    version_id      INTEGER NOT NULL UNIQUE REFERENCES review_versions(id),
    passenger_id    TEXT NOT NULL,
    local_date      TEXT NOT NULL,
    total_due       INTEGER NOT NULL,
    issued_at       TEXT NOT NULL,
    UNIQUE(case_id)
);
CREATE INDEX IF NOT EXISTS idx_review_sheets_passenger
    ON review_sheets(passenger_id, local_date);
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
    """在全局写锁保护下执行一个写事务。

    事务可重入嵌套（配合可重入的 :data:`write_lock`）：只有最外层退出时
    才真正 commit / rollback，内层仅传递异常，避免「内层视图查询提前提交
    外层尚未完成的改动」。
    """
    key = id(conn)
    depth = _tx_depths.get(key, 0)
    with write_lock:
        _tx_depths[key] = depth + 1
        try:
            yield conn
            if depth == 0:
                conn.commit()
        except Exception:
            if depth == 0:
                conn.rollback()
            raise
        finally:
            if depth == 0:
                _tx_depths.pop(key, None)
            else:
                _tx_depths[key] = depth
