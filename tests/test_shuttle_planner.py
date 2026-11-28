"""接驳车规划器单元测试：走廊计算、可行性、优化目标与钉车重排。"""
from __future__ import annotations

from datetime import datetime

from fare_service.shuttle_planner import (
    Corridor,
    OrderSpec,
    VehicleSpec,
    VehicleState,
    build_plan,
)


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 28, hour, minute)


def _corridor() -> Corridor:
    # 4 个站，相邻行驶 10 分钟。
    return Corridor(
        stations=("S0", "S1", "S2", "S3"),
        travel_minutes=(10, 10, 10),
    )


def _vehicle(vehicle_id: int = 1, capacity: int = 3, start: int = 0,
             time: datetime | None = None) -> VehicleState:
    return VehicleState(
        spec=VehicleSpec(vehicle_id=vehicle_id, vehicle_code=f"V{vehicle_id}",
                         capacity=capacity),
        station=start,
        time=time or _dt(8),
        onboard=(),
        confirmed_count=0,
    )


def _order(order_id: int, origin: int, destination: int,
           pickup_start: datetime, pickup_end: datetime,
           latest_dropoff: datetime, fare: int = 100,
           onboard_vehicle_id: int | None = None) -> OrderSpec:
    return OrderSpec(
        order_id=order_id,
        passenger_id=f"P{order_id}",
        origin_index=origin,
        destination_index=destination,
        pickup_start=pickup_start,
        pickup_end=pickup_end,
        latest_dropoff=latest_dropoff,
        full_fare=fare,
        onboard_vehicle_id=onboard_vehicle_id,
    )


def _by_order(actions, order_id: int, action_type: str):
    return [a for a in actions if a.order_id == order_id and a.action_type == action_type][0]


# ---------------------------------------------------------------- 走廊

def test_corridor_travel_minutes_are_symmetric_and_cumulative():
    c = _corridor()
    assert c.travel_minutes_between(0, 3) == 30
    assert c.travel_minutes_between(3, 0) == 30  # 双向
    assert c.travel_minutes_between(1, 2) == 10
    assert c.travel_minutes_between(2, 2) == 0


# ---------------------------------------------------------------- 基础可行方案

def test_simple_pickup_dropoff_with_waiting():
    # 订单 0->2，窗口 09:00-09:30，最晚 10:00。车辆 08:00 从 S0 出发。
    order = _order(1, 0, 2, _dt(9), _dt(9, 30), _dt(10))
    result = build_plan(_corridor(), [_vehicle()], [order])
    assert result.feasible is True
    assert result.scheduled_order_ids == [1]
    pickup = _by_order(result.actions, 1, "pickup")
    dropoff = _by_order(result.actions, 1, "dropoff")
    # 车辆 08:00 即可到 S0，但需等候到窗口起点 09:00 接客。
    assert pickup.action_time == _dt(9)
    assert pickup.station_index == 0
    # S0->S2 行驶 20 分钟，09:20 送达，未超时。
    assert dropoff.action_time == _dt(9, 20)
    assert dropoff.station_index == 2
    assert dropoff.seq == pickup.seq + 1


def test_pickup_window_missed_is_unscheduled_with_reason():
    # 车辆 08:00 在 S3，到 S0 需 30 分钟 => 最早 08:30；窗口 08:00-08:10 已过。
    vehicle = _vehicle(start=3)
    order = _order(1, 0, 2, _dt(8), _dt(8, 10), _dt(10))
    result = build_plan(_corridor(), [vehicle], [order])
    assert result.feasible is True
    assert result.scheduled_order_ids == []
    assert 1 in result.unscheduled
    assert "窗口" in result.unscheduled[1]


def test_latest_dropoff_violation_reports_infeasible_reason():
    # 窗口内接到，但直达也要 30 分钟，最晚 09:10 送达不可能。
    order = _order(1, 0, 3, _dt(9), _dt(9, 30), _dt(9, 10))
    result = build_plan(_corridor(), [_vehicle()], [order])
    assert result.scheduled_order_ids == []
    assert "送达" in result.unscheduled[1]


# ---------------------------------------------------------------- 容量约束

def test_capacity_limit_forces_two_trips_or_second_vehicle():
    # 两笔同向 0->3 订单，单车容量 1：必须先送完第一笔再接第二笔。
    orders = [
        _order(1, 0, 3, _dt(8), _dt(8, 30), _dt(11)),
        _order(2, 0, 3, _dt(8), _dt(10), _dt(11)),
    ]
    result = build_plan(_corridor(), [_vehicle(capacity=1)], orders)
    assert result.scheduled_order_ids == [1, 2]
    pickups = sorted(
        (a for a in result.actions if a.action_type == "pickup"),
        key=lambda a: a.action_time,
    )
    dropoffs = sorted(
        (a for a in result.actions if a.action_type == "dropoff"),
        key=lambda a: a.action_time,
    )
    # 第一笔送达（08:30 出发 -> 09:00 到 S3）后才能折返接第二笔。
    assert dropoffs[0].action_time < pickups[1].action_time
    assert dropoffs[1].action_time <= _dt(11)


def test_capacity_full_unschedules_order_when_no_time_for_second_trip():
    # 容量 1，第二笔接客窗口在第一笔送达之前就关闭。
    orders = [
        _order(1, 0, 3, _dt(8), _dt(8, 5), _dt(11)),
        _order(2, 0, 3, _dt(8), _dt(8, 15), _dt(11)),
    ]
    result = build_plan(_corridor(), [_vehicle(capacity=1)], orders)
    # 只能安排一笔；字典序优先保留订单 1。
    assert result.scheduled_order_ids == [1]
    assert 2 in result.unscheduled


# ---------------------------------------------------------------- 优化目标

def test_maximize_count_then_lexicographic_order_ids():
    # 容量 1、三笔互斥窗口：最多安排两笔，应选字典序最小的 [1, 2]。
    orders = [
        _order(1, 0, 3, _dt(8), _dt(8, 5), _dt(12)),
        _order(2, 0, 3, _dt(9), _dt(9, 5), _dt(12)),
        _order(3, 0, 3, _dt(10), _dt(10, 5), _dt(10, 20)),
    ]
    result = build_plan(_corridor(), [_vehicle(capacity=1)], orders)
    assert result.scheduled_order_ids == [1, 2]
    assert set(result.unscheduled) == {3}


def test_two_vehicles_share_load():
    v1 = _vehicle(vehicle_id=1, capacity=1, start=0)
    v2 = _vehicle(vehicle_id=2, capacity=1, start=3)
    # 订单 2 的接客窗口 08:20 就关闭：V1 送完订单 1 要 08:30 才到 S3，
    # 赶不上，必须由停在 S3 的 V2 接，强制两车分担。
    orders = [
        _order(1, 0, 3, _dt(8), _dt(8, 30), _dt(10)),
        _order(2, 3, 0, _dt(8), _dt(8, 20), _dt(10)),
    ]
    result = build_plan(_corridor(), [v1, v2], orders)
    assert result.scheduled_order_ids == [1, 2]
    pickup_vehicle = {
        a.order_id: a.vehicle_id
        for a in result.actions if a.action_type == "pickup"
    }
    # 两笔方向相反且窗口互斥，必须分到两辆车。
    assert pickup_vehicle[1] != pickup_vehicle[2]


# ---------------------------------------------------------------- 已上车钉车

def test_onboard_passenger_is_pinned_and_must_be_delivered():
    # 车辆 V1 在 S1、时刻 09:00，车上有订单 1（终点 S3）。
    vehicle = VehicleState(
        spec=VehicleSpec(1, "V1", capacity=2),
        station=1, time=_dt(9), onboard=(1,), confirmed_count=2,
    )
    pinned = _order(1, 0, 3, _dt(8), _dt(8, 30), _dt(10),
                    onboard_vehicle_id=1)
    # 新订单 2 想让 V1 接，但 V1 必须先把订单 1 送到 S3。
    new_order = _order(2, 1, 2, _dt(9), _dt(9, 30), _dt(11))
    result = build_plan(_corridor(), [vehicle], [pinned, new_order])
    assert result.feasible is True
    pinned_actions = [a for a in result.actions if a.order_id == 1]
    assert len(pinned_actions) == 1 and pinned_actions[0].action_type == "dropoff"
    assert pinned_actions[0].vehicle_id == 1
    assert pinned_actions[0].action_time == _dt(9, 20)  # S1->S3 20 分钟
    # 新动作 seq 从 confirmed_count=2 起编。
    assert all(a.seq >= 2 for a in result.actions)


def test_infeasible_when_onboard_passenger_cannot_make_deadline():
    # 已在车乘客最晚 09:10 送达 S3，但当前 S1 时刻 09:00，需 20 分钟。
    vehicle = VehicleState(
        spec=VehicleSpec(1, "V1", capacity=2),
        station=1, time=_dt(9), onboard=(1,), confirmed_count=1,
    )
    pinned = _order(1, 0, 3, _dt(8), _dt(8, 30), _dt(9, 10),
                    onboard_vehicle_id=1)
    result = build_plan(_corridor(), [vehicle], [pinned])
    assert result.feasible is False
    assert result.actions == []
    assert "已上车" in result.reason


def test_replan_continues_after_confirmed_facts_with_turnback():
    # 车辆已确认到 S2（09:00），新订单从 S1 上车去 S0：需要折返。
    vehicle = VehicleState(
        spec=VehicleSpec(1, "V1", capacity=2),
        station=2, time=_dt(9), onboard=(), confirmed_count=3,
    )
    order = _order(5, 1, 0, _dt(9), _dt(9, 30), _dt(10))
    result = build_plan(_corridor(), [vehicle], [order])
    assert result.scheduled_order_ids == [5]
    pickup = _by_order(result.actions, 5, "pickup")
    dropoff = _by_order(result.actions, 5, "dropoff")
    # S2->S1 10 分钟 => 09:10 接客；S1->S0 10 分钟 => 09:20 送达。
    assert pickup.action_time == _dt(9, 10)
    assert dropoff.action_time == _dt(9, 20)
    assert pickup.seq == 3 and dropoff.seq == 4


# ---------------------------------------------------------------- 规模上限性能

def test_plan_with_ten_orders_returns_quickly():
    # 10 笔短途 S0->S1、宽窗口订单：容量 3 的车可分 4 轮往返全部接下。
    orders = [
        _order(i, 0, 1, _dt(8), _dt(12), _dt(13))
        for i in range(1, 11)
    ]
    import time
    start = time.perf_counter()
    result = build_plan(_corridor(), [_vehicle(capacity=3)], orders)
    elapsed = time.perf_counter() - start
    assert result.feasible is True
    assert len(result.scheduled_order_ids) == 10
    assert elapsed < 5.0
