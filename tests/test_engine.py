"""计价引擎单元测试：换乘组、差额、日上限、跨日切分。"""
from __future__ import annotations

from datetime import datetime

from fare_service import engine
from fare_service.engine import RideInput


def _ride(bid: int, operator: str, line: str, ts: str, fare: int) -> RideInput:
    return RideInput(
        boarding_id=bid,
        operator_id=operator,
        line_id=line,
        boarded_at=datetime.fromisoformat(ts),
        full_fare=fare,
    )


def test_different_operator_or_line_uses_fare_difference_within_window():
    # 首笔 A 公司 L1 全价 100；30 分钟后 B 公司 L2 全价 140 → 差额 40。
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L2", "2026-11-28T08:30:00", 140),
    ]
    out = engine.compute_day(rides, cap=1000)
    assert [(r.boarding_id, r.group_seq, r.position_in_group, r.gross_charge) for r in out] == [
        (1, 1, 1, 100),
        (2, 1, 2, 40),
    ]
    assert sum(r.net_charge for r in out) == 140


def test_lower_fare_in_group_pays_nothing_and_revenue_goes_to_each_operator():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L2", "2026-11-28T08:20:00", 60),
    ]
    out = engine.compute_day(rides, cap=1000)
    assert out[1].gross_charge == 0
    assert out[1].net_charge == 0
    # 每次应收全部归当次运营方，不摊平。
    assert out[0].operator_id == "A" and out[0].net_charge == 100
    assert out[1].operator_id == "B" and out[1].net_charge == 0


def test_same_operator_same_line_opens_new_group_no_transfer():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "A", "L1", "2026-11-28T08:10:00", 100),
    ]
    out = engine.compute_day(rides, cap=1000)
    assert [r.group_seq for r in out] == [1, 2]
    assert [r.gross_charge for r in out] == [100, 100]


def test_same_line_even_different_operator_opens_new_group():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L1", "2026-11-28T08:10:00", 100),
    ]
    out = engine.compute_day(rides, cap=1000)
    assert [r.group_seq for r in out] == [1, 2]


def test_beyond_60_minutes_from_group_first_scan_opens_new_group():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L2", "2026-11-28T08:40:00", 120),   # +40min 同组
        _ride(3, "C", "L3", "2026-11-28T09:05:00", 200),   # 距首刷 65min 新组
    ]
    out = engine.compute_day(rides, cap=1000)
    assert [r.group_seq for r in out] == [1, 1, 2]
    # 第二笔差额 20；第三笔新组全价 200。
    assert [r.gross_charge for r in out] == [100, 20, 200]


def test_exactly_60_minutes_still_in_group():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L2", "2026-11-28T09:00:00", 130),
    ]
    out = engine.compute_day(rides, cap=1000)
    assert [r.group_seq for r in out] == [1, 1]
    assert out[1].gross_charge == 30


def test_daily_cap_charges_in_sequence_no_proportional_split():
    # cap=150：100 + 40 收满 140，第三笔 gross 80 只收 10，第四笔为 0。
    rides = [
        _ride(1, "A", "L1", "2026-11-28T08:00:00", 100),
        _ride(2, "B", "L2", "2026-11-28T08:20:00", 140),   # 差 40
        _ride(3, "C", "L3", "2026-11-28T08:40:00", 220),   # 差 80，仅余 10
        _ride(4, "A", "L4", "2026-11-28T08:50:00", 300),   # 余 0
    ]
    out = engine.compute_day(rides, cap=150)
    assert [r.net_charge for r in out] == [100, 40, 10, 0]
    assert [r.capped for r in out] == [False, False, True, True]
    assert sum(r.net_charge for r in out) == 150


def test_different_dates_never_share_group():
    rides = [
        _ride(1, "A", "L1", "2026-11-28T23:50:00", 100),
        _ride(2, "B", "L2", "2026-11-29T00:10:00", 140),
    ]
    # 两天分别计算（服务层按日切分；这里直接验证同日引擎不会跨天）。
    day1 = engine.compute_day([rides[0]], cap=1000)
    day2 = engine.compute_day([rides[1]], cap=1000)
    assert day1[0].local_date == "2026-11-28"
    assert day2[0].local_date == "2026-11-29"
    assert day1[0].group_seq == day2[0].group_seq == 1
