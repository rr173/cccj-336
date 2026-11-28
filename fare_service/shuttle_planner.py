"""接驳车拼车调度规划器。

硬约束（任何方案必须满足）：

- 每辆车从「已确认到达的站点与时刻」之后延续；可在站点等候，停站上下客
  不额外耗时，行驶时间按走廊相邻站分钟数累加（车辆可折返）。
- 接客实际时刻必须落在订单允许接客的闭区间 ``[pickup_start, pickup_end]``；
  送达时刻不得晚于 ``latest_dropoff``。
- 任何行驶区段载客数不超过车辆容量；同一订单由一辆车先接后送。
- 已上车未送达的乘客钉在原车上，必须送到原终点；其余未上车订单允许换车
  或暂不安排。

优化目标（满足硬约束后）：

1. 安排尽可能多的未上车订单；
2. 数量相同时，取按发单顺序字典序最小的订单序号列表。

规模上限：3 辆车、8 个站点、10 笔未结束订单。实现上用「子集枚举 +
带 Pareto 记忆化的深度优先搜索」：未上车订单最多 10 笔，子集至多
2^10=1024 个；DFS 深度不超过 20（每笔订单接、送各一个动作），并以
「同物理状态下各车时刻分量更优」做支配剪枝，规模内可快速返回。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations
from typing import Any


# ---------------------------------------------------------------- 数据结构

@dataclass(frozen=True)
class Corridor:
    """双向走廊：站点按顺序排列，相邻站之间给定正整数行驶分钟数。"""

    stations: tuple[str, ...]
    travel_minutes: tuple[int, ...]

    def travel_minutes_between(self, i: int, j: int) -> int:
        """站点 i 到站点 j 的行驶分钟数（双向同价，相邻分钟累加）。"""
        if i == j:
            return 0
        lo, hi = (i, j) if i < j else (j, i)
        return sum(self.travel_minutes[lo:hi])

    @property
    def station_count(self) -> int:
        return len(self.stations)


@dataclass(frozen=True)
class VehicleSpec:
    vehicle_id: int
    vehicle_code: str
    capacity: int


@dataclass(frozen=True)
class OrderSpec:
    order_id: int
    passenger_id: str
    origin_index: int
    destination_index: int
    pickup_start: datetime
    pickup_end: datetime
    latest_dropoff: datetime
    full_fare: int
    # 已上车未送达的订单钉死在该车上；未上车订单为 None。
    onboard_vehicle_id: int | None


@dataclass
class VehicleState:
    """车辆在规划起点的真实状态（来自最新已确认事实）。"""

    spec: VehicleSpec
    station: int
    time: datetime
    onboard: tuple[int, ...]          # 已在车乘客的订单 id（钉车）
    confirmed_count: int              # 本车已确认动作数（新动作 seq 从该值起）


@dataclass
class PlannedAction:
    vehicle_id: int
    seq: int
    station_index: int
    action_time: datetime
    action_type: str                  # pickup / dropoff
    order_id: int


# ---------------------------------------------------------------- 可行性搜索

# 订单进度：0=尚未接，1=已在车，2=已送达。
_UNSERVED = 0
_ONBOARD = 1
_DELIVERED = 2


class _FeasibilitySolver:
    """对给定必做订单集合做 DFS 可行性搜索。

    记忆化以「每车（站点，在车订单集合）+ 全局订单进度」为物理状态签名，
    保存该签名下互不支配的各车时刻向量；若再次到达同签名且每辆车时刻都
    不早于已记录的某个向量（可等候 ⇒ 时刻越早越优），则剪枝。
    """

    def __init__(
        self,
        corridor: Corridor,
        vehicles: list[VehicleState],
        orders: list[OrderSpec],
        selected_order_ids: frozenset[int],
    ) -> None:
        self.corridor = corridor
        self.vehicles = vehicles
        self.orders_by_id = {o.order_id: o for o in orders}
        self.selected = selected_order_ids
        # 初始在车乘客（已确认上车、尚未送达）：进度置为在车并钉车。
        self.order_state: dict[int, int] = {oid: _UNSERVED for oid in selected_order_ids}
        self.vehicle_station = [v.station for v in vehicles]
        self.vehicle_time = [v.time for v in vehicles]
        self.vehicle_onboard: list[set[int]] = [set(v.onboard) for v in vehicles]
        for idx, v in enumerate(vehicles):
            for oid in v.onboard:
                self.order_state[oid] = _ONBOARD
        self.vehicle_of_order: dict[int, int] = {}
        for idx, v in enumerate(vehicles):
            for oid in v.onboard:
                self.vehicle_of_order[oid] = idx
        self._memo: dict[Any, list[tuple[datetime, ...]]] = {}

    # ------------------------------------------------------------ 签名与支配
    def _signature(self) -> tuple[Any, ...]:
        vehicle_part = tuple(
            (self.vehicle_station[i], tuple(sorted(self.vehicle_onboard[i])))
            for i in range(len(self.vehicles))
        )
        order_part = tuple(sorted(self.order_state.items()))
        return vehicle_part + order_part

    def _dominated(self, signature: tuple[Any, ...]) -> bool:
        times = tuple(self.vehicle_time)
        kept = self._memo.setdefault(signature, [])
        for earlier in kept:
            if all(earlier[i] <= times[i] for i in range(len(times))):
                return True
        # 丢弃被当前向量支配的旧向量，保留 Pareto 前沿。
        kept[:] = [t for t in kept if any(t[i] < times[i] for i in range(len(times)))]
        kept.append(times)
        return False

    # ------------------------------------------------------------ 候选动作
    def _candidates(self) -> list[tuple[int, int, str]]:
        """返回 (车辆下标, 订单 id, 动作类型) 候选列表，确定顺序保证可复现。"""
        candidates: list[tuple[int, int, str]] = []
        for vi, vehicle in enumerate(self.vehicles):
            # 先送后接：同站先落客再上客，避免容量被占满时误入死路。
            for oid in sorted(self.vehicle_onboard[vi]):
                candidates.append((vi, oid, "dropoff"))
            if len(self.vehicle_onboard[vi]) >= vehicle.spec.capacity:
                continue  # 容量已满：只能先送达，不能再接客。
            for oid in sorted(self.order_state):
                if self.order_state[oid] != _UNSERVED:
                    continue
                order = self.orders_by_id[oid]
                if order.onboard_vehicle_id is not None:
                    # 钉车订单若尚未在车集合中（理论不会发生），只允许原车接。
                    if order.onboard_vehicle_id != vehicle.spec.vehicle_id:
                        continue
                candidates.append((vi, oid, "pickup"))
        return candidates

    def _apply(self, vi: int, oid: int, action_type: str) -> tuple[bool, datetime]:
        """执行一个候选动作；返回 (是否可行, 动作时刻)。不修改状态（由调用方回滚）。"""
        vehicle = self.vehicles[vi]
        order = self.orders_by_id[oid]
        target_station = (
            order.destination_index if action_type == "dropoff" else order.origin_index
        )
        travel = self.corridor.travel_minutes_between(
            self.vehicle_station[vi], target_station
        )
        arrival = self.vehicle_time[vi] + timedelta(minutes=travel)
        if action_type == "pickup":
            # 可在站点等候：实际接客时刻 = max(到达, 窗口起点)，且不得超过窗口终点。
            actual = max(arrival, order.pickup_start)
            if actual > order.pickup_end:
                return False, actual
            # 直达送达都赶不上最晚送达时刻 ⇒ 该接客不可行，提前剪枝。
            direct = self.corridor.travel_minutes_between(
                order.origin_index, order.destination_index
            )
            if actual + timedelta(minutes=direct) > order.latest_dropoff:
                return False, actual
            return True, actual
        # 送达不得超时。
        if arrival > order.latest_dropoff:
            return False, arrival
        return True, arrival

    def _do(self, vi: int, oid: int, action_type: str, station: int,
            action_time: datetime) -> None:
        self.vehicle_station[vi] = station
        self.vehicle_time[vi] = action_time
        if action_type == "pickup":
            self.vehicle_onboard[vi].add(oid)
            self.vehicle_of_order[oid] = vi
            self.order_state[oid] = _ONBOARD
        else:
            self.vehicle_onboard[vi].discard(oid)
            self.order_state[oid] = _DELIVERED

    def _undo(self, vi: int, oid: int, action_type: str, prev_station: int,
              prev_time: datetime) -> None:
        self.vehicle_station[vi] = prev_station
        self.vehicle_time[vi] = prev_time
        if action_type == "pickup":
            self.vehicle_onboard[vi].discard(oid)
            self.vehicle_of_order.pop(oid, None)
            self.order_state[oid] = _UNSERVED
        else:
            self.vehicle_onboard[vi].add(oid)
            self.vehicle_of_order[oid] = vi
            self.order_state[oid] = _ONBOARD

    def search(self, path: list[PlannedAction]) -> bool:
        if all(state == _DELIVERED for state in self.order_state.values()):
            return True
        signature = self._signature()
        if self._dominated(signature):
            return False
        for vi, oid, action_type in self._candidates():
            order = self.orders_by_id[oid]
            target_station = (
                order.destination_index if action_type == "dropoff"
                else order.origin_index
            )
            ok, action_time = self._apply(vi, oid, action_type)
            if not ok:
                continue
            prev_station, prev_time = self.vehicle_station[vi], self.vehicle_time[vi]
            self._do(vi, oid, action_type, target_station, action_time)
            path.append(PlannedAction(
                vehicle_id=self.vehicles[vi].spec.vehicle_id,
                seq=-1,  # 由调用方在成功后统一编号
                station_index=target_station,
                action_time=action_time,
                action_type=action_type,
                order_id=oid,
            ))
            if self.search(path):
                return True
            path.pop()
            self._undo(vi, oid, action_type, prev_station, prev_time)
        return False


def _run_solver(
    corridor: Corridor,
    vehicles: list[VehicleState],
    orders: list[OrderSpec],
    selected: frozenset[int],
) -> list[PlannedAction] | None:
    solver = _FeasibilitySolver(corridor, vehicles, orders, selected)
    path: list[PlannedAction] = []
    if not solver.search(path):
        return None
    # 按车辆内顺序重新编号 seq（从各车 confirmed_count 起）。
    per_vehicle_counter = {v.spec.vehicle_id: v.confirmed_count for v in vehicles}
    for action in path:
        action.seq = per_vehicle_counter[action.vehicle_id]
        per_vehicle_counter[action.vehicle_id] += 1
    return path


# ---------------------------------------------------------------- 未安排原因

def _unscheduled_reason(
    corridor: Corridor,
    vehicles: list[VehicleState],
    orders: list[OrderSpec],
    mandatory: frozenset[int],
    order: OrderSpec,
    alone_feasible: bool,
) -> str:
    """对未入选订单给出具体中文原因。

    ``alone_feasible`` 表示该订单单独加入必做集合是否可行（调用方已算过，
    避免重复 DFS）。
    """
    # 1) 是否有车能在接客窗口内到达上车站（忽略其他订单，最宽松可达性）。
    reachable = False
    for v in vehicles:
        travel = corridor.travel_minutes_between(v.station, order.origin_index)
        earliest_arrival = v.time + timedelta(minutes=travel)
        earliest_pickup = max(earliest_arrival, order.pickup_start)
        if earliest_pickup <= order.pickup_end:
            reachable = True
            break
    if not reachable:
        return "接客窗口内无车辆可从当前已确认位置到达上车站"
    # 2) 即使接到后直达也无法按时送达。
    direct = corridor.travel_minutes_between(
        order.origin_index, order.destination_index
    )
    if order.pickup_start + timedelta(minutes=direct) > order.latest_dropoff:
        return "上车站直达终点仍超过最晚送达时刻"
    # 3) 单独可行但未入选：只可能是最优组合里没有它（被发单顺序取舍）。
    if alone_feasible:
        return "受最优安排数量与发单顺序取舍，本次未安排"
    # 4) 其余归为受在车乘客/容量等联动约束。
    return "受已确认在车乘客、容量或时刻联动约束，无可行安排"


# ---------------------------------------------------------------- 主入口

@dataclass
class PlanResult:
    feasible: bool
    actions: list[PlannedAction] = field(default_factory=list)
    scheduled_order_ids: list[int] = field(default_factory=list)
    unscheduled: dict[int, str] = field(default_factory=dict)
    reason: str | None = None


def build_plan(
    corridor: Corridor,
    vehicles: list[VehicleState],
    orders: list[OrderSpec],
) -> PlanResult:
    """生成满足硬约束且优化目标最优的后续动作方案。

    ``orders`` 包含批次内所有未结束且未取消的订单；已上车订单
    （``onboard_vehicle_id`` 非空）为必做且钉车，其余为可安排的未上车订单。
    """
    mandatory = frozenset(
        o.order_id for o in orders if o.onboard_vehicle_id is not None
    )
    optional = [o for o in orders if o.onboard_vehicle_id is None]

    # 第一步：已上车乘客必须能按时送达；否则整体无可行方案，调用方保留原状态。
    mandatory_actions = _run_solver(corridor, vehicles, orders, mandatory)
    if mandatory_actions is None:
        return PlanResult(
            feasible=False,
            reason="已上车乘客无法在各自最晚送达时刻前送达原终点，无可行方案，原状态保留",
        )

    # 第二步：筛出「单独加入必做集合都不可行」的订单，附带原因，不参与子集枚举。
    infeasible_alone: dict[int, str] = {}
    alone_feasible: dict[int, bool] = {}
    candidates: list[OrderSpec] = []
    for order in optional:
        feasible_alone = _run_solver(
            corridor, vehicles, orders, mandatory | {order.order_id}
        ) is not None
        alone_feasible[order.order_id] = feasible_alone
        if not feasible_alone:
            infeasible_alone[order.order_id] = _unscheduled_reason(
                corridor, vehicles, orders, mandatory, order, feasible_alone
            )
        else:
            candidates.append(order)

    # 第三步：从大到小枚举子集；同规模按发单顺序（id 升序）组合的字典序，
    # 第一个可行子集即「数量最多 + 序号列表字典序最小」。
    optional_ids = sorted(o.order_id for o in candidates)
    best_actions: list[PlannedAction] | None = None
    best_subset: frozenset[int] | None = None
    for size in range(len(optional_ids), -1, -1):
        for combo in combinations(optional_ids, size):
            selected = mandatory | frozenset(combo)
            actions = _run_solver(corridor, vehicles, orders, selected)
            if actions is not None:
                best_actions = actions
                best_subset = frozenset(combo)
                break
        if best_actions is not None:
            break

    assert best_actions is not None and best_subset is not None
    unscheduled = dict(infeasible_alone)
    order_by_id = {o.order_id: o for o in orders}
    for oid in optional_ids:
        if oid not in best_subset:
            unscheduled.setdefault(
                oid,
                _unscheduled_reason(
                    corridor, vehicles, orders, mandatory,
                    order_by_id[oid], alone_feasible[oid],
                ),
            )
    return PlanResult(
        feasible=True,
        actions=best_actions,
        scheduled_order_ids=sorted(best_subset),
        unscheduled=unscheduled,
    )
