"""接驳车调度服务/API 测试：发单、规划、确认、票款联动、取消、重排与并发。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from fare_service import engine, shuttle
from fare_service.models import (
    ShuttleBatchIn,
    ShuttleCancelIn,
    ShuttleConfirmIn,
    ShuttleOrderIn,
    ShuttleVehicleIn,
)


def _batch_payload() -> ShuttleBatchIn:
    return ShuttleBatchIn(
        operator_id="A",
        line_id="SHUTTLE-1",
        stations=["S0", "S1", "S2", "S3"],
        travel_minutes=[10, 10, 10],
        vehicles=[
            ShuttleVehicleIn(
                vehicle_code="V1", capacity=2, start_station_index=0,
                available_from="2026-11-28T08:00:00",
            ),
        ],
    )


def _order_payload(order_seq: int, origin=0, destination=3,
                   pickup_start="2026-11-28T09:00:00",
                   pickup_end="2026-11-28T09:30:00",
                   latest_dropoff="2026-11-28T10:30:00",
                   passenger=None, card=None, fare=100) -> ShuttleOrderIn:
    return ShuttleOrderIn(
        passenger_id=passenger or f"P{order_seq}",
        card_no=card or f"CARD-{order_seq}",
        origin_index=origin,
        destination_index=destination,
        pickup_start=pickup_start,
        pickup_end=pickup_end,
        latest_dropoff=latest_dropoff,
        full_fare=fare,
    )


def _setup_batch_with_order(conn):
    view = shuttle.create_batch(conn, _batch_payload())
    batch_id = view["batch_id"]
    order = shuttle.create_order(conn, batch_id, _order_payload(1))
    return batch_id, order["order_id"]


# ---------------------------------------------------------------- 批次与发单校验

def test_create_batch_validates_corridor_and_limits(client):
    resp = client.post("/shuttle/batches", json={
        "operator_id": "A", "line_id": "L1",
        "stations": ["S0", "S1"],
        "travel_minutes": [10, 20],  # 长度不匹配
        "vehicles": [{
            "vehicle_code": "V1", "capacity": 2, "start_station_index": 0,
            "available_from": "2026-11-28T08:00:00",
        }],
    })
    assert resp.status_code == 422

    ok = client.post("/shuttle/batches", json=_batch_payload().model_dump(mode="json"))
    assert ok.status_code == 200
    body = ok.json()
    assert body["stations"] == ["S0", "S1", "S2", "S3"]
    assert body["vehicles"][0]["current_station_index"] == 0
    assert body["order_groups"] == {
        "pending": [], "scheduled": [], "onboard": [],
        "delivered": [], "cancelled": [],
    }


def test_duplicate_open_order_per_passenger_rejected(conn):
    batch_id, _ = _setup_batch_with_order(conn)
    # 同乘客再发一笔未结束订单 → 409。
    try:
        shuttle.create_order(
            conn, batch_id,
            _order_payload(2, passenger="P1", card="CARD-2"),
        )
        assert False, "应当拒绝同乘客重复未结束订单"
    except Exception as exc:
        assert getattr(exc, "status_code", None) == 409


def test_open_order_limit_enforced(client):
    bid = client.post("/shuttle/batches",
                      json=_batch_payload().model_dump(mode="json")).json()["batch_id"]
    for i in range(1, 11):
        r = client.post(f"/shuttle/batches/{bid}/orders",
                        json=_order_payload(i, passenger=f"P{i}",
                                            card=f"CARD-{i}").model_dump(mode="json"))
        assert r.status_code == 200
    r = client.post(f"/shuttle/batches/{bid}/orders",
                    json=_order_payload(11, passenger="P11",
                                        card="CARD-11").model_dump(mode="json"))
    assert r.status_code == 409


# ---------------------------------------------------------------- 规划与状态分组

def test_replan_schedules_order_and_exposes_actions(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    view = shuttle.replan(conn, batch_id, None)
    assert view["active_plan_version"] == 1
    assert view["plan_result"]["scheduled_order_ids"] == [order_id]
    assert view["plan_result"]["unscheduled"] == []
    assert view["order_groups"]["scheduled"] == [order_id]
    actions = view["vehicles"][0]["next_actions"]
    assert [a["action_type"] for a in actions] == ["pickup", "dropoff"]
    assert actions[0]["action_time"].isoformat() == "2026-11-28T09:00:00"
    # 规划不产生任何票款上车记录。
    assert engine.total_passenger_charge(conn, "P1") == 0


def test_infeasible_replan_keeps_original_state(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    shuttle.replan(conn, batch_id, None)
    # 构造已上车但无法按时送达：直接把车辆确认事实推进到接近最晚时刻。
    # 先正常接客，再新增一个截止时间不可能满足的钉车场景通过规划器覆盖；
    # 这里用 API 层验证：把订单改成窗口已过的新订单，重排返回可行但不安排它。
    late = shuttle.create_order(
        conn, batch_id,
        _order_payload(2, passenger="P2", card="CARD-2",
                       pickup_start="2026-11-28T07:00:00",
                       pickup_end="2026-11-28T07:10:00",
                       latest_dropoff="2026-11-28T07:40:00"),
    )
    view = shuttle.replan(conn, batch_id, None)
    assert view["active_plan_version"] == 2
    unscheduled = {u["order_id"]: u["reason"]
                   for u in view["plan_result"]["unscheduled"]}
    assert late["order_id"] in unscheduled
    # 原订单 1 仍被安排，状态没有被破坏。
    assert view["order_groups"]["scheduled"] == [order_id]


# ---------------------------------------------------------------- 司机确认与票款联动

def test_driver_confirmation_writes_boarding_then_dropoff(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    version = plan["active_plan_version"]
    vehicle_id = plan["vehicles"][0]["vehicle_id"]

    # 接客确认：写入原票款系统，乘车时刻取方案时刻 09:00。
    pickup = shuttle.confirm_action(
        conn, vehicle_id,
        ShuttleConfirmIn(plan_version=version, idempotency_key="KEY-1"),
    )
    assert pickup["action_type"] == "pickup"
    assert pickup["planned_time"].isoformat() == "2026-11-28T09:00:00"
    detail = shuttle.get_batch(conn, batch_id)
    order_view = next(o for o in detail["orders"] if o["order_id"] == order_id)
    assert order_view["status"] == "onboard"
    assert order_view["boarding_id"] is not None
    assert detail["order_groups"]["onboard"] == [order_id]
    # 票款已按既有引擎计价（全价 100 归 A/SHUTTLE-1）。
    assert engine.total_passenger_charge(conn, "P1") == 100
    boarding = conn.execute(
        "SELECT * FROM boardings WHERE card_no = ?", ("CARD-1",)
    ).fetchone()
    assert boarding["operator_id"] == "A"
    assert boarding["line_id"] == "SHUTTLE-1"
    assert boarding["boarded_at"] == "2026-11-28T09:00:00"
    assert boarding["full_fare"] == 100

    # 送达确认：不重复登记上车。
    dropoff = shuttle.confirm_action(
        conn, vehicle_id,
        ShuttleConfirmIn(plan_version=version, idempotency_key="KEY-2"),
    )
    assert dropoff["action_type"] == "dropoff"
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM boardings WHERE card_no = ?", ("CARD-1",)
    ).fetchone()["c"] == 1
    detail = shuttle.get_batch(conn, batch_id)
    assert detail["order_groups"]["delivered"] == [order_id]
    # 车辆真实位置/时刻推进到送达事实。
    assert detail["vehicles"][0]["current_station_index"] == 3
    assert detail["vehicles"][0]["current_time"].isoformat() == "2026-11-28T09:30:00"


def test_confirmation_idempotent_retry_returns_same_fact(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    version = plan["active_plan_version"]

    first = shuttle.confirm_action(
        conn, vehicle_id, ShuttleConfirmIn(plan_version=version,
                                           idempotency_key="DUP-KEY"),
    )
    # 再次重排产生新版本后，用相同请求号重试仍返回同一次事实。
    shuttle.replan(conn, batch_id, None)
    retry = shuttle.confirm_action(
        conn, vehicle_id, ShuttleConfirmIn(plan_version=version + 1,
                                           idempotency_key="DUP-KEY"),
    )
    assert retry["idempotent"] is True
    assert retry["confirmation_id"] == first["confirmation_id"]
    assert retry["plan_id"] == first["plan_id"]
    # 只确认过一次，车辆确认计数没有增加。
    detail = shuttle.get_batch(conn, batch_id)
    assert detail["vehicles"][0]["confirmed_count"] == 1


def test_stale_plan_version_and_skip_are_rejected(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    shuttle.replan(conn, batch_id, None)
    plan = shuttle.replan(conn, batch_id, None)  # 版本推进到 2
    vehicle_id = plan["vehicles"][0]["vehicle_id"]

    stale = None
    try:
        shuttle.confirm_action(
            conn, vehicle_id,
            ShuttleConfirmIn(plan_version=1, idempotency_key="OLD"),
        )
        assert False, "过期方案必须拒绝"
    except Exception as exc:
        assert exc.status_code == 409
    # 拒绝后车辆未推进。
    detail = shuttle.get_batch(conn, batch_id)
    assert detail["vehicles"][0]["confirmed_count"] == 0


def test_card_rejection_rolls_back_pickup_and_occupancy(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    version = plan["active_plan_version"]

    # 先占用刷卡号 CARD-1 在票款系统里写一条内容不同的记录。
    from fare_service.models import BoardingIn
    from fare_service import service
    service.submit_boarding(conn, BoardingIn(
        card_no="CARD-1", passenger_id="PX", operator_id="B",
        line_id="L9", boarded_at="2026-11-28T07:00:00", full_fare=50,
    ))

    try:
        shuttle.confirm_action(
            conn, vehicle_id,
            ShuttleConfirmIn(plan_version=version, idempotency_key="PICK-1"),
        )
        assert False, "刷卡冲突必须拒绝接客"
    except Exception as exc:
        assert exc.status_code == 409

    detail = shuttle.get_batch(conn, batch_id)
    order_view = next(o for o in detail["orders"] if o["order_id"] == order_id)
    # 接客与载客状态都不生效：订单仍 scheduled，车辆无确认、无在车乘客。
    assert order_view["status"] == "scheduled"
    assert detail["vehicles"][0]["confirmed_count"] == 0
    assert detail["vehicles"][0]["onboard_order_ids"] == []
    assert detail["confirmations"] == []


# ---------------------------------------------------------------- 取消与并发

def test_cancel_before_pickup_blocks_later_confirmation(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    version = plan["active_plan_version"]

    shuttle.cancel_order(conn, order_id, ShuttleCancelIn(reason="乘客改期"))
    detail = shuttle.get_batch(conn, batch_id)
    assert detail["order_groups"]["cancelled"] == [order_id]
    try:
        shuttle.confirm_action(
            conn, vehicle_id,
            ShuttleConfirmIn(plan_version=version, idempotency_key="LATE-PICK"),
        )
        assert False, "取消后不能再接客"
    except Exception as exc:
        assert exc.status_code == 409
    # 没有任何票款记录。
    assert engine.total_passenger_charge(conn, "P1") == 0


def test_onboard_order_cannot_be_cancelled(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    shuttle.confirm_action(
        conn, vehicle_id,
        ShuttleConfirmIn(plan_version=plan["active_plan_version"],
                         idempotency_key="K1"),
    )
    try:
        shuttle.cancel_order(conn, order_id, ShuttleCancelIn(reason="想取消"))
        assert False, "已上车订单不能取消"
    except Exception as exc:
        assert exc.status_code == 409


def test_concurrent_cancel_and_pickup_only_one_wins(client):
    bid = client.post("/shuttle/batches",
                      json=_batch_payload().model_dump(mode="json")).json()["batch_id"]
    oid = client.post(f"/shuttle/batches/{bid}/orders",
                      json=_order_payload(1).model_dump(mode="json")).json()["order_id"]
    version = client.post(f"/shuttle/batches/{bid}/replan", json={}).json()["active_plan_version"]
    vid = client.get(f"/shuttle/batches/{bid}").json()["vehicles"][0]["vehicle_id"]

    def cancel():
        return client.post(f"/shuttle/orders/{oid}/cancel", json={"reason": "并发取消"})

    def pickup():
        return client.post(f"/shuttle/vehicles/{vid}/confirm",
                           json={"plan_version": version, "idempotency_key": "CONC-1"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda f: f(), [cancel, pickup]))
    statuses = sorted(r.status_code for r in results)
    # 一个成功一个被拒（200 + 409），绝不出现两者都成功。
    assert statuses == [200, 409]
    detail = client.get(f"/shuttle/batches/{bid}").json()
    final_status = next(o["status"] for o in detail["orders"] if o["order_id"] == oid)
    assert final_status in ("cancelled", "onboard")
    if final_status == "cancelled":
        assert engine_total(client, "P1") == 0
    else:
        assert engine_total(client, "P1") == 100


def engine_total(client, passenger_id: str) -> int:
    charges = client.get(f"/passengers/{passenger_id}/charges").json()
    return sum(c["net_charge"] for c in charges if not c["is_revoked"])


# ---------------------------------------------------------------- 重排不抹掉事实

def test_replan_after_pickup_keeps_boarding_and_pins_passenger(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    shuttle.confirm_action(
        conn, vehicle_id,
        ShuttleConfirmIn(plan_version=plan["active_plan_version"],
                         idempotency_key="K1"),
    )
    # 新增第二笔订单后重排：订单 1 已上车，必须钉在原车上送达。
    second = shuttle.create_order(
        conn, batch_id,
        _order_payload(2, passenger="P2", card="CARD-2", origin=1, destination=2,
                       pickup_start="2026-11-28T09:30:00",
                       pickup_end="2026-11-28T10:00:00",
                       latest_dropoff="2026-11-28T11:00:00"),
    )
    new_plan = shuttle.replan(conn, batch_id, None)
    assert new_plan["active_plan_version"] == 2
    # 已上车订单的票款与状态保持不变，且新方案从车辆最新事实（S0, 09:00）延续。
    assert engine.total_passenger_charge(conn, "P1") == 100
    onboard_view = next(o for o in new_plan["orders"] if o["order_id"] == order_id)
    assert onboard_view["status"] == "onboard"
    vehicle_view = new_plan["vehicles"][0]
    assert vehicle_view["onboard_order_ids"] == [order_id]
    first_actions = [a for a in vehicle_view["next_actions"]
                     if a["order_id"] == order_id]
    assert len(first_actions) == 1 and first_actions[0]["action_type"] == "dropoff"
    # 第二笔也被安排。
    assert second["order_id"] in new_plan["order_groups"]["scheduled"]


def test_completed_orders_and_facts_are_retained_forever(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    version = plan["active_plan_version"]
    shuttle.confirm_action(conn, vehicle_id,
                           ShuttleConfirmIn(plan_version=version, idempotency_key="K1"))
    shuttle.confirm_action(conn, vehicle_id,
                           ShuttleConfirmIn(plan_version=version, idempotency_key="K2"))
    # 多次重排不影响已送达订单、确认事实与票款。
    shuttle.replan(conn, batch_id, None)
    shuttle.replan(conn, batch_id, None)
    detail = shuttle.get_batch(conn, batch_id)
    assert detail["order_groups"]["delivered"] == [order_id]
    assert len(detail["confirmations"]) == 2
    assert engine.total_passenger_charge(conn, "P1") == 100
    assert len(detail["plan_history"]) == 3


# ------------------------------------------------------------ 无可行方案保留原状态

def test_infeasible_replan_reports_409_and_keeps_original_state(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    shuttle.confirm_action(
        conn, vehicle_id,
        ShuttleConfirmIn(plan_version=plan["active_plan_version"],
                         idempotency_key="K1"),
    )
    # 已上车乘客：把最晚送达时刻改到过去，使钉车送达在物理上不可能。
    conn.execute(
        "UPDATE shuttle_orders SET latest_dropoff = ? WHERE id = ?",
        ("2026-11-28T08:00:00", order_id),
    )
    conn.commit()
    before = shuttle.get_batch(conn, batch_id)
    try:
        shuttle.replan(conn, batch_id, None)
        assert False, "已上车无法按时送达必须明确拒绝"
    except Exception as exc:
        assert exc.status_code == 409
        assert "无可行方案" in exc.detail
    # 原状态完整保留：活动方案版本不变、订单仍 onboard、确认事实与票款都在。
    after = shuttle.get_batch(conn, batch_id)
    assert after["active_plan_version"] == before["active_plan_version"]
    assert after["order_groups"]["onboard"] == [order_id]
    assert len(after["confirmations"]) == 1
    assert engine.total_passenger_charge(conn, "P1") == 100


# ------------------------------------------------------------ 多车独立推进与动作耗尽

def test_two_vehicles_advance_independently(conn):
    payload = ShuttleBatchIn(
        operator_id="A", line_id="L2",
        stations=["S0", "S1", "S2", "S3"], travel_minutes=[10, 10, 10],
        vehicles=[
            ShuttleVehicleIn(vehicle_code="V1", capacity=1, start_station_index=0,
                             available_from="2026-11-28T08:00:00"),
            ShuttleVehicleIn(vehicle_code="V2", capacity=1, start_station_index=3,
                             available_from="2026-11-28T08:00:00"),
        ],
    )
    view = shuttle.create_batch(conn, payload)
    batch_id = view["batch_id"]
    shuttle.create_order(conn, batch_id, _order_payload(
        1, origin=0, destination=1, passenger="P1", card="C1",
        pickup_start="2026-11-28T09:00:00", pickup_end="2026-11-28T09:30:00",
        latest_dropoff="2026-11-28T10:00:00"))
    shuttle.create_order(conn, batch_id, _order_payload(
        2, origin=3, destination=2, passenger="P2", card="C2",
        pickup_start="2026-11-28T09:00:00", pickup_end="2026-11-28T09:20:00",
        latest_dropoff="2026-11-28T10:00:00"))
    plan = shuttle.replan(conn, batch_id, None)
    assert len(plan["plan_result"]["scheduled_order_ids"]) == 2
    vehicles = {v["vehicle_code"]: v["vehicle_id"] for v in plan["vehicles"]}

    # V1 先推进接客，V2 完全不动；互不阻塞。
    pickup1 = shuttle.confirm_action(
        conn, vehicles["V1"],
        ShuttleConfirmIn(plan_version=1, idempotency_key="V1-PICK"))
    assert pickup1["vehicle_code"] == "V1"
    detail = shuttle.get_batch(conn, batch_id)
    by_code = {v["vehicle_code"]: v for v in detail["vehicles"]}
    assert by_code["V1"]["confirmed_count"] == 1
    assert by_code["V2"]["confirmed_count"] == 0
    # V2 随后独立推进自己的下一项（接客）。
    pickup2 = shuttle.confirm_action(
        conn, vehicles["V2"],
        ShuttleConfirmIn(plan_version=1, idempotency_key="V2-PICK"))
    assert pickup2["vehicle_code"] == "V2"
    detail = shuttle.get_batch(conn, batch_id)
    by_code = {v["vehicle_code"]: v for v in detail["vehicles"]}
    assert by_code["V1"]["confirmed_count"] == 1
    assert by_code["V2"]["confirmed_count"] == 1


def test_confirming_beyond_last_action_is_rejected(conn):
    batch_id, _ = _setup_batch_with_order(conn)
    plan = shuttle.replan(conn, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    shuttle.confirm_action(conn, vehicle_id,
                           ShuttleConfirmIn(plan_version=1, idempotency_key="K1"))
    shuttle.confirm_action(conn, vehicle_id,
                           ShuttleConfirmIn(plan_version=1, idempotency_key="K2"))
    # 方案动作已全部确认，再确认没有下一项 → 拒绝，不产生事实。
    try:
        shuttle.confirm_action(
            conn, vehicle_id,
            ShuttleConfirmIn(plan_version=1, idempotency_key="K3"))
        assert False, "没有下一项动作时必须拒绝"
    except Exception as exc:
        assert exc.status_code == 409
    detail = shuttle.get_batch(conn, batch_id)
    assert len(detail["confirmations"]) == 2


def test_cancel_is_idempotent(conn):
    batch_id, order_id = _setup_batch_with_order(conn)
    first = shuttle.cancel_order(conn, order_id, ShuttleCancelIn(reason="改期"))
    assert first["status"] == "cancelled"
    second = shuttle.cancel_order(conn, order_id, ShuttleCancelIn(reason="再取消一次"))
    assert second.get("idempotent") is True
    assert second["status"] == "cancelled"


# ------------------------------------------------------------ 并发重排与确认

def test_concurrent_replan_and_confirm_never_use_stale_state(client):
    bid = client.post("/shuttle/batches",
                      json=_batch_payload().model_dump(mode="json")).json()["batch_id"]
    client.post(f"/shuttle/batches/{bid}/orders",
                json=_order_payload(1).model_dump(mode="json"))
    client.post(f"/shuttle/batches/{bid}/replan", json={})
    vid = client.get(f"/shuttle/batches/{bid}").json()["vehicles"][0]["vehicle_id"]
    call_count = {"n": 0}

    def replan():
        return client.post(f"/shuttle/batches/{bid}/replan", json={})

    def confirm():
        # 每次确认用不同幂等键，避免落到幂等重试分支。
        call_count["n"] += 1
        return client.post(
            f"/shuttle/vehicles/{vid}/confirm",
            json={"plan_version": 1, "idempotency_key": f"RACE-{call_count['n']}"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda f: f(), [replan, confirm, replan, confirm]))
    # 写操作全局串行：只可能 200（确认时该版本仍有效）或 409（已过期/无下一项），
    # 绝不出现 5xx，也不会基于旧座位产生不一致。
    confirms = [r for r in results if "confirm" in r.request.url.path]
    assert all(r.status_code in (200, 409) for r in confirms)
    detail = client.get(f"/shuttle/batches/{bid}").json()
    # 每次成功确认恰好落一条事实并推进一个动作：200 数必须等于确认事实数，
    # 被拒（过期/无下一项）不落任何事实，票款守恒始终成立。
    success_count = sum(1 for r in confirms if r.status_code == 200)
    assert len(detail["confirmations"]) == success_count
    assert detail["vehicles"][0]["confirmed_count"] == success_count
    assert client.get("/debug/invariant").json()["ok"] is True


# ------------------------------------------------------------ 重启持久化

def test_state_survives_reconnect_with_file_database(tmp_path):
    from fare_service import db
    path = str(tmp_path / "shuttle.db")
    first = db.connect(path)
    db.init_db(first)
    view = shuttle.create_batch(first, _batch_payload())
    batch_id = view["batch_id"]
    order = shuttle.create_order(first, batch_id, _order_payload(1))
    plan = shuttle.replan(first, batch_id, None)
    vehicle_id = plan["vehicles"][0]["vehicle_id"]
    shuttle.confirm_action(
        first, vehicle_id,
        ShuttleConfirmIn(plan_version=1, idempotency_key="PERSIST-1"))
    first.close()

    # 模拟重启：新连接、重新建表（IF NOT EXISTS），订单/计划/进度全部恢复。
    second = db.connect(path)
    db.init_db(second)
    detail = shuttle.get_batch(second, batch_id)
    assert detail["active_plan_version"] == 1
    assert detail["order_groups"]["onboard"] == [order["order_id"]]
    assert detail["vehicles"][0]["confirmed_count"] == 1
    assert detail["vehicles"][0]["current_station_index"] == 0
    assert len(detail["confirmations"]) == 1
    assert engine.total_passenger_charge(second, "P1") == 100
    second.close()


# ------------------------------------------------------------ HTTP 端到端冒烟

def test_full_http_flow_matches_readme_example(client):
    batch = client.post("/shuttle/batches", json={
        "operator_id": "A", "line_id": "SHUTTLE-1",
        "stations": ["S0", "S1", "S2", "S3"], "travel_minutes": [10, 10, 10],
        "vehicles": [{"vehicle_code": "V1", "capacity": 2,
                      "start_station_index": 0,
                      "available_from": "2026-11-28T08:00:00"}],
    })
    assert batch.status_code == 200
    bid = batch.json()["batch_id"]

    order = client.post(f"/shuttle/batches/{bid}/orders", json={
        "passenger_id": "P1", "card_no": "CARD-1",
        "origin_index": 0, "destination_index": 3,
        "pickup_start": "2026-11-28T09:00:00",
        "pickup_end": "2026-11-28T09:30:00",
        "latest_dropoff": "2026-11-28T10:30:00", "full_fare": 100,
    })
    assert order.status_code == 200
    oid = order.json()["order_id"]

    plan = client.post(f"/shuttle/batches/{bid}/replan", json={})
    assert plan.status_code == 200
    body = plan.json()
    assert body["order_groups"]["scheduled"] == [oid]
    # 规划阶段票款系统没有任何上车。
    assert client.get("/passengers/P1/charges").json() == []

    vid = body["vehicles"][0]["vehicle_id"]
    pick = client.post(f"/shuttle/vehicles/{vid}/confirm",
                       json={"plan_version": 1, "idempotency_key": "pick-1"})
    assert pick.status_code == 200 and pick.json()["action_type"] == "pickup"
    # 接客后票款按既有引擎入账，乘车时刻为方案时刻 09:00。
    charges = client.get("/passengers/P1/charges").json()
    assert len(charges) == 1 and charges[0]["net_charge"] == 100
    assert charges[0]["boarded_at"] == "2026-11-28T09:00:00"
    assert client.get("/debug/invariant").json()["ok"] is True

    drop = client.post(f"/shuttle/vehicles/{vid}/confirm",
                       json={"plan_version": 1, "idempotency_key": "drop-1"})
    assert drop.status_code == 200 and drop.json()["action_type"] == "dropoff"
    detail = client.get(f"/shuttle/batches/{bid}").json()
    assert detail["order_groups"]["delivered"] == [oid]
    # 送达不重复登记：仍只有一笔上车。
    assert len(client.get("/passengers/P1/charges").json()) == 1
    assert client.get("/debug/invariant").json()["ok"] is True
