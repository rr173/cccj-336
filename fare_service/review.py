"""票款复核单：乘客对某日扣费有异议时，客服联合当日相关运营方核对同一份明细。

职责边界（只记录「各方认可的账务事实」，**不退款、不改账**）：

- 客服按「乘客 + 当地日期」开案；开案时把该乘客当日全部未撤销上车的
  账务明细固化为第 1 版核对依据（``review_version_items``），此后内容固定。
- 依据逐笔记录刷卡号、运营方、线路、上车时刻与当前应扣；家庭钱包报回的
  票款另记实付与欠款，普通上车没有这两项。不披露同钱包其他成员的记录。
- 每版依据由该版明细中出现的运营方分别会签；同一运营方对同一版本重复
  会签只计一次。客服可看全部版本与签署进度；运营方只能看自己参与的版本。
- 开案后，任何已生效操作只要改变该案明细，就使未结案的当前依据失效
  （刷卡补登、撤销、只改变实付的余额补缴等）。同一次操作内部的中间状态、
  重传以及明细无变化的操作不使其失效。失效后旧版会签永不复活。
- 客服按当前账务刷新失效依据，生成新版本；参与方随新明细重新确定，所有
  参与方（含仍在参与的）都须重签。新版本没有有效上车时可由客服直接出单。
- 客服只能对「指定的当前有效版」出单，且须已收齐该版全部会签。并发改账、
  刷新、会签、出单由全局写锁串行，以操作生效先后为准：不能用已失效依据
  结案，也不能重复出单。
- 已出复核单连同明细与签署记录永久保留；后续补登/支付变动不改历史复核单，
  也不阻断原有业务（日结、钱包、接驳车等照常）。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Iterable

from fastapi import HTTPException

from .db import transaction

# 案件与版本状态。
CASE_OPEN = "open"
CASE_CLOSED = "closed"
VERSION_ACTIVE = "active"
VERSION_INVALIDATED = "invalidated"
VERSION_ISSUED = "issued"


def _now() -> datetime:
    return datetime.now()


# ---------------------------------------------------------------- 明细与指纹

def _live_items(conn, passenger_id: str, local_date: str) -> list[dict[str, Any]]:
    """按当前账务取该乘客当日全部未撤销上车（与乘客账单同口径）。

    仅返回该乘客本人的上车，绝不带出同钱包其他成员的记录。
    """
    rows = conn.execute(
        """
        SELECT b.id AS boarding_id, b.card_no, b.operator_id, b.line_id,
               b.boarded_at, c.net_charge,
               p.id AS payment_id, p.paid_amount
          FROM boardings b
          JOIN charges c ON c.boarding_id = b.id
          LEFT JOIN wallet_payments p ON p.boarding_id = b.id
         WHERE b.passenger_id = ? AND b.is_revoked = 0 AND c.local_date = ?
         ORDER BY b.boarded_at, b.card_no
        """,
        (passenger_id, local_date),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        due = int(r["net_charge"])
        item: dict[str, Any] = {
            "boarding_id": int(r["boarding_id"]),
            "card_no": r["card_no"],
            "operator_id": r["operator_id"],
            "line_id": r["line_id"],
            "boarded_at": r["boarded_at"],
            "local_date": local_date,
            "due_amount": due,
            "is_wallet_reported": r["payment_id"] is not None,
        }
        if r["payment_id"] is not None:
            # 家庭钱包报回：额外披露该票款的实付与欠款。
            paid = int(r["paid_amount"])
            item["paid_amount"] = paid
            item["outstanding_amount"] = max(0, due - paid)
        items.append(item)
    return items


def _fingerprint(items: Iterable[dict[str, Any]]) -> str:
    """明细的规范化指纹：内容相同 ⇒ 指纹相同。

    只包含「核对依据」会展示的事实（含钱包报回的实付/欠款），不含内部
    中间状态。依据生成后据此判断后续操作是否改变了明细。
    """
    canonical = [
        {
            "card_no": i["card_no"],
            "operator_id": i["operator_id"],
            "line_id": i["line_id"],
            "boarded_at": i["boarded_at"],
            "due_amount": i["due_amount"],
            "is_wallet_reported": i["is_wallet_reported"],
            "paid_amount": i.get("paid_amount"),
            "outstanding_amount": i.get("outstanding_amount"),
        }
        for i in items
    ]
    canonical.sort(key=lambda x: (x["boarded_at"], x["card_no"]))
    return json.dumps(canonical, ensure_ascii=False, sort_keys=True)


def _participants(items: Iterable[dict[str, Any]]) -> list[str]:
    return sorted({i["operator_id"] for i in items})


# ---------------------------------------------------------------- 失效联动

def sync_case_state(conn, passenger_ids: Iterable[str] | None = None) -> None:
    """在写操作事务末尾调用：明细变化的未结案，当前依据立即失效。

    ``passenger_ids`` 为 None 表示扫描全部未结案。是否变化以「当前明细
    指纹 vs 当前有效版指纹」判定，因此重传、无实际变化的操作不会误伤；
    而一旦失效即写坏版本，即使之后明细恢复原样也不会恢复旧版会签。
    """
    sql = "SELECT * FROM review_cases WHERE status = ?"
    params: list[Any] = [CASE_OPEN]
    ids = list(passenger_ids) if passenger_ids is not None else None
    if ids is not None:
        ids = sorted(set(ids))
        if not ids:
            return
        sql += " AND passenger_id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    cases = conn.execute(sql, params).fetchall()
    for case in cases:
        active = conn.execute(
            "SELECT * FROM review_versions WHERE case_id = ? AND status = ?",
            (case["id"], VERSION_ACTIVE),
        ).fetchone()
        if active is None:
            continue
        items = _live_items(conn, case["passenger_id"], case["local_date"])
        if _fingerprint(items) == active["fingerprint"]:
            continue
        conn.execute(
            "UPDATE review_versions SET status = ?, invalidated_at = ?, "
            "invalidation_reason = ? WHERE id = ?",
            (
                VERSION_INVALIDATED,
                _now().isoformat(),
                "开案后账务明细发生变化（补登/撤销/实付变动等），旧版依据失效，请刷新",
                active["id"],
            ),
        )


def after_passenger_change(conn, passenger_id: str) -> None:
    """某乘客的上车/计费发生变化后调用（同一事务内，操作末尾）。

    除该乘客本人外，一并联动其钱包全部成员：一次退款/补缴可能把可用余额
    按 FIFO 用于同钱包其他成员的报回票款，从而改变那些成员的核对依据。
    """
    ids = {passenger_id}
    membership = conn.execute(
        "SELECT wallet_id FROM wallet_members WHERE passenger_id = ?",
        (passenger_id,),
    ).fetchone()
    if membership is not None:
        ids.update(
            r["passenger_id"]
            for r in conn.execute(
                "SELECT passenger_id FROM wallet_members WHERE wallet_id = ?",
                (membership["wallet_id"],),
            ).fetchall()
        )
    sync_case_state(conn, ids)


def after_wallet_change(conn, wallet_id: str) -> None:
    """钱包记账可能改变报回票款的实付/欠款，联动其成员名下的未结案。"""
    members = [
        r["passenger_id"]
        for r in conn.execute(
            "SELECT passenger_id FROM wallet_members WHERE wallet_id = ?",
            (wallet_id,),
        ).fetchall()
    ]
    sync_case_state(conn, members)


# ---------------------------------------------------------------- 版本装载

def _case_row(conn, case_id: int):
    row = conn.execute(
        "SELECT * FROM review_cases WHERE id = ?", (case_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="复核案件不存在")
    return row


def _version_row(conn, case_id: int, version_no: int):
    row = conn.execute(
        "SELECT * FROM review_versions WHERE case_id = ? AND version_no = ?",
        (case_id, version_no),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="复核依据版本不存在")
    return row


def _active_version(conn, case_id: int):
    return conn.execute(
        "SELECT * FROM review_versions WHERE case_id = ? AND status = ?",
        (case_id, VERSION_ACTIVE),
    ).fetchone()


def _stored_items(conn, version_id: int,
                  local_date: str | None = None) -> list[dict[str, Any]]:
    if local_date is None:
        local_date = _version_local_date(conn, version_id)
    rows = conn.execute(
        "SELECT * FROM review_version_items WHERE version_id = ? ORDER BY id",
        (version_id,),
    ).fetchall()
    items: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "boarding_id": int(r["boarding_id"]),
            "card_no": r["card_no"],
            "operator_id": r["operator_id"],
            "line_id": r["line_id"],
            "boarded_at": r["boarded_at"],
            "local_date": local_date,
            "due_amount": int(r["due_amount"]),
            "is_wallet_reported": bool(r["is_wallet_reported"]),
        }
        if r["is_wallet_reported"]:
            item["paid_amount"] = int(r["paid_amount"])
            item["outstanding_amount"] = int(r["outstanding_amount"])
        items.append(item)
    return items


def _version_local_date(conn, version_id: int) -> str:
    row = conn.execute(
        "SELECT c.local_date FROM review_versions v "
        "JOIN review_cases c ON c.id = v.case_id WHERE v.id = ?",
        (version_id,),
    ).fetchone()
    return row["local_date"]


def _signatures(conn, version_id: int) -> dict[str, str]:
    rows = conn.execute(
        "SELECT operator_id, signed_at FROM review_signatures "
        "WHERE version_id = ? ORDER BY id",
        (version_id,),
    ).fetchall()
    return {r["operator_id"]: r["signed_at"] for r in rows}


def _version_view(conn, version, local_date: str) -> dict[str, Any]:
    items = _stored_items(conn, version["id"], local_date)
    signed = _signatures(conn, version["id"])
    participants = _participants(items)
    progress = [
        {
            "operator_id": op,
            "signed": op in signed,
            "signed_at": (
                datetime.fromisoformat(signed[op]) if op in signed else None
            ),
        }
        for op in participants
    ]
    pending = [p["operator_id"] for p in progress if not p["signed"]]
    return {
        "version_id": int(version["id"]),
        "version_no": int(version["version_no"]),
        "case_id": int(version["case_id"]),
        "local_date": local_date,
        "status": version["status"],
        "fingerprint": version["fingerprint"],
        "created_at": datetime.fromisoformat(version["created_at"]),
        "invalidated_at": (
            datetime.fromisoformat(version["invalidated_at"])
            if version["invalidated_at"] else None
        ),
        "invalidation_reason": version["invalidation_reason"],
        "items": [
            {
                **item,
                "boarded_at": datetime.fromisoformat(item["boarded_at"]),
            }
            for item in items
        ],
        "total_due": sum(i["due_amount"] for i in items),
        "participants": participants,
        "signature_progress": progress,
        "pending_operators": pending,
        # 没有有效上车的新版无需会签，客服可直接出单。
        "ready_to_issue": version["status"] == VERSION_ACTIVE and not pending,
    }


def _sheet_view(conn, sheet) -> dict[str, Any]:
    version = conn.execute(
        "SELECT * FROM review_versions WHERE id = ?", (sheet["version_id"],)
    ).fetchone()
    case = conn.execute(
        "SELECT * FROM review_cases WHERE id = ?", (sheet["case_id"],)
    ).fetchone()
    view = _version_view(conn, version, sheet["local_date"])
    view.update({
        "sheet_id": int(sheet["id"]),
        "case_id": int(sheet["case_id"]),
        "passenger_id": sheet["passenger_id"],
        "local_date": sheet["local_date"],
        "total_due": int(sheet["total_due"]),
        "issued_at": datetime.fromisoformat(sheet["issued_at"]),
        "case_status": case["status"],
    })
    return view


def _case_view(conn, case, versions, include_sheet: bool = True) -> dict[str, Any]:
    active = conn.execute(
        "SELECT * FROM review_versions WHERE case_id = ? AND status = ?",
        (case["id"], VERSION_ACTIVE),
    ).fetchone()
    sheet = None
    if include_sheet:
        sheet_row = conn.execute(
            "SELECT * FROM review_sheets WHERE case_id = ?", (case["id"],)
        ).fetchone()
        if sheet_row is not None:
            sheet = _sheet_view(conn, sheet_row)
    return {
        "case_id": int(case["id"]),
        "passenger_id": case["passenger_id"],
        "local_date": case["local_date"],
        "status": case["status"],
        "created_at": datetime.fromisoformat(case["created_at"]),
        "closed_at": (
            datetime.fromisoformat(case["closed_at"]) if case["closed_at"] else None
        ),
        "active_version_no": int(active["version_no"]) if active is not None else None,
        "versions": [
            _version_view(conn, v, case["local_date"]) for v in versions
        ],
        "sheet": sheet,
    }


# ---------------------------------------------------------------- 客服操作

def create_case(conn, passenger_id: str, local_date: str) -> dict[str, Any]:
    """按乘客 + 当地日期开案，生成第 1 版核对依据。"""
    try:
        date.fromisoformat(local_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="local_date 必须为 YYYY-MM-DD")
    with transaction(conn):
        existing = conn.execute(
            "SELECT id FROM review_cases WHERE passenger_id = ? AND local_date = ? "
            "AND status = ?",
            (passenger_id, local_date, CASE_OPEN),
        ).fetchone()
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"该乘客当日已有未结案的复核案件 {existing['id']}",
            )
        items = _live_items(conn, passenger_id, local_date)
        now_iso = _now().isoformat()
        cur = conn.execute(
            "INSERT INTO review_cases (passenger_id, local_date, status, created_at) "
            "VALUES (?, ?, ?, ?)",
            (passenger_id, local_date, CASE_OPEN, now_iso),
        )
        case_id = int(cur.lastrowid)
        _insert_version(conn, case_id, 1, items, now_iso)
        case = _case_row(conn, case_id)
        versions = conn.execute(
            "SELECT * FROM review_versions WHERE case_id = ? ORDER BY version_no",
            (case_id,),
        ).fetchall()
        return _case_view(conn, case, versions)


def _insert_version(conn, case_id: int, version_no: int,
                    items: list[dict[str, Any]], now_iso: str) -> int:
    cur = conn.execute(
        """
        INSERT INTO review_versions
            (case_id, version_no, status, fingerprint, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (case_id, version_no, VERSION_ACTIVE, _fingerprint(items), now_iso),
    )
    version_id = int(cur.lastrowid)
    for item in items:
        conn.execute(
            """
            INSERT INTO review_version_items
                (version_id, boarding_id, card_no, operator_id, line_id,
                 boarded_at, due_amount, is_wallet_reported, paid_amount,
                 outstanding_amount)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version_id,
                item["boarding_id"],
                item["card_no"],
                item["operator_id"],
                item["line_id"],
                item["boarded_at"],
                item["due_amount"],
                1 if item["is_wallet_reported"] else 0,
                item.get("paid_amount"),
                item.get("outstanding_amount"),
            ),
        )
    return version_id


def refresh_case(conn, case_id: int) -> dict[str, Any]:
    """按当前账务刷新失效依据：生成新版本，参与方重新确定、会签重来。"""
    with transaction(conn):
        case = _case_row(conn, case_id)
        if case["status"] != CASE_OPEN:
            raise HTTPException(status_code=409, detail="案件已结案，不能再刷新依据")
        items = _live_items(conn, case["passenger_id"], case["local_date"])
        fingerprint = _fingerprint(items)
        active = _active_version(conn, case_id)
        if active is not None and active["fingerprint"] == fingerprint:
            raise HTTPException(
                status_code=409,
                detail="当前依据仍然有效，无需刷新（账务未变化）",
            )
        if active is not None:
            # 兜底：明细已变化但尚未被失效标记（正常路径在写操作末尾即标记）。
            conn.execute(
                "UPDATE review_versions SET status = ?, invalidated_at = ?, "
                "invalidation_reason = ? WHERE id = ?",
                (
                    VERSION_INVALIDATED,
                    _now().isoformat(),
                    "刷新时发现账务明细已变化，旧版依据失效",
                    active["id"],
                ),
            )
        max_no = conn.execute(
            "SELECT COALESCE(MAX(version_no), 0) AS v FROM review_versions "
            "WHERE case_id = ?",
            (case_id,),
        ).fetchone()["v"]
        next_no = int(max_no) + 1
        _insert_version(conn, case_id, next_no, items, _now().isoformat())
        versions = conn.execute(
            "SELECT * FROM review_versions WHERE case_id = ? ORDER BY version_no",
            (case_id,),
        ).fetchall()
        return _case_view(conn, _case_row(conn, case_id), versions)


def issue_sheet(conn, case_id: int, version_no: int) -> dict[str, Any]:
    """客服对指定的当前有效版出单；须收齐该版全部会签（零明细可直接出单）。"""
    with transaction(conn):
        case = _case_row(conn, case_id)
        if case["status"] != CASE_OPEN:
            raise HTTPException(status_code=409, detail="案件已结案，不能重复出单")
        # 防御性再校验：若账务已变化而失效标记尚未落下（例如未来新增的写路径
        # 漏调钩子），此刻先标记失效，绝不用已失效依据结案。
        sync_case_state(conn, [case["passenger_id"]])
        active = _active_version(conn, case_id)
        if active is None:
            raise HTTPException(
                status_code=409,
                detail="当前依据已失效，请先按当前账务刷新后再出单",
            )
        if int(active["version_no"]) != int(version_no):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"只能对当前有效版出单：指定版本 {version_no}，"
                    f"当前有效版 {active['version_no']}"
                ),
            )
        items = _stored_items(conn, active["id"], case["local_date"])
        signed = _signatures(conn, active["id"])
        pending = [op for op in _participants(items) if op not in signed]
        if pending:
            raise HTTPException(
                status_code=409,
                detail="尚未收齐该版运营方会签，暂不能出单：" + "、".join(pending),
            )
        now_iso = _now().isoformat()
        total_due = sum(i["due_amount"] for i in items)
        cur = conn.execute(
            """
            INSERT INTO review_sheets
                (case_id, version_id, passenger_id, local_date, total_due, issued_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                case_id,
                active["id"],
                case["passenger_id"],
                case["local_date"],
                total_due,
                now_iso,
            ),
        )
        sheet_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE review_versions SET status = ? WHERE id = ?",
            (VERSION_ISSUED, active["id"]),
        )
        conn.execute(
            "UPDATE review_cases SET status = ?, closed_at = ? WHERE id = ?",
            (CASE_CLOSED, now_iso, case_id),
        )
        sheet = conn.execute(
            "SELECT * FROM review_sheets WHERE id = ?", (sheet_id,)
        ).fetchone()
        return _sheet_view(conn, sheet)


# ---------------------------------------------------------------- 会签

def sign_case(conn, case_id: int, operator_id: str) -> dict[str, Any]:
    """运营方以本人身份会签当前有效版；重复会签只计一次。"""
    with transaction(conn):
        case = _case_row(conn, case_id)
        if case["status"] != CASE_OPEN:
            raise HTTPException(status_code=409, detail="案件已结案，不能再会签")
        active = _active_version(conn, case_id)
        if active is None:
            raise HTTPException(
                status_code=409,
                detail="当前依据已失效，不能会签旧版，请等待客服刷新依据",
            )
        items = _stored_items(conn, active["id"], case["local_date"])
        participants = _participants(items)
        if operator_id not in participants:
            raise HTTPException(
                status_code=403,
                detail=f"运营方 {operator_id} 不是当前有效版（第 {active['version_no']} 版）的参与方",
            )
        existing = conn.execute(
            "SELECT * FROM review_signatures WHERE version_id = ? AND operator_id = ?",
            (active["id"], operator_id),
        ).fetchone()
        idempotent = existing is not None
        if existing is None:
            conn.execute(
                "INSERT INTO review_signatures (version_id, operator_id, signed_at) "
                "VALUES (?, ?, ?)",
                (active["id"], operator_id, _now().isoformat()),
            )
        version = _version_view(conn, active, case["local_date"])
        version["idempotent"] = idempotent
        version["operator_id"] = operator_id
        version["note"] = (
            "该运营方已会签本版，重复会签只计一次"
            if idempotent else "会签成功"
        )
        return version


# ---------------------------------------------------------------- 查询

def list_cases(conn, passenger_id: str | None = None,
               local_date: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM review_cases"
    clauses: list[str] = []
    params: list[Any] = []
    if passenger_id is not None:
        clauses.append("passenger_id = ?")
        params.append(passenger_id)
    if local_date is not None:
        clauses.append("local_date = ?")
        params.append(local_date)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for case in rows:
        versions = conn.execute(
            "SELECT * FROM review_versions WHERE case_id = ? ORDER BY version_no",
            (case["id"],),
        ).fetchall()
        out.append(_case_view(conn, case, versions, include_sheet=False))
    return out


def _operator_participates(conn, versions, operator_id: str,
                           local_date: str) -> bool:
    for v in versions:
        if operator_id in _participants(_stored_items(conn, v["id"], local_date)):
            return True
    return False


def get_case(conn, case_id: int, role: str, operator_id: str | None) -> dict[str, Any]:
    """客服看全部版本与进度；运营方只看自己参与的版本及进度。"""
    with transaction(conn):
        case = _case_row(conn, case_id)
        versions = conn.execute(
            "SELECT * FROM review_versions WHERE case_id = ? ORDER BY version_no",
            (case_id,),
        ).fetchall()
        if role == "agent":
            return _case_view(conn, case, versions)
        assert operator_id is not None
        if not _operator_participates(conn, versions, operator_id, case["local_date"]):
            # 不泄露未参与案件的存在。
            raise HTTPException(status_code=404, detail="复核案件不存在或无权查看")
        visible = [
            v for v in versions
            if operator_id in _participants(
                _stored_items(conn, v["id"], case["local_date"])
            )
        ]
        view = _case_view(conn, case, visible, include_sheet=False)
        # 运营方不应通过 active_version_no 得知自己不可见的版本存在。
        visible_active = [v for v in visible if v["status"] == VERSION_ACTIVE]
        view["active_version_no"] = (
            int(visible_active[0]["version_no"]) if visible_active else None
        )
        # 仅在参与该已出单版本时可见复核单。
        sheet_row = conn.execute(
            "SELECT * FROM review_sheets WHERE case_id = ?", (case_id,)
        ).fetchone()
        if sheet_row is not None:
            sheet_items = _stored_items(
                conn, sheet_row["version_id"], case["local_date"]
            )
            if operator_id in _participants(sheet_items):
                view["sheet"] = _sheet_view(conn, sheet_row)
        return view


def get_version(conn, case_id: int, version_no: int,
                role: str, operator_id: str | None) -> dict[str, Any]:
    with transaction(conn):
        case = _case_row(conn, case_id)
        version = _version_row(conn, case_id, version_no)
        if role == "agent":
            return _version_view(conn, version, case["local_date"])
        assert operator_id is not None
        items = _stored_items(conn, version["id"], case["local_date"])
        if operator_id not in _participants(items):
            raise HTTPException(status_code=404, detail="复核依据不存在或无权查看")
        return _version_view(conn, version, case["local_date"])


def list_sheets(conn, passenger_id: str | None = None,
                local_date: str | None = None) -> list[dict[str, Any]]:
    sql = "SELECT * FROM review_sheets"
    clauses: list[str] = []
    params: list[Any] = []
    if passenger_id is not None:
        clauses.append("passenger_id = ?")
        params.append(passenger_id)
    if local_date is not None:
        clauses.append("local_date = ?")
        params.append(local_date)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    return [
        _sheet_view(conn, r)
        for r in conn.execute(sql, params).fetchall()
    ]


def get_sheet(conn, sheet_id: int, role: str,
              operator_id: str | None) -> dict[str, Any]:
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM review_sheets WHERE id = ?", (sheet_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="复核单不存在")
        if role == "operator":
            assert operator_id is not None
            items = _stored_items(conn, row["version_id"], row["local_date"])
            if operator_id not in _participants(items):
                raise HTTPException(status_code=404, detail="复核单不存在或无权查看")
        return _sheet_view(conn, row)


# ---------------------------------------------------------------- 运维自检

def review_conservation(conn) -> tuple[bool, list[str]]:
    """复核单与依据快照的只读自检（不参与票款/钱包守恒，仅防内部损坏）。"""
    problems: list[str] = []
    for case in conn.execute("SELECT * FROM review_cases").fetchall():
        active = conn.execute(
            "SELECT COUNT(*) AS c FROM review_versions WHERE case_id = ? AND status = ?",
            (case["id"], VERSION_ACTIVE),
        ).fetchone()["c"]
        if case["status"] == CASE_OPEN and int(active) > 1:
            problems.append(f"案件 {case['id']} 存在多个当前有效版")
        if case["status"] == CASE_CLOSED:
            sheet = conn.execute(
                "SELECT COUNT(*) AS c FROM review_sheets WHERE case_id = ?",
                (case["id"],),
            ).fetchone()["c"]
            if int(sheet) != 1:
                problems.append(f"已结案 {case['id']} 的复核单数量为 {sheet}")
            if int(active) != 0:
                problems.append(f"已结案 {case['id']} 仍有当前有效版")
    for sheet in conn.execute("SELECT * FROM review_sheets").fetchall():
        version = conn.execute(
            "SELECT * FROM review_versions WHERE id = ?", (sheet["version_id"],)
        ).fetchone()
        if version is None or version["status"] != VERSION_ISSUED:
            problems.append(f"复核单 {sheet['id']} 关联版本状态异常")
        if version is not None:
            items = _stored_items(conn, version["id"], sheet["local_date"])
            if sum(i["due_amount"] for i in items) != int(sheet["total_due"]):
                problems.append(f"复核单 {sheet['id']} 合计与明细快照不一致")
            signed = _signatures(conn, version["id"])
            missing = [op for op in _participants(items) if op not in signed]
            if missing:
                problems.append(
                    f"复核单 {sheet['id']} 缺少会签：{'、'.join(missing)}"
                )
    return not problems, problems
