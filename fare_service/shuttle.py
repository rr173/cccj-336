"""接驳车拼车调度服务层。

职责边界：

- 规划（:mod:`fare_service.shuttle_planner`）只产出「后续停站动作」，
  规划中的接送**不**写入票款系统、不计入乘车记录；
- 真实进度只由司机确认推进：接客确认在同一事务内调用原票款登记逻辑，
  刷卡被拒则接客动作与车辆载客状态一起回滚；送达不重复登记上车；
- 重排只基于每辆车最新已确认事实延续，已上车乘客钉车送达，已登记刷卡
  与已确认事实永久保留，重排/取消/退单都不能回滚；
- 所有写操作都在 :func:`fare_service.db.transaction` 的全局写锁事务内，
  重排、司机确认、乘客取消彼此串行，不会基于旧座位或旧方案接受动作。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from . import service
from .db import transaction
from .models import (
    BoardingIn,
    ShuttleBatchIn,
    ShuttleCancelIn,
    ShuttleConfirmIn,
    ShuttleOrderIn,
    ShuttleReplanIn,
)
from .shuttle_planner import (
    Corridor,
    OrderSpec,
    PlannedAction,
    VehicleSpec,
    VehicleState,
    build_plan,
)

# 订单生命周期状态。
STATUS_PENDING = "pending"        # 待安排
STATUS_SCHEDULED = "scheduled"    # 已安排（未上车）
STATUS_ONBOARD = "onboard"        # 已上车（未送达）
STATUS_DELIVERED = "delivered"    # 已送达
STATUS_CANCELLED = "cancelled"    # 已取消
OPEN_STATUSES = (STATUS_PENDING, STATUS_SCHEDULED, STATUS_ONBOARD)

# 规模上限。
MAX_VEHICLES = 3
MAX_STATIONS = 8
MAX_OPEN_ORDERS = 10


def _now() -> datetime:
    return datetime.now()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


# ---------------------------------------------------------------- 批次创建

def create_batch(conn, payload: ShuttleBatchIn) -> dict[str, Any]:
    if len(payload.travel_minutes) != len(payload.stations) - 1:
        raise HTTPException(
            status_code=422,
            detail="行驶分钟数长度必须等于站点数减 1（相邻站之间一条）",
        )
    codes = [v.vehicle_code for v in payload.vehicles]
    if len(set(codes)) != len(codes):
        raise HTTPException(status_code=422, detail="批次内车辆标识不能重复")
    for v in payload.vehicles:
        if not (0 <= v.start_station_index < len(payload.stations)):
            raise HTTPException(status_code=422, detail=f"车辆 {v.vehicle_code} 的起始站下标越界")

    now_iso = _now().isoformat()
    with transaction(conn):
        cur = conn.execute(
            """
            INSERT INTO shuttle_batches
                (operator_id, line_id, stations_json, travel_minutes_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                payload.operator_id,
                payload.line_id,
                json.dumps(payload.stations, ensure_ascii=False),
                json.dumps(payload.travel_minutes),
                now_iso,
            ),
        )
        batch_id = int(cur.lastrowid)
        for v in payload.vehicles:
            conn.execute(
                """
                INSERT INTO shuttle_vehicles
                    (batch_id, vehicle_code, capacity, start_station_index, available_from)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    v.vehicle_code,
                    v.capacity,
                    v.start_station_index,
                    v.available_from.isoformat(),
                ),
            )
        return get_batch(conn, batch_id)


# ---------------------------------------------------------------- 订单发单

def create_order(conn, batch_id: int, payload: ShuttleOrderIn) -> dict[str, Any]:
    with transaction(conn):
        batch = _get_batch_row(conn, batch_id)
        station_count = len(json.loads(batch["stations_json"]))
        for idx in (payload.origin_index, payload.destination_index):
            if not (0 <= idx < station_count):
                raise HTTPException(status_code=422, detail="订单起终站下标越界")
        if payload.origin_index == payload.destination_index:
            raise HTTPException(status_code=422, detail="订单起终站必须不同")
        if payload.pickup_start > payload.pickup_end:
            raise HTTPException(status_code=422, detail="接客窗口起点不得晚于终点")
        if payload.latest_dropoff < payload.pickup_end:
            raise HTTPException(status_code=422, detail="最晚送达时刻不得早于接客窗口终点")

        # 刷卡号全局唯一（与原票款系统同口径）。
        dup_card = conn.execute(
            "SELECT 1 FROM shuttle_orders WHERE card_no = ?", (payload.card_no,)
        ).fetchone()
        if dup_card is not None:
            raise HTTPException(status_code=409, detail=f"刷卡号 {payload.card_no} 已用于其他接驳订单")
        if conn.execute(
            "SELECT 1 FROM boardings WHERE card_no = ?", (payload.card_no,)
        ).fetchone() is not None:
            raise HTTPException(status_code=409, detail=f"刷卡号 {payload.card_no} 已存在于票款系统")

        # 同一批次同一乘客只允许一笔未结束订单。
        same_passenger = conn.execute(
            "SELECT id FROM shuttle_orders WHERE batch_id = ? AND passenger_id = ? "
            "AND status IN (?, ?, ?)",
            (batch_id, payload.passenger_id, *OPEN_STATUSES),
        ).fetchone()
        if same_passenger is not None:
            raise HTTPException(
                status_code=409,
                detail=f"乘客 {payload.passenger_id} 在本批次已有未结束订单 {same_passenger['id']}",
            )

        open_count = conn.execute(
            "SELECT COUNT(*) AS c FROM shuttle_orders WHERE batch_id = ? "
            "AND status IN (?, ?, ?)",
            (batch_id, *OPEN_STATUSES),
        ).fetchone()["c"]
        if open_count >= MAX_OPEN_ORDERS:
            raise HTTPException(
                status_code=409,
                detail=f"单批次未结束订单上限 {MAX_OPEN_ORDERS} 笔，无法继续发单",
            )

        now_iso = _now().isoformat()
        cur = conn.execute(
            """
            INSERT INTO shuttle_orders
                (batch_id, passenger_id, card_no, origin_index, destination_index,
                 pickup_start, pickup_end, latest_dropoff, full_fare, status,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                payload.passenger_id,
                payload.card_no,
                payload.origin_index,
                payload.destination_index,
                payload.pickup_start.isoformat(),
                payload.pickup_end.isoformat(),
                payload.latest_dropoff.isoformat(),
                payload.full_fare,
                STATUS_PENDING,
                now_iso,
                now_iso,
            ),
        )
        return _order_view(conn, conn.execute(
            "SELECT * FROM shuttle_orders WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone(), batch)


# ---------------------------------------------------------------- 状态装载

def _get_batch_row(conn, batch_id: int):
    row = conn.execute(
        "SELECT * FROM shuttle_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="调度批次不存在")
    return row


def _load_corridor(batch_row) -> Corridor:
    return Corridor(
        stations=tuple(json.loads(batch_row["stations_json"])),
        travel_minutes=tuple(json.loads(batch_row["travel_minutes_json"])),
    )


def _vehicle_states(conn, batch_id: int, vehicle_rows) -> list[VehicleState]:
    """从最新已确认事实推导每辆车规划起点的真实状态。"""
    states: list[VehicleState] = []
    for v in vehicle_rows:
        last = conn.execute(
            "SELECT * FROM shuttle_confirmations WHERE vehicle_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (v["id"],),
        ).fetchone()
        confirmed_count = conn.execute(
            "SELECT COUNT(*) AS c FROM shuttle_confirmations WHERE vehicle_id = ?",
            (v["id"],),
        ).fetchone()["c"]
        if last is None:
            station = v["start_station_index"]
            time = _parse(v["available_from"])
        else:
            station = last["station_index"]
            time = _parse(last["planned_time"])
        onboard_rows = conn.execute(
            "SELECT id FROM shuttle_orders WHERE status = ? AND scheduled_vehicle_id = ? "
            "ORDER BY id",
            (STATUS_ONBOARD, v["id"]),
        ).fetchall()
        states.append(VehicleState(
            spec=VehicleSpec(
                vehicle_id=v["id"],
                vehicle_code=v["vehicle_code"],
                capacity=v["capacity"],
            ),
            station=station,
            time=time,
            onboard=tuple(r["id"] for r in onboard_rows),
            confirmed_count=int(confirmed_count),
        ))
    return states


def _load_order_specs(conn, batch_id: int) -> list[OrderSpec]:
    rows = conn.execute(
        "SELECT * FROM shuttle_orders WHERE batch_id = ? AND status IN (?, ?, ?) "
        "ORDER BY id",
        (batch_id, *OPEN_STATUSES),
    ).fetchall()
    specs: list[OrderSpec] = []
    for r in rows:
        specs.append(OrderSpec(
            order_id=r["id"],
            passenger_id=r["passenger_id"],
            origin_index=r["origin_index"],
            destination_index=r["destination_index"],
            pickup_start=_parse(r["pickup_start"]),
            pickup_end=_parse(r["pickup_end"]),
            latest_dropoff=_parse(r["latest_dropoff"]),
            full_fare=r["full_fare"],
            onboard_vehicle_id=r["scheduled_vehicle_id"] if r["status"] == STATUS_ONBOARD else None,
        ))
    return specs


# ---------------------------------------------------------------- 重新规划

def replan(conn, batch_id: int, payload: ShuttleReplanIn | None = None) -> dict[str, Any]:
    """重新规划所有尚未执行的接送；不可行时明确报告并保留原状态。"""
    with transaction(conn):
        batch = _get_batch_row(conn, batch_id)
        corridor = _load_corridor(batch)
        vehicle_rows = conn.execute(
            "SELECT * FROM shuttle_vehicles WHERE batch_id = ? ORDER BY id", (batch_id,)
        ).fetchall()
        vehicles = _vehicle_states(conn, batch_id, vehicle_rows)
        orders = _load_order_specs(conn, batch_id)

        result = build_plan(corridor, vehicles, orders)
        if not result.feasible:
            # 无可行方案：不写新方案、不改任何订单/车辆状态，保留原状态。
            raise HTTPException(status_code=409, detail=result.reason)

        version_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM shuttle_plans WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        next_version = int(version_row["v"]) + 1
        now_iso = _now().isoformat()
        conn.execute(
            "UPDATE shuttle_plans SET is_active = 0 WHERE batch_id = ?", (batch_id,)
        )
        plan_cur = conn.execute(
            """
            INSERT INTO shuttle_plans
                (batch_id, version, is_active, feasible, note, created_at)
            VALUES (?, ?, 1, 1, ?, ?)
            """,
            (batch_id, next_version,
             payload.note if payload is not None else None, now_iso),
        )
        plan_id = int(plan_cur.lastrowid)
        for action in result.actions:
            conn.execute(
                """
                INSERT INTO shuttle_plan_actions
                    (plan_id, vehicle_id, seq, station_index, action_time,
                     action_type, order_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan_id,
                    action.vehicle_id,
                    action.seq,
                    action.station_index,
                    action.action_time.isoformat(),
                    action.action_type,
                    action.order_id,
                ),
            )

        # 同步订单安排状态：已上车/已送达/已取消不动；未上车订单按新方案更新。
        scheduled_set = set(result.scheduled_order_ids)
        pickup_vehicle = {
            a.order_id: a.vehicle_id for a in result.actions if a.action_type == "pickup"
        }
        open_rows = conn.execute(
            "SELECT * FROM shuttle_orders WHERE batch_id = ? AND status IN (?, ?)",
            (batch_id, STATUS_PENDING, STATUS_SCHEDULED),
        ).fetchall()
        for r in open_rows:
            if r["id"] in scheduled_set:
                conn.execute(
                    "UPDATE shuttle_orders SET status = ?, scheduled_vehicle_id = ?, "
                    "updated_at = ? WHERE id = ?",
                    (STATUS_SCHEDULED, pickup_vehicle[r["id"]], now_iso, r["id"]),
                )
            else:
                conn.execute(
                    "UPDATE shuttle_orders SET status = ?, scheduled_vehicle_id = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (STATUS_PENDING, now_iso, r["id"]),
                )

        view = get_batch(conn, batch_id)
        view["plan_result"] = {
            "feasible": True,
            "version": next_version,
            "scheduled_order_ids": result.scheduled_order_ids,
            "unscheduled": [
                {"order_id": oid, "reason": reason}
                for oid, reason in sorted(result.unscheduled.items())
            ],
        }
        return view


# ---------------------------------------------------------------- 司机确认

def confirm_action(conn, vehicle_id: int, payload: ShuttleConfirmIn) -> dict[str, Any]:
    """司机凭所见方案版本确认本车下一项到站动作。

    - 过期方案（版本不是当前 active）或没有下一项动作 → 409 拒绝，不推进；
    - 接客确认先在同事务内走原票款登记，刷卡被拒则整体回滚；
    - 相同 idempotency_key 重试返回同一次事实，即使方案此后已更新。
    """
    with transaction(conn):
        vehicle = conn.execute(
            "SELECT * FROM shuttle_vehicles WHERE id = ?", (vehicle_id,)
        ).fetchone()
        if vehicle is None:
            raise HTTPException(status_code=404, detail="车辆不存在")
        batch_id = vehicle["batch_id"]

        # 幂等优先：相同确认重试永远返回同一次事实。
        idem = conn.execute(
            "SELECT * FROM shuttle_confirmations WHERE idempotency_key = ?",
            (payload.idempotency_key,),
        ).fetchone()
        if idem is not None:
            view = _confirmation_view(conn, idem)
            view["idempotent"] = True
            view["note"] = "相同确认重试，返回同一次事实，未重复推进"
            return view

        active_plan = conn.execute(
            "SELECT * FROM shuttle_plans WHERE batch_id = ? AND is_active = 1",
            (batch_id,),
        ).fetchone()
        if active_plan is None:
            raise HTTPException(status_code=409, detail="本批次尚无有效方案，请先规划")
        if active_plan["version"] != payload.plan_version:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"方案已过期：司机所见版本 {payload.plan_version}，"
                    f"当前版本 {active_plan['version']}，请刷新方案后再确认"
                ),
            )

        confirmed_count = conn.execute(
            "SELECT COUNT(*) AS c FROM shuttle_confirmations WHERE vehicle_id = ?",
            (vehicle_id,),
        ).fetchone()["c"]
        action = conn.execute(
            "SELECT * FROM shuttle_plan_actions WHERE plan_id = ? AND vehicle_id = ? "
            "AND seq = ?",
            (active_plan["id"], vehicle_id, confirmed_count),
        ).fetchone()
        if action is None:
            raise HTTPException(status_code=409, detail="本车当前方案没有下一项待确认动作")

        order = conn.execute(
            "SELECT * FROM shuttle_orders WHERE id = ?", (action["order_id"],)
        ).fetchone()
        now_iso = _now().isoformat()
        planned_time_iso = action["action_time"]
        boarding_id: int | None = None

        if action["action_type"] == "pickup":
            # 取消可能与接客并发：写锁串行后只有一方生效。
            if order["status"] == STATUS_CANCELLED:
                raise HTTPException(
                    status_code=409,
                    detail=f"订单 {order['id']} 已被乘客取消，不能再接客",
                )
            if order["status"] != STATUS_SCHEDULED:
                raise HTTPException(
                    status_code=409,
                    detail=f"订单 {order['id']} 当前状态 {order['status']}，无法接客确认",
                )
            batch = _get_batch_row(conn, batch_id)
            # 接客确认才把上车写入原票款系统；乘车时刻取方案时刻。
            # 任一校验失败抛异常 ⇒ 整个事务回滚，接客与载客状态都不生效。
            boarding_result = service._submit_boarding_inner(
                conn,
                BoardingIn(
                    card_no=order["card_no"],
                    passenger_id=order["passenger_id"],
                    operator_id=batch["operator_id"],
                    line_id=batch["line_id"],
                    boarded_at=_parse(planned_time_iso),
                    full_fare=order["full_fare"],
                ),
            )
            boarding_id = boarding_result["boarding_id"]
            conn.execute(
                "UPDATE shuttle_orders SET status = ?, boarding_id = ?, "
                "updated_at = ? WHERE id = ?",
                (STATUS_ONBOARD, boarding_id, now_iso, order["id"]),
            )
        else:  # dropoff
            if order["status"] != STATUS_ONBOARD:
                raise HTTPException(
                    status_code=409,
                    detail=f"订单 {order['id']} 当前状态 {order['status']}，无法送达确认",
                )
            # 送达不重复登记上车，只推进订单状态。
            conn.execute(
                "UPDATE shuttle_orders SET status = ?, updated_at = ? WHERE id = ?",
                (STATUS_DELIVERED, now_iso, order["id"]),
            )

        cur = conn.execute(
            """
            INSERT INTO shuttle_confirmations
                (batch_id, vehicle_id, plan_id, action_id, order_id, action_type,
                 station_index, planned_time, confirmed_at, idempotency_key, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                vehicle_id,
                active_plan["id"],
                action["id"],
                order["id"],
                action["action_type"],
                action["station_index"],
                planned_time_iso,
                now_iso,
                payload.idempotency_key,
                now_iso,
            ),
        )
        confirmation = conn.execute(
            "SELECT * FROM shuttle_confirmations WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return _confirmation_view(conn, confirmation)


# ---------------------------------------------------------------- 乘客取消

def cancel_order(conn, order_id: int, payload: ShuttleCancelIn) -> dict[str, Any]:
    """乘客取消尚未上车的订单；已上车不能取消，取消后不能再被接走。"""
    with transaction(conn):
        order = conn.execute(
            "SELECT * FROM shuttle_orders WHERE id = ?", (order_id,)
        ).fetchone()
        if order is None:
            raise HTTPException(status_code=404, detail="订单不存在")
        if order["status"] == STATUS_CANCELLED:
            view = _order_view(conn, order, _get_batch_row(conn, order["batch_id"]))
            view["idempotent"] = True
            view["note"] = "订单此前已取消，重复取消不重复处理"
            return view
        if order["status"] in (STATUS_ONBOARD, STATUS_DELIVERED):
            raise HTTPException(
                status_code=409,
                detail=f"订单当前状态 {order['status']}，已上车/已送达订单不能取消",
            )
        conn.execute(
            "UPDATE shuttle_orders SET status = ?, updated_at = ? WHERE id = ?",
            (STATUS_CANCELLED, _now().isoformat(), order_id),
        )
        refreshed = conn.execute(
            "SELECT * FROM shuttle_orders WHERE id = ?", (order_id,)
        ).fetchone()
        return _order_view(
            conn, refreshed, _get_batch_row(conn, order["batch_id"]),
            cancel_reason=payload.reason,
        )


# ---------------------------------------------------------------- 视图与详情

def _order_view(conn, row, batch_row, **extra: Any) -> dict[str, Any]:
    view = {
        "order_id": row["id"],
        "batch_id": row["batch_id"],
        "passenger_id": row["passenger_id"],
        "card_no": row["card_no"],
        "origin_index": row["origin_index"],
        "destination_index": row["destination_index"],
        "pickup_start": datetime.fromisoformat(row["pickup_start"]),
        "pickup_end": datetime.fromisoformat(row["pickup_end"]),
        "latest_dropoff": datetime.fromisoformat(row["latest_dropoff"]),
        "full_fare": row["full_fare"],
        "status": row["status"],
        "scheduled_vehicle_id": row["scheduled_vehicle_id"],
        "boarding_id": row["boarding_id"],
        "created_at": datetime.fromisoformat(row["created_at"]),
        "updated_at": datetime.fromisoformat(row["updated_at"]),
        "operator_id": batch_row["operator_id"],
        "line_id": batch_row["line_id"],
    }
    view.update(extra)
    return view


def _confirmation_view(conn, row) -> dict[str, Any]:
    order = conn.execute(
        "SELECT * FROM shuttle_orders WHERE id = ?", (row["order_id"],)
    ).fetchone()
    vehicle = conn.execute(
        "SELECT * FROM shuttle_vehicles WHERE id = ?", (row["vehicle_id"],)
    ).fetchone()
    return {
        "confirmation_id": row["id"],
        "batch_id": row["batch_id"],
        "vehicle_id": row["vehicle_id"],
        "vehicle_code": vehicle["vehicle_code"],
        "plan_id": row["plan_id"],
        "action_id": row["action_id"],
        "order_id": row["order_id"],
        "card_no": order["card_no"],
        "action_type": row["action_type"],
        "station_index": row["station_index"],
        "planned_time": datetime.fromisoformat(row["planned_time"]),
        "confirmed_at": datetime.fromisoformat(row["confirmed_at"]),
        "idempotency_key": row["idempotency_key"],
    }


def get_batch(conn, batch_id: int) -> dict[str, Any]:
    with transaction(conn):
        batch = _get_batch_row(conn, batch_id)
        stations = json.loads(batch["stations_json"])
        travel_minutes = json.loads(batch["travel_minutes_json"])
        vehicle_rows = conn.execute(
            "SELECT * FROM shuttle_vehicles WHERE batch_id = ? ORDER BY id", (batch_id,)
        ).fetchall()
        vehicles = _vehicle_states(conn, batch_id, vehicle_rows)
        state_by_vehicle = {v.spec.vehicle_id: v for v in vehicles}

        active_plan = conn.execute(
            "SELECT * FROM shuttle_plans WHERE batch_id = ? AND is_active = 1",
            (batch_id,),
        ).fetchone()
        plans = conn.execute(
            "SELECT id, version, is_active, feasible, note, created_at "
            "FROM shuttle_plans WHERE batch_id = ? ORDER BY version",
            (batch_id,),
        ).fetchall()

        actions_by_vehicle: dict[int, list[dict[str, Any]]] = {}
        if active_plan is not None:
            action_rows = conn.execute(
                "SELECT * FROM shuttle_plan_actions WHERE plan_id = ? "
                "ORDER BY vehicle_id, seq",
                (active_plan["id"],),
            ).fetchall()
            for a in action_rows:
                actions_by_vehicle.setdefault(a["vehicle_id"], []).append({
                    "seq": a["seq"],
                    "station_index": a["station_index"],
                    "station": stations[a["station_index"]],
                    "action_time": datetime.fromisoformat(a["action_time"]),
                    "action_type": a["action_type"],
                    "order_id": a["order_id"],
                })

        vehicle_views = []
        for v in vehicle_rows:
            state = state_by_vehicle[v["id"]]
            vehicle_views.append({
                "vehicle_id": v["id"],
                "vehicle_code": v["vehicle_code"],
                "capacity": v["capacity"],
                "start_station_index": v["start_station_index"],
                "available_from": datetime.fromisoformat(v["available_from"]),
                "current_station_index": state.station,
                "current_time": state.time,
                "confirmed_count": state.confirmed_count,
                "onboard_order_ids": list(state.onboard),
                "next_actions": actions_by_vehicle.get(v["id"], []),
            })

        order_rows = conn.execute(
            "SELECT * FROM shuttle_orders WHERE batch_id = ? ORDER BY id", (batch_id,)
        ).fetchall()
        orders = [_order_view(conn, r, batch) for r in order_rows]
        status_groups: dict[str, list[int]] = {
            STATUS_PENDING: [], STATUS_SCHEDULED: [], STATUS_ONBOARD: [],
            STATUS_DELIVERED: [], STATUS_CANCELLED: [],
        }
        for o in orders:
            status_groups[o["status"]].append(o["order_id"])

        confirmations = [
            _confirmation_view(conn, r)
            for r in conn.execute(
                "SELECT * FROM shuttle_confirmations WHERE batch_id = ? ORDER BY id",
                (batch_id,),
            ).fetchall()
        ]

        return {
            "batch_id": batch_id,
            "operator_id": batch["operator_id"],
            "line_id": batch["line_id"],
            "stations": stations,
            "travel_minutes": travel_minutes,
            "vehicles": vehicle_views,
            "active_plan_version": active_plan["version"] if active_plan else None,
            "plan_history": [
                {
                    "plan_id": p["id"],
                    "version": p["version"],
                    "is_active": bool(p["is_active"]),
                    "feasible": bool(p["feasible"]),
                    "note": p["note"],
                    "created_at": datetime.fromisoformat(p["created_at"]),
                }
                for p in plans
            ],
            "orders": orders,
            "order_groups": {
                "pending": status_groups[STATUS_PENDING],
                "scheduled": status_groups[STATUS_SCHEDULED],
                "onboard": status_groups[STATUS_ONBOARD],
                "delivered": status_groups[STATUS_DELIVERED],
                "cancelled": status_groups[STATUS_CANCELLED],
            },
            "confirmations": confirmations,
            "created_at": datetime.fromisoformat(batch["created_at"]),
        }
