"""家庭预存交通钱包：额度预留、报回抵扣、欠款追缴与钱包守恒。

业务要点（只做服务端内部记账，不接支付/车载设备/登录）：

- 钱包成员开户时确定，每人最多归属一个钱包；普通上车不从钱包扣款，但仍
  参与原有换乘计价和日上限。
- 额度发放只能用钱包可用余额；未用额度可取消、到达报回截止时刻自动失效，
  两者都释放预留。
- 运营方在截止前可凭额度编号报回一笔有效上车（即使乘车时段已过，只要实际
  乘车时刻落在 [ride_start, ride_end) 内且成员、运营方一致）；一笔额度只
  接受一笔上车，不能认领已在系统中的刷卡。
- 报回成功后按原规则计价，先用该额度的预留抵扣当时应扣，剩余预留释放；
  预留不足的部分成为该笔未付票款（欠款）。
- 以后补登/撤销/其他报回导致重算时：已付超过当前应扣的部分退回钱包，未付
  金额以「当前应扣 − 已付」为准，撤销视为应扣归零。一次操作确定全部受影响
  票款及退款后，再把可用余额按报回成功的先后顺序补缴欠款，未付清可部分补缴。
- 充值、取消、到期释放同样按上述顺序参与补缴；未报回额度的预留不得用于
  其他扣款。
- 充值与发放的同请求号、同内容重试不重复记账；同号改内容拒绝。报回的相同
  重试（含截止后）仍认作同一次；改内容或换刷卡号不算重试。

所有写操作都在 :func:`fare_service.db.transaction` 的全局写锁事务内执行；
报回/改价涉及的上车、票款与钱包结果在同一事务内一起生效，拒绝的报回不会
留下任何上车或扣款。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from . import engine, review
from .db import transaction
from .models import (
    AllowanceCancelIn,
    AllowanceGrantIn,
    AllowanceReportIn,
    RechargeIn,
    WalletOpenIn,
)

# 额度生命周期状态。
STATUS_RESERVED = "reserved"
STATUS_USED = "used"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"
ACTIVE_STATUSES = (STATUS_RESERVED,)
TERMINAL_STATUSES = (STATUS_USED, STATUS_CANCELLED, STATUS_EXPIRED)


def _now() -> datetime:
    return datetime.now()


# ---------------------------------------------------------------- 基础工具

def _wallet_row(conn, wallet_id: str):
    row = conn.execute("SELECT * FROM wallets WHERE id = ?", (wallet_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="钱包不存在")
    return row


def _ledger_totals(conn, wallet_id: str) -> tuple[int, int, int]:
    """从流水加总 (可用余额变动, 预留变动, 净实付变动)。"""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(amount_delta), 0)   AS amt,
               COALESCE(SUM(reserved_delta), 0) AS rsv,
               COALESCE(SUM(paid_delta), 0)     AS paid
          FROM wallet_ledger
         WHERE wallet_id = ?
        """,
        (wallet_id,),
    ).fetchone()
    return int(row["amt"]), int(row["rsv"]), int(row["paid"])


def _available_balance(conn, wallet_id: str) -> int:
    """可用余额 = 流水里所有可用余额变动（amount_delta）之和。

    发放时 amount_delta 已扣减、取消/到期/报回释放时已加回、补缴与退款也
    直接记在 amount_delta 上，因此直接加总即为当前可用余额。
    """
    amt, _, _ = _ledger_totals(conn, wallet_id)
    return amt


def _reserved_total(conn, wallet_id: str) -> int:
    _, rsv, _ = _ledger_totals(conn, wallet_id)
    return rsv


def _net_paid_total(conn, wallet_id: str) -> int:
    _, _, paid = _ledger_totals(conn, wallet_id)
    return paid


def _insert_ledger(
    conn,
    *,
    wallet_id: str,
    entry_type: str,
    amount_delta: int,
    reserved_delta: int,
    paid_delta: int,
    note: str,
    allowance_id: int | None = None,
    boarding_id: int | None = None,
    payment_id: int | None = None,
    request_no: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO wallet_ledger
            (wallet_id, entry_type, amount_delta, reserved_delta, paid_delta,
             allowance_id, boarding_id, payment_id, request_no, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            wallet_id,
            entry_type,
            amount_delta,
            reserved_delta,
            paid_delta,
            allowance_id,
            boarding_id,
            payment_id,
            request_no,
            note,
            _now().isoformat(),
        ),
    )
    return int(cur.lastrowid)


def _fingerprint(scope: str, payload: dict[str, Any]) -> str:
    """规范化请求内容：键排序后的 JSON，datatime 统一为 ISO 字符串。"""
    normalized = {k: (v.isoformat() if isinstance(v, datetime) else v)
                  for k, v in sorted(payload.items())}
    return scope + "|" + json.dumps(normalized, ensure_ascii=False, sort_keys=True)


def _find_request(conn, request_no: str):
    return conn.execute(
        "SELECT * FROM idempotent_requests WHERE request_no = ?", (request_no,)
    ).fetchone()


def _save_request(conn, *, request_no: str, scope: str, fingerprint: str,
                  result_ref_id: int | None) -> None:
    conn.execute(
        """
        INSERT INTO idempotent_requests
            (request_no, scope, fingerprint, result_ref_id, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (request_no, scope, fingerprint, result_ref_id, _now().isoformat()),
    )


def _check_request(conn, *, request_no: str, scope: str, fingerprint: str) -> Any | None:
    """命中请求号时：同内容返回既有行（调用方做幂等响应），改内容直接 409。"""
    existing = _find_request(conn, request_no)
    if existing is None:
        return None
    if existing["fingerprint"] != fingerprint:
        raise HTTPException(
            status_code=409,
            detail=(
                f"请求号 {request_no} 已用于{existing['scope']}且内容不同："
                "同请求号改内容或跨用途复用均被拒绝"
            ),
        )
    return existing


def _next_used_seq(conn, wallet_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(used_seq), 0) AS s FROM wallet_payments WHERE wallet_id = ?",
        (wallet_id,),
    ).fetchone()
    return int(row["s"]) + 1


# ---------------------------------------------------------------- 到期处理

def expire_allowances(conn, wallet_id: str | None = None) -> int:
    """把已到报回截止时刻仍处于 reserved 的额度置为 expired 并释放预留。

    惰性到期：任何钱包写操作与查询前先跑一遍，保证「仍预留」与可用余额
    不包含已失效额度。返回处理的额度数。
    """
    now_iso = _now().isoformat()
    sql = (
        "SELECT * FROM wallet_allowances WHERE status = ? AND report_deadline <= ?"
    )
    params: tuple[Any, ...] = (STATUS_RESERVED, now_iso)
    if wallet_id is not None:
        sql += " AND wallet_id = ?"
        params = (STATUS_RESERVED, now_iso, wallet_id)
    rows = conn.execute(sql, params).fetchall()

    for row in rows:
        conn.execute(
            "UPDATE wallet_allowances SET status = ?, updated_at = ? WHERE id = ?",
            (STATUS_EXPIRED, now_iso, row["id"]),
        )
        _insert_ledger(
            conn,
            wallet_id=row["wallet_id"],
            entry_type="release_expire",
            amount_delta=row["reserved_amount"],
            reserved_delta=-row["reserved_amount"],
            paid_delta=0,
            allowance_id=row["id"],
            note=(
                f"额度 {row['id']} 到达报回截止时刻 {row['report_deadline']} "
                f"未报回，预留 {row['reserved_amount']} 失效释放"
            ),
        )
    if rows:
        # 到期释放也按报回成功先后顺序补缴欠款。
        for wallet in {r["wallet_id"] for r in rows}:
            _sweep_arrears(conn, wallet)
            # 补缴可能改变报回票款实付，联动其成员未结案的复核依据。
            review.after_wallet_change(conn, wallet)
    return len(rows)


# ---------------------------------------------------------------- 开户与充值

def open_wallet(conn, payload: WalletOpenIn) -> dict[str, Any]:
    wallet_id = "W" + uuid.uuid4().hex
    now_iso = _now().isoformat()
    with transaction(conn):
        # 每人最多归属一个钱包。
        placeholders = ",".join("?" for _ in payload.member_ids)
        dup = conn.execute(
            f"SELECT passenger_id FROM wallet_members "
            f"WHERE passenger_id IN ({placeholders})",
            payload.member_ids,
        ).fetchall()
        if dup:
            raise HTTPException(
                status_code=409,
                detail="以下成员已归属其他钱包："
                + "、".join(r["passenger_id"] for r in dup),
            )
        conn.execute(
            "INSERT INTO wallets (id, created_at) VALUES (?, ?)",
            (wallet_id, now_iso),
        )
        conn.executemany(
            "INSERT INTO wallet_members (wallet_id, passenger_id) VALUES (?, ?)",
            [(wallet_id, pid) for pid in payload.member_ids],
        )
        return {
            "wallet_id": wallet_id,
            "member_ids": list(payload.member_ids),
            "available_balance": 0,
            "reserved_total": 0,
            "created_at": datetime.fromisoformat(now_iso),
        }


def recharge(conn, payload: RechargeIn) -> dict[str, Any]:
    """充值：同请求号同内容重试不重复记账；成功后按顺序补缴欠款。"""
    fingerprint = _fingerprint(
        "recharge",
        {"wallet_id": payload.wallet_id, "amount": payload.amount},
    )
    with transaction(conn):
        _wallet_row(conn, payload.wallet_id)
        expire_allowances(conn, payload.wallet_id)
        existing = _check_request(
            conn, request_no=payload.request_no, scope="recharge",
            fingerprint=fingerprint,
        )
        if existing is not None:
            return _wallet_view(
                conn, payload.wallet_id,
                idempotent=True, request_no=payload.request_no,
                note="同请求号同内容充值重试，未重复记账",
            )

        ledger_id = _insert_ledger(
            conn,
            wallet_id=payload.wallet_id,
            entry_type="recharge",
            amount_delta=payload.amount,
            reserved_delta=0,
            paid_delta=0,
            request_no=payload.request_no,
            note=f"充值 {payload.amount}",
        )
        _save_request(
            conn, request_no=payload.request_no, scope="recharge",
            fingerprint=fingerprint, result_ref_id=ledger_id,
        )
        # 充值进可用余额后，按报回成功先后顺序补缴未付票款。
        _sweep_arrears(conn, payload.wallet_id)
        # 补缴可能改变报回票款的实付/欠款，联动其成员未结案的复核依据。
        review.after_wallet_change(conn, payload.wallet_id)
        return _wallet_view(conn, payload.wallet_id)


# ---------------------------------------------------------------- 额度发放/取消

def grant_allowance(conn, payload: AllowanceGrantIn) -> dict[str, Any]:
    if payload.ride_start >= payload.ride_end:
        raise HTTPException(status_code=422, detail="乘车时段起点必须早于终点（终点不含）")
    if payload.report_deadline < payload.ride_end:
        raise HTTPException(status_code=422, detail="报回截止时刻不得早于乘车时段终点")

    fingerprint = _fingerprint(
        "grant",
        {
            "wallet_id": payload.wallet_id,
            "passenger_id": payload.passenger_id,
            "operator_id": payload.operator_id,
            "reserved_amount": payload.reserved_amount,
            "ride_start": payload.ride_start,
            "ride_end": payload.ride_end,
            "report_deadline": payload.report_deadline,
        },
    )
    with transaction(conn):
        _wallet_row(conn, payload.wallet_id)
        expire_allowances(conn, payload.wallet_id)
        existing = _check_request(
            conn, request_no=payload.request_no, scope="grant",
            fingerprint=fingerprint,
        )
        if existing is not None:
            row = conn.execute(
                "SELECT * FROM wallet_allowances WHERE id = ?",
                (existing["result_ref_id"],),
            ).fetchone()
            return _allowance_view(
                conn, row,
                idempotent=True, request_no=payload.request_no,
                note="同请求号同内容发放重试，未重复记账",
            )

        member = conn.execute(
            "SELECT 1 FROM wallet_members WHERE wallet_id = ? AND passenger_id = ?",
            (payload.wallet_id, payload.passenger_id),
        ).fetchone()
        if member is None:
            raise HTTPException(status_code=422, detail="该成员不属于此钱包，不能发放额度")

        available = _available_balance(conn, payload.wallet_id)
        if available < payload.reserved_amount:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"可用余额不足：当前可用 {available}，"
                    f"申请预留 {payload.reserved_amount}（未报回额度的预留不可动用）"
                ),
            )

        now_iso = _now().isoformat()
        cur = conn.execute(
            """
            INSERT INTO wallet_allowances
                (wallet_id, passenger_id, operator_id, reserved_amount,
                 ride_start, ride_end, report_deadline, status,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.wallet_id,
                payload.passenger_id,
                payload.operator_id,
                payload.reserved_amount,
                payload.ride_start.isoformat(),
                payload.ride_end.isoformat(),
                payload.report_deadline.isoformat(),
                STATUS_RESERVED,
                now_iso,
                now_iso,
            ),
        )
        allowance_id = int(cur.lastrowid)
        _insert_ledger(
            conn,
            wallet_id=payload.wallet_id,
            entry_type="grant",
            amount_delta=-payload.reserved_amount,
            reserved_delta=payload.reserved_amount,
            paid_delta=0,
            allowance_id=allowance_id,
            request_no=payload.request_no,
            note=(
                f"发放额度 {allowance_id}（成员 {payload.passenger_id}，"
                f"运营方 {payload.operator_id}，预留 {payload.reserved_amount}）"
            ),
        )
        _save_request(
            conn, request_no=payload.request_no, scope="grant",
            fingerprint=fingerprint, result_ref_id=allowance_id,
        )
        row = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (allowance_id,)
        ).fetchone()
        return _allowance_view(conn, row)


def cancel_allowance(conn, payload: AllowanceCancelIn) -> dict[str, Any]:
    """取消未使用额度并释放预留；已用/已取消/已失效不可取消。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (payload.allowance_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="额度不存在")
        # 先惰性到期，避免对恰好截止的额度做出错误取消。
        expire_allowances(conn, row["wallet_id"])
        row = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (payload.allowance_id,)
        ).fetchone()

        if row["status"] != STATUS_RESERVED:
            raise HTTPException(
                status_code=409,
                detail=f"额度当前状态为 {row['status']}，只有未使用的预留额度可取消",
            )

        now_iso = _now().isoformat()
        conn.execute(
            "UPDATE wallet_allowances SET status = ?, cancel_reason = ?, updated_at = ? "
            "WHERE id = ?",
            (STATUS_CANCELLED, payload.reason, now_iso, row["id"]),
        )
        _insert_ledger(
            conn,
            wallet_id=row["wallet_id"],
            entry_type="release_cancel",
            amount_delta=row["reserved_amount"],
            reserved_delta=-row["reserved_amount"],
            paid_delta=0,
            allowance_id=row["id"],
            note=f"额度 {row['id']} 取消（理由：{payload.reason}），预留释放",
        )
        # 取消释放同样按报回成功先后顺序补缴欠款。
        _sweep_arrears(conn, row["wallet_id"])
        review.after_wallet_change(conn, row["wallet_id"])
        refreshed = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (row["id"],)
        ).fetchone()
        return _allowance_view(conn, refreshed)


# ---------------------------------------------------------------- 报回上车

def report_allowance_boarding(conn, allowance_id: int, payload: AllowanceReportIn) -> dict[str, Any]:
    """运营方凭额度编号报回一笔有效上车。

    校验（任一不过则整个事务回滚，不留上车/扣款）：
    - 额度存在且仍为 reserved；当前时间未过报回截止时刻；
    - 实际乘车时刻在 [ride_start, ride_end) 内；
    - 报回的成员（额度绑定）与运营方一致；
    - 刷卡号未在系统中存在（不能认领既有刷卡）。
    同请求号同内容重试（包括截止后）幂等返回原报回；改内容/换刷卡号 409。
    """
    fingerprint = _fingerprint(
        "report",
        {
            "allowance_id": allowance_id,
            "operator_id": payload.operator_id,
            "card_no": payload.card_no,
            "line_id": payload.line_id,
            "boarded_at": payload.boarded_at,
            "full_fare": payload.full_fare,
        },
    )
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (allowance_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="额度不存在")
        expire_allowances(conn, row["wallet_id"])

        existing = _check_request(
            conn, request_no=payload.request_no, scope="report",
            fingerprint=fingerprint,
        )
        if existing is not None:
            # 惰性到期可能已改写额度行，重新读取后再返回当前状态。
            refreshed = conn.execute(
                "SELECT * FROM wallet_allowances WHERE id = ?", (allowance_id,)
            ).fetchone()
            return _report_idempotent_view(conn, refreshed, payload.request_no)

        # 幂等检查之后再做状态校验：相同重试在截止后也认作同一次。
        if row["status"] != STATUS_RESERVED:
            raise HTTPException(
                status_code=409,
                detail=f"额度当前状态为 {row['status']}，一笔额度只接受一笔报回",
            )
        if _now() > datetime.fromisoformat(row["report_deadline"]):
            raise HTTPException(
                status_code=409,
                detail=f"已超过报回截止时刻 {row['report_deadline']}，报回拒绝",
            )
        ride_start = datetime.fromisoformat(row["ride_start"])
        ride_end = datetime.fromisoformat(row["ride_end"])
        if not (ride_start <= payload.boarded_at < ride_end):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"实际乘车时刻 {payload.boarded_at.isoformat()} 不在允许时段 "
                    f"[{row['ride_start']}, {row['ride_end']}) 内"
                ),
            )
        # 成员由额度绑定（落车时直接用额度的 passenger_id）；运营方必须一致。
        if payload.operator_id != row["operator_id"]:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"报回运营方 {payload.operator_id} 与额度指定运营方 "
                    f"{row['operator_id']} 不一致"
                ),
            )

        dup_card = conn.execute(
            "SELECT id FROM boardings WHERE card_no = ?", (payload.card_no,)
        ).fetchone()
        if dup_card is not None:
            raise HTTPException(
                status_code=409,
                detail="刷卡号已在系统中：报回不能认领既有刷卡，请使用新刷卡号",
            )

        wallet_id = row["wallet_id"]
        passenger_id = row["passenger_id"]
        operator_id = row["operator_id"]
        boarded_iso = payload.boarded_at.isoformat()
        now_iso = _now().isoformat()

        # 1) 落原始上车（报回来源），与普通上车同表、同计价规则。
        cur = conn.execute(
            """
            INSERT INTO boardings
                (card_no, passenger_id, operator_id, line_id, boarded_at,
                 full_fare, is_revoked, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                payload.card_no,
                passenger_id,
                operator_id,
                payload.line_id,
                boarded_iso,
                payload.full_fare,
                now_iso,
                now_iso,
            ),
        )
        boarding_id = int(cur.lastrowid)

        # 2) 整乘客重算（换乘组/日上限全量推导，与补登走同一引擎）。
        before = engine.total_passenger_charge(conn, passenger_id)
        after = engine.rebuild_passenger(conn, passenger_id)
        conn.execute(
            """
            INSERT INTO adjustments
                (passenger_id, change_type, boarding_id, card_no, reason,
                 net_delta, before_total, after_total, created_at)
            VALUES (?, 'allowance_report', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                passenger_id,
                boarding_id,
                payload.card_no,
                (
                    f"额度 {allowance_id} 报回上车（{operator_id}/{payload.line_id}，"
                    f"{boarded_iso}），按原规则计价后由家庭钱包抵扣"
                ),
                after - before,
                before,
                after,
                now_iso,
            ),
        )

        # 3) 额度置为 used，固定本钱包报回成功先后序号。
        used_seq = _next_used_seq(conn, wallet_id)
        conn.execute(
            """
            UPDATE wallet_allowances
               SET status = ?, boarding_id = ?, reported_at = ?, used_seq = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (STATUS_USED, boarding_id, now_iso, used_seq, now_iso, allowance_id),
        )

        # 4) 先同步本次重算对该乘客「既有报回票款」的影响（应扣变化、
        #    多付退款），再处理新票款，避免新票款被重复调整。
        _sync_existing_payments(conn, wallet_id, passenger_id, now_iso)

        # 5) 建新票款行：先用自己的预留抵扣当时实际应扣，剩余预留释放，
        #    不足部分作为未付票款。
        charge_row = conn.execute(
            "SELECT net_charge FROM charges WHERE boarding_id = ?", (boarding_id,)
        ).fetchone()
        due = int(charge_row["net_charge"])
        reserved = int(row["reserved_amount"])
        applied = min(reserved, due)
        released = reserved - applied

        pay_cur = conn.execute(
            """
            INSERT INTO wallet_payments
                (wallet_id, boarding_id, allowance_id, used_seq,
                 due_amount, paid_amount, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (wallet_id, boarding_id, allowance_id, used_seq,
             due, applied, now_iso, now_iso),
        )
        payment_id = int(pay_cur.lastrowid)
        _insert_ledger(
            conn,
            wallet_id=wallet_id,
            entry_type="report_settle",
            # 预留释放部分回到可用余额；实付部分（applied）从预留转实付，
            # 不经过可用余额。
            amount_delta=released,
            reserved_delta=-reserved,
            paid_delta=applied,
            allowance_id=allowance_id,
            boarding_id=boarding_id,
            payment_id=payment_id,
            request_no=payload.request_no,
            note=(
                f"额度 {allowance_id} 报回上车 {boarding_id}：应扣 {due}，"
                f"预留抵扣 {applied}，剩余预留释放 {released}，"
                f"欠款 {max(0, due - applied)}"
            ),
        )
        _save_request(
            conn, request_no=payload.request_no, scope="report",
            fingerprint=fingerprint, result_ref_id=boarding_id,
        )

        # 6) 退款/释放全部入账后，把可用余额按报回成功先后顺序补缴欠款。
        _sweep_arrears(conn, wallet_id)
        # 报回落上车与钱包实付/欠款变化，均可能改变该乘客未结案的复核依据。
        review.after_passenger_change(conn, passenger_id)
        review.after_wallet_change(conn, wallet_id)

        refreshed = conn.execute(
            "SELECT * FROM wallet_allowances WHERE id = ?", (allowance_id,)
        ).fetchone()
        return _allowance_view(conn, refreshed)


def _report_idempotent_view(conn, allowance_row, request_no: str) -> dict[str, Any]:
    """相同报回重试：返回原报回结果（额度、票款应扣/已付/欠款的当前状态）。"""
    view = _allowance_view(conn, allowance_row)
    view["idempotent"] = True
    view["request_no"] = request_no
    view["note"] = "同请求号同内容报回重试，认作同一次，未重复记账"
    return view


# ---------------------------------------------------------------- 重算后的钱包同步

def after_passenger_repriced(conn, passenger_id: str) -> None:
    """乘客票款重算后同步其钱包（在调用方事务内执行，不另开事务）。

    普通补登、撤销或其他报回改变报回上车的应扣时：
    - 同步每笔票款的 due_amount；
    - 已付超过当前应扣的部分退回钱包（paid 降到 due）；
    - 未付金额以「当前应扣 − 已付」为准；撤销视为应扣归零。
    全部退款确定后，再把可用余额按报回成功先后顺序补缴欠款。
    """
    membership = conn.execute(
        "SELECT wallet_id FROM wallet_members WHERE passenger_id = ?",
        (passenger_id,),
    ).fetchone()
    if membership is None:
        return
    wallet_id = membership["wallet_id"]
    _sync_existing_payments(conn, wallet_id, passenger_id, _now().isoformat())
    # 退款全部入账后，按报回成功先后顺序用可用余额补缴欠款。
    _sweep_arrears(conn, wallet_id)


def _sync_existing_payments(conn, wallet_id: str, passenger_id: str,
                            now_iso: str) -> None:
    """把该乘客已存在的报回票款同步到重算后的应扣（不含尚未建立的新票款）。

    已付超过当前应扣的部分退回可用余额；应扣上升则只扩大欠款，不动已付。
    调用方负责随后统一执行 :func:`_sweep_arrears`。
    """
    payment_rows = conn.execute(
        """
        SELECT p.*, b.card_no,
               COALESCE(c.net_charge, 0) AS current_due
          FROM wallet_payments p
          JOIN boardings b ON b.id = p.boarding_id
          LEFT JOIN charges c ON c.boarding_id = p.boarding_id
         WHERE p.wallet_id = ? AND b.passenger_id = ?
         ORDER BY p.used_seq
        """,
        (wallet_id, passenger_id),
    ).fetchall()

    for p in payment_rows:
        due = int(p["current_due"])  # 已撤销上车没有 charges 行 => 应扣归零
        paid = int(p["paid_amount"])
        if due == paid and int(p["due_amount"]) == due:
            continue
        if paid > due:
            refund = paid - due
            # 多付部分退回可用余额，净实付相应减少。
            _insert_ledger(
                conn,
                wallet_id=wallet_id,
                entry_type="refund",
                amount_delta=refund,
                reserved_delta=0,
                paid_delta=-refund,
                allowance_id=p["allowance_id"],
                boarding_id=p["boarding_id"],
                payment_id=p["id"],
                note=(
                    f"票款 {p['boarding_id']}（刷卡 {p['card_no']}）重算后应扣 "
                    f"{due}，已付 {paid}，退回多付 {refund}"
                ),
            )
            paid = due
        conn.execute(
            "UPDATE wallet_payments SET due_amount = ?, paid_amount = ?, updated_at = ? "
            "WHERE id = ?",
            (due, paid, now_iso, p["id"]),
        )


def _sweep_arrears(conn, wallet_id: str) -> int:
    """把可用余额按报回成功先后（used_seq）补缴未付票款，未付清可部分补缴。

    仅动用真正的可用余额；未报回额度的预留仍冻结在 reserved 中，不可使用。
    返回本次补缴总额。
    """
    now_iso = _now().isoformat()
    total_paid = 0
    rows = conn.execute(
        """
        SELECT p.*, b.card_no
          FROM wallet_payments p
          JOIN boardings b ON b.id = p.boarding_id
         WHERE p.wallet_id = ? AND p.paid_amount < p.due_amount
         ORDER BY p.used_seq
        """,
        (wallet_id,),
    ).fetchall()
    for p in rows:
        available = _available_balance(conn, wallet_id)
        if available <= 0:
            break
        debt = int(p["due_amount"]) - int(p["paid_amount"])
        pay = min(available, debt)
        if pay <= 0:
            continue
        conn.execute(
            "UPDATE wallet_payments SET paid_amount = paid_amount + ?, updated_at = ? "
            "WHERE id = ?",
            (pay, now_iso, p["id"]),
        )
        _insert_ledger(
            conn,
            wallet_id=wallet_id,
            entry_type="arrears_pay",
            amount_delta=-pay,
            reserved_delta=0,
            paid_delta=pay,
            allowance_id=p["allowance_id"],
            boarding_id=p["boarding_id"],
            payment_id=p["id"],
            note=(
                f"按报回先后顺序补缴票款 {p['boarding_id']}（刷卡 {p['card_no']}）"
                f"欠款 {pay}，剩余欠款 {debt - pay}"
            ),
        )
        total_paid += pay
    return total_paid


# ---------------------------------------------------------------- 查询视图

def _allowance_view(conn, row, **extra: Any) -> dict[str, Any]:
    reserved = int(row["reserved_amount"])
    payment = None
    if row["boarding_id"] is not None:
        payment = conn.execute(
            "SELECT * FROM wallet_payments WHERE boarding_id = ?",
            (row["boarding_id"],),
        ).fetchone()
    outstanding = 0
    if payment is not None:
        outstanding = max(
            0, int(payment["due_amount"]) - int(payment["paid_amount"])
        )
    if row["status"] == STATUS_RESERVED:
        # 仍预留：整笔冻结中。
        reserved_held = reserved
    elif row["status"] == STATUS_USED and payment is not None:
        # 已用：仅已实付部分仍占用钱包资金，其余预留已释放。
        reserved_held = int(payment["paid_amount"])
    else:
        # 已取消/已失效：预留已全部释放。
        reserved_held = 0
    view = {
        "allowance_id": row["id"],
        "wallet_id": row["wallet_id"],
        "passenger_id": row["passenger_id"],
        "operator_id": row["operator_id"],
        "reserved_amount": reserved,
        "ride_start": datetime.fromisoformat(row["ride_start"]),
        "ride_end": datetime.fromisoformat(row["ride_end"]),
        "report_deadline": datetime.fromisoformat(row["report_deadline"]),
        "status": row["status"],
        "boarding_id": row["boarding_id"],
        "reported_at": (
            datetime.fromisoformat(row["reported_at"])
            if row["reported_at"] else None
        ),
        "used_seq": row["used_seq"],
        "cancel_reason": row["cancel_reason"],
        "reserved_held": reserved_held,
        "payment": _payment_view(payment) if payment is not None else None,
        "outstanding_amount": outstanding,
    }
    view.update(extra)
    return view


def _payment_view(row) -> dict[str, Any] | None:
    if row is None:
        return None
    due = int(row["due_amount"])
    paid = int(row["paid_amount"])
    return {
        "payment_id": row["id"],
        "boarding_id": row["boarding_id"],
        "allowance_id": row["allowance_id"],
        "used_seq": row["used_seq"],
        "due_amount": due,
        "paid_amount": paid,
        "outstanding_amount": max(0, due - paid),
    }


def get_wallet_view(conn, wallet_id: str) -> dict[str, Any]:
    with transaction(conn):
        _wallet_row(conn, wallet_id)
        expire_allowances(conn, wallet_id)
        return _wallet_view(conn, wallet_id)


def _wallet_view(conn, wallet_id: str, **extra: Any) -> dict[str, Any]:
    members = [
        r["passenger_id"]
        for r in conn.execute(
            "SELECT passenger_id FROM wallet_members WHERE wallet_id = ? ORDER BY passenger_id",
            (wallet_id,),
        ).fetchall()
    ]
    available = _available_balance(conn, wallet_id)
    reserved = _reserved_total(conn, wallet_id)
    net_paid = _net_paid_total(conn, wallet_id)
    active = conn.execute(
        "SELECT COUNT(*) AS c FROM wallet_allowances "
        "WHERE wallet_id = ? AND status = ?",
        (wallet_id, STATUS_RESERVED),
    ).fetchone()["c"]
    # 欠款逐行计算：每笔报回票款 max(0, 应扣 − 已付) 之和。
    debt = 0
    for r in conn.execute(
        "SELECT due_amount, paid_amount FROM wallet_payments WHERE wallet_id = ?",
        (wallet_id,),
    ).fetchall():
        debt += max(0, int(r["due_amount"]) - int(r["paid_amount"]))
    view = {
        "wallet_id": wallet_id,
        "member_ids": members,
        "available_balance": available,
        "reserved_total": reserved,
        "net_paid_total": net_paid,
        "active_allowance_count": int(active),
        "outstanding_debt": debt,
    }
    view.update(extra)
    return view


def list_allowances(conn, wallet_id: str, status: str | None = None) -> list[dict[str, Any]]:
    with transaction(conn):
        _wallet_row(conn, wallet_id)
        expire_allowances(conn, wallet_id)
        sql = "SELECT * FROM wallet_allowances WHERE wallet_id = ?"
        params: tuple[Any, ...] = (wallet_id,)
        if status is not None:
            if status not in (STATUS_RESERVED, STATUS_USED, STATUS_CANCELLED, STATUS_EXPIRED):
                raise HTTPException(status_code=422, detail="未知额度状态")
            sql += " AND status = ?"
            params = (wallet_id, status)
        sql += " ORDER BY id"
        rows = conn.execute(sql, params).fetchall()
        return [_allowance_view(conn, r) for r in rows]


def list_reports(conn, wallet_id: str) -> list[dict[str, Any]]:
    """每笔报回的应扣、已付与欠款（按报回成功先后）。"""
    with transaction(conn):
        _wallet_row(conn, wallet_id)
        expire_allowances(conn, wallet_id)
        rows = conn.execute(
            """
            SELECT p.*, b.card_no, b.line_id, b.boarded_at, b.operator_id,
                   b.is_revoked
              FROM wallet_payments p
              JOIN boardings b ON b.id = p.boarding_id
             WHERE p.wallet_id = ?
             ORDER BY p.used_seq
            """,
            (wallet_id,),
        ).fetchall()
        out = []
        for r in rows:
            view = _payment_view(r)
            view.update({
                "card_no": r["card_no"],
                "line_id": r["line_id"],
                "operator_id": r["operator_id"],
                "boarded_at": datetime.fromisoformat(r["boarded_at"]),
                "is_revoked": bool(r["is_revoked"]),
            })
            out.append(view)
        return out


def list_ledger(conn, wallet_id: str) -> list[dict[str, Any]]:
    with transaction(conn):
        _wallet_row(conn, wallet_id)
        rows = conn.execute(
            "SELECT * FROM wallet_ledger WHERE wallet_id = ? ORDER BY id",
            (wallet_id,),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "entry_type": r["entry_type"],
                "amount_delta": r["amount_delta"],
                "reserved_delta": r["reserved_delta"],
                "paid_delta": r["paid_delta"],
                "allowance_id": r["allowance_id"],
                "boarding_id": r["boarding_id"],
                "payment_id": r["payment_id"],
                "request_no": r["request_no"],
                "note": r["note"],
                "created_at": datetime.fromisoformat(r["created_at"]),
            }
            for r in rows
        ]


# ---------------------------------------------------------------- 钱包守恒

def wallet_conservation(conn) -> tuple[bool, list[dict[str, Any]]]:
    """每个钱包自检：

    1) 资金恒等：累计充值 = 可用余额 + 仍预留 + 累计净实付，且可用不得为负；
    2) 仍预留 = reserved 额度预留合计（used/cancelled/expired 已释放）；
    3) 票款已付不超过应扣；欠款 = Σ max(0, 应扣 − 已付)；
    4) 报回票款的应扣必须与 charges.net_charge 一致（撤销为 0）。
    """
    ok = True
    details: list[dict[str, Any]] = []
    wallets = conn.execute("SELECT id FROM wallets ORDER BY id").fetchall()
    for w in wallets:
        wid = w["id"]
        amt, rsv, paid = _ledger_totals(conn, wid)
        available = _available_balance(conn, wid)
        recharge_total = conn.execute(
            "SELECT COALESCE(SUM(amount_delta), 0) AS t FROM wallet_ledger "
            "WHERE wallet_id = ? AND entry_type = 'recharge'",
            (wid,),
        ).fetchone()["t"]
        reserved_rows = conn.execute(
            "SELECT COALESCE(SUM(reserved_amount), 0) AS t "
            "FROM wallet_allowances WHERE wallet_id = ? AND status = ?",
            (wid, STATUS_RESERVED),
        ).fetchone()
        reserved_sum = int(reserved_rows["t"])
        problems: list[str] = []
        if available < 0:
            problems.append(f"可用余额为负 {available}")
            ok = False
        if recharge_total != available + rsv + paid:
            problems.append(
                f"资金不守恒：充值 {recharge_total} != 可用 {available} "
                f"+ 预留 {rsv} + 净实付 {paid}"
            )
            ok = False
        if rsv != reserved_sum:
            problems.append(f"流水预留 {rsv} 与未用额度预留合计 {reserved_sum} 不一致")
            ok = False

        payment_rows = conn.execute(
            """
            SELECT p.*, COALESCE(c.net_charge, 0) AS current_due,
                   b.is_revoked
              FROM wallet_payments p
              JOIN boardings b ON b.id = p.boarding_id
              LEFT JOIN charges c ON c.boarding_id = p.boarding_id
             WHERE p.wallet_id = ?
            """,
            (wid,),
        ).fetchall()
        debt = 0
        for p in payment_rows:
            due = int(p["due_amount"])
            paid_amt = int(p["paid_amount"])
            current_due = int(p["current_due"])
            if due != current_due:
                problems.append(
                    f"票款 {p['boarding_id']} 应扣 {due} 与计价 {current_due} 不一致"
                )
                ok = False
            if paid_amt > due:
                problems.append(f"票款 {p['boarding_id']} 已付 {paid_amt} 超过应扣 {due}")
                ok = False
            debt += max(0, due - paid_amt)

        details.append({
            "wallet_id": wid,
            "available_balance": available,
            "reserved_total": rsv,
            "net_paid_total": paid,
            "outstanding_debt": debt,
            "problems": problems,
        })
    return ok, details
