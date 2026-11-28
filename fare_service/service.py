"""业务服务层：上车登记/重传/补登、撤销、重算净差、运营方日结。

所有写操作都在 :func:`fare_service.db.transaction` 的全局写锁事务内执行，
保证「原始上车变更 → 乘客计费重算 → 净差记录 → 运营方应收」对外原子可见。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from fastapi import HTTPException

from . import config, engine, review, wallet
from .db import transaction
from .models import BoardingIn, RevokeIn, SettlementIn


def _now() -> datetime:
    return datetime.now()


def _charge_out(conn, boarding_row) -> dict[str, Any] | None:
    if boarding_row["is_revoked"]:
        return {
            "boarding_id": boarding_row["id"],
            "card_no": boarding_row["card_no"],
            "operator_id": boarding_row["operator_id"],
            "line_id": boarding_row["line_id"],
            "boarded_at": datetime.fromisoformat(boarding_row["boarded_at"]),
            "local_date": datetime.fromisoformat(boarding_row["boarded_at"]).date().isoformat(),
            "full_fare": boarding_row["full_fare"],
            "group_seq": 0,
            "position_in_group": 0,
            "gross_charge": 0,
            "net_charge": 0,
            "capped": False,
            "is_revoked": True,
        }
    charge = conn.execute(
        "SELECT * FROM charges WHERE boarding_id = ?", (boarding_row["id"],)
    ).fetchone()
    if charge is None:  # 理论上不会发生：未撤销必有计费行
        return None
    return {
        "boarding_id": boarding_row["id"],
        "card_no": boarding_row["card_no"],
        "operator_id": boarding_row["operator_id"],
        "line_id": boarding_row["line_id"],
        "boarded_at": datetime.fromisoformat(boarding_row["boarded_at"]),
        "local_date": charge["local_date"],
        "full_fare": boarding_row["full_fare"],
        "group_seq": charge["group_seq"],
        "position_in_group": charge["position_in_group"],
        "gross_charge": charge["gross_charge"],
        "net_charge": charge["net_charge"],
        "capped": bool(charge["capped"]),
        "is_revoked": False,
    }


def _record_adjustment(
    conn,
    *,
    passenger_id: str,
    change_type: str,
    boarding_id: int | None,
    card_no: str | None,
    reason: str,
    before_total: int,
    after_total: int,
) -> int:
    delta = after_total - before_total
    cur = conn.execute(
        """
        INSERT INTO adjustments
            (passenger_id, change_type, boarding_id, card_no, reason,
             net_delta, before_total, after_total, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            passenger_id,
            change_type,
            boarding_id,
            card_no,
            reason,
            delta,
            before_total,
            after_total,
            _now().isoformat(),
        ),
    )
    return int(cur.lastrowid)


def submit_boarding(conn, payload: BoardingIn) -> dict[str, Any]:
    """登记一笔上车；重复刷卡号只允许同内容重传。

    迟到的上车（boarded_at 早于当前或晚于已有记录）走同一条路径，
    重算后通过 adjustments 留下净差与理由，即「补登迟报」。
    """
    with transaction(conn):
        return _submit_boarding_inner(conn, payload)


def _submit_boarding_inner(conn, payload: BoardingIn) -> dict[str, Any]:
    """上车登记的事务内实现。

    供接驳车接客确认在「自己的外层事务」内复用：调用方负责持有
    :func:`fare_service.db.transaction`，本函数抛异常时由调用方整体回滚，
    保证刷卡被拒时接客动作与车辆载客状态都不生效。
    """
    boarded_iso = payload.boarded_at.isoformat()
    existing = conn.execute(
        "SELECT * FROM boardings WHERE card_no = ?", (payload.card_no,)
    ).fetchone()

    if existing is not None:
        same = (
            existing["passenger_id"] == payload.passenger_id
            and existing["operator_id"] == payload.operator_id
            and existing["line_id"] == payload.line_id
            and existing["boarded_at"] == boarded_iso
            and existing["full_fare"] == payload.full_fare
        )
        if not same:
            raise HTTPException(
                status_code=409,
                detail=(
                    "刷卡号已存在且内容不同：重复刷卡号只能作同内容重传，"
                    "请先撤销误记或更换刷卡号"
                ),
            )
        # 同内容重传：幂等返回，不产生新的净差。
        total = engine.total_passenger_charge(conn, payload.passenger_id)
        return {
            "boarding_id": existing["id"],
            "created": False,
            "change_type": "retransmit",
            "passenger_charge_total": total,
            "net_delta": 0,
            "reason": "同内容重传，已存在，未重复计价",
            "charge": _charge_out(conn, existing),
        }

    before = engine.total_passenger_charge(conn, payload.passenger_id)
    now_iso = _now().isoformat()
    cur = conn.execute(
        """
        INSERT INTO boardings
            (card_no, passenger_id, operator_id, line_id, boarded_at,
             full_fare, is_revoked, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (
            payload.card_no,
            payload.passenger_id,
            payload.operator_id,
            payload.line_id,
            boarded_iso,
            payload.full_fare,
            now_iso,
            now_iso,
        ),
    )
    boarding_id = int(cur.lastrowid)

    after = engine.rebuild_passenger(conn, payload.passenger_id)
    # 仅当运营员显式声明 source=late_report 时才记为补登迟报；
    # 普通登记即便 boarded_at 在过去也按普通上车处理。
    change_type = payload.source or "boarding"
    if change_type == "late_report":
        reason = (
            f"补登迟报上车（{payload.operator_id}/{payload.line_id}，"
            f"{boarded_iso}），重算换乘组后乘客应扣净差"
        )
    else:
        reason = (
            f"登记上车（{payload.operator_id}/{payload.line_id}，"
            f"{boarded_iso}），重算换乘组后乘客应扣净差"
        )
    _record_adjustment(
        conn,
        passenger_id=payload.passenger_id,
        change_type=change_type,
        boarding_id=boarding_id,
        card_no=payload.card_no,
        reason=reason,
        before_total=before,
        after_total=after,
    )
    # 普通补登/登记若改变了该乘客的报回票款，同步钱包应扣/退款并补缴欠款。
    # 与重算在同一事务内，一起生效或一起回滚。
    wallet.after_passenger_repriced(conn, payload.passenger_id)
    # 已生效的明细变化使该乘客未结案的当前复核依据失效。
    review.after_passenger_change(conn, payload.passenger_id)
    row = conn.execute(
        "SELECT * FROM boardings WHERE id = ?", (boarding_id,)
    ).fetchone()
    return {
        "boarding_id": boarding_id,
        "created": True,
        "change_type": change_type,
        "passenger_charge_total": after,
        "net_delta": after - before,
        "reason": reason,
        "charge": _charge_out(conn, row),
    }


def revoke_boarding(conn, payload: RevokeIn) -> dict[str, Any]:
    """撤销一笔确认为误记的上车；重复撤销幂等。"""
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM boardings WHERE card_no = ?", (payload.card_no,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="刷卡号不存在，无法撤销")

        if row["is_revoked"]:
            total = engine.total_passenger_charge(conn, row["passenger_id"])
            return {
                "boarding_id": row["id"],
                "created": False,
                "change_type": "revoke_idempotent",
                "passenger_charge_total": total,
                "net_delta": 0,
                "reason": "该上车此前已撤销，重复撤销不重复计差",
                "charge": _charge_out(conn, row),
            }

        before = engine.total_passenger_charge(conn, row["passenger_id"])
        conn.execute(
            "UPDATE boardings SET is_revoked = 1, revoke_reason = ?, updated_at = ? WHERE id = ?",
            (payload.reason, _now().isoformat(), row["id"]),
        )
        after = engine.rebuild_passenger(conn, row["passenger_id"])
        reason = (
            f"撤销误记上车（{row['operator_id']}/{row['line_id']}，"
            f"{row['boarded_at']}，理由：{payload.reason}），重算后乘客应扣净差"
        )
        _record_adjustment(
            conn,
            passenger_id=row["passenger_id"],
            change_type="revoke",
            boarding_id=row["id"],
            card_no=row["card_no"],
            reason=reason,
            before_total=before,
            after_total=after,
        )
        # 撤销报回上车视为应扣归零：多付退回钱包，再按顺序补缴其他欠款。
        wallet.after_passenger_repriced(conn, row["passenger_id"])
        # 已生效的撤销使该乘客未结案的当前复核依据失效。
        review.after_passenger_change(conn, row["passenger_id"])
        refreshed = conn.execute(
            "SELECT * FROM boardings WHERE id = ?", (row["id"],)
        ).fetchone()
        return {
            "boarding_id": row["id"],
            "created": True,
            "change_type": "revoke",
            "passenger_charge_total": after,
            "net_delta": after - before,
            "reason": reason,
            "charge": _charge_out(conn, refreshed),
        }


def list_passenger_charges(conn, passenger_id: str, local_date: str | None) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM boardings WHERE passenger_id = ? ORDER BY boarded_at, card_no",
        (passenger_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        charge = _charge_out(conn, row)
        if charge is None:
            continue
        if local_date is not None and charge["local_date"] != local_date:
            continue
        out.append(charge)
    return out


def list_passenger_adjustments(conn, passenger_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM adjustments WHERE passenger_id = ? ORDER BY id",
        (passenger_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "change_type": r["change_type"],
            "boarding_id": r["boarding_id"],
            "card_no": r["card_no"],
            "reason": r["reason"],
            "net_delta": r["net_delta"],
            "before_total": r["before_total"],
            "after_total": r["after_total"],
            "created_at": datetime.fromisoformat(r["created_at"]),
        }
        for r in rows
    ]


def _signed_totals(conn, operator_id: str) -> tuple[int, int, int]:
    rows = conn.execute(
        "SELECT settlement_type, COALESCE(SUM(amount), 0) AS t "
        "FROM settlements WHERE operator_id = ? GROUP BY settlement_type",
        (operator_id,),
    ).fetchall()
    base = supplement = 0
    for r in rows:
        if r["settlement_type"] == "base":
            base = int(r["t"])
        else:
            supplement = int(r["t"])
    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM settlements WHERE operator_id = ?", (operator_id,)
    ).fetchone()
    return base, supplement, int(count_row["c"])


def operator_summary(conn, operator_id: str) -> dict[str, Any]:
    current = engine.operator_receivable(conn, operator_id)
    base, supplement, count = _signed_totals(conn, operator_id)
    # 待结补差 = 当前应收 - 已签基础 - 已签补差；可为负，留待后续结单一并签。
    pending = current - base - supplement
    return {
        "operator_id": operator_id,
        "current_receivable": current,
        "signed_base": base,
        "signed_supplement": supplement,
        "pending_supplement": pending,
        "settlement_count": count,
    }


def issue_settlement(conn, payload: SettlementIn) -> dict[str, Any]:
    """出具运营方日结。历史日结一行不改，只追加新的 base/supplement 行。"""
    business_date = payload.business_date or date.today().isoformat()
    with transaction(conn):
        summary = operator_summary(conn, payload.operator_id)
        settlement_type = "base" if summary["settlement_count"] == 0 else "supplement"
        amount = summary["pending_supplement"]
        now_iso = _now().isoformat()
        cur = conn.execute(
            """
            INSERT INTO settlements
                (operator_id, business_date, settlement_type, current_receivable,
                 signed_base, signed_supplement, amount, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.operator_id,
                business_date,
                settlement_type,
                summary["current_receivable"],
                summary["signed_base"],
                summary["signed_supplement"],
                amount,
                now_iso,
            ),
        )
        return {
            "settlement_id": int(cur.lastrowid),
            "operator_id": payload.operator_id,
            "business_date": business_date,
            "settlement_type": settlement_type,
            "current_receivable": summary["current_receivable"],
            "signed_base": summary["signed_base"],
            "signed_supplement": summary["signed_supplement"],
            "amount": amount,
            "created_at": datetime.fromisoformat(now_iso),
        }


def list_settlements(conn, operator_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM settlements WHERE operator_id = ? ORDER BY id",
        (operator_id,),
    ).fetchall()
    return [
        {
            "settlement_id": r["id"],
            "operator_id": r["operator_id"],
            "business_date": r["business_date"],
            "settlement_type": r["settlement_type"],
            "current_receivable": r["current_receivable"],
            "signed_base": r["signed_base"],
            "signed_supplement": r["signed_supplement"],
            "amount": r["amount"],
            "created_at": datetime.fromisoformat(r["created_at"]),
        }
        for r in rows
    ]
