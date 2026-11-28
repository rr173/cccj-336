"""计价引擎：换乘组划分、组内差额计价、日上限顺序扣减。

规则（均按乘客、按当地日期独立处理，以日为界不同日绝不进同组）：

1. 当日上车按 (上车时刻, 刷卡号) 排序，从第一笔起建立换乘组。
2. 对相邻两次上车：
   - 线路相同（同线路重复上车，含运营方相同或不同）→ 不享受换乘，开新组；
   - 线路不同（运营方或线路不同）时，若距「本组首刷」不超过 60 分钟，
     进入当前组；否则开新组。
   即「运营方与线路都相同不享受换乘」是「同线路重复上车开新组」的特例。
3. 组内第一笔按全价收；后续每笔应收 = max(0, 本次全价 - 组内既往最高全价)。
   每次应收全部归当次上车的运营方，不做任何比例摊平。
4. 一天设总额上限：按排序后的顺序逐笔收，先满足的先扣，收满上限后
   后续笔净额为 0；组价不因上限而重新摊分。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Sequence

from . import config

# 输入的一行（只含计价需要的字段，按 id 对齐返回）。
@dataclass(frozen=True)
class RideInput:
    boarding_id: int
    operator_id: str
    line_id: str
    boarded_at: datetime
    full_fare: int


@dataclass
class ChargeResult:
    boarding_id: int
    local_date: str
    operator_id: str
    group_seq: int
    position_in_group: int
    gross_charge: int       # 日上限前的应收（组规则计算结果）
    net_charge: int         # 日上限顺序扣减后的实际应收
    capped: bool


@dataclass
class _Group:
    seq: int
    first_time: datetime
    max_full_fare: int
    position: int = 0
    rows: list[ChargeResult] = field(default_factory=list)


def _parse_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def compute_day(rides: Sequence[RideInput], cap: int | None = None) -> list[ChargeResult]:
    """计算一名乘客某一天全部上车的计费结果。

    ``rides`` 必须都属于同一当地日期；调用方负责按日切分。
    返回顺序与输入按 (boarded_at, boarding_id) 排序后的顺序一致。
    """
    if cap is None:
        cap = config.daily_cap()

    ordered = sorted(rides, key=lambda r: (r.boarded_at, r.boarding_id))
    groups: list[_Group] = []
    current: _Group | None = None
    prev_line: str | None = None

    for ride in ordered:
        local_date = ride.boarded_at.date().isoformat()
        open_new = False
        if current is None:
            open_new = True
        elif ride.line_id == prev_line:
            # 同线路重复上车（运营方相同/不同都算）：开新组。
            open_new = True
        else:
            # 线路不同；运营方或线路不同本就满足，再看 60 分钟窗口。
            elapsed = (ride.boarded_at - current.first_time).total_seconds()
            if elapsed > config.TRANSFER_WINDOW_MINUTES * 60:
                open_new = True

        if open_new:
            current = _Group(
                seq=len(groups) + 1,
                first_time=ride.boarded_at,
                max_full_fare=ride.full_fare,
                position=1,
            )
            groups.append(current)
            gross = ride.full_fare  # 组内首笔：全价
            position = 1
        else:
            assert current is not None
            # 组内后续笔：只收超过组内既往最高全价的差额，不为负。
            gross = max(0, ride.full_fare - current.max_full_fare)
            current.max_full_fare = max(current.max_full_fare, ride.full_fare)
            current.position += 1
            position = current.position

        current.rows.append(
            ChargeResult(
                boarding_id=ride.boarding_id,
                local_date=local_date,
                operator_id=ride.operator_id,
                group_seq=current.seq,
                position_in_group=position,
                gross_charge=gross,
                net_charge=0,
                capped=False,
            )
        )
        prev_line = ride.line_id

    # 日上限：按排序顺序逐笔收，收满为止，不摊平。
    remaining = cap
    results: list[ChargeResult] = []
    for group in groups:
        for row in group.rows:
            if remaining <= 0:
                row.net_charge = 0
                row.capped = row.gross_charge > 0
            elif row.gross_charge <= remaining:
                row.net_charge = row.gross_charge
                remaining -= row.gross_charge
            else:
                row.net_charge = remaining
                remaining = 0
                row.capped = True
            results.append(row)
    return results


def rebuild_passenger(conn, passenger_id: str) -> int:
    """重算一名乘客所有未撤销上车的计费，并整体替换 charges 行。

    返回重算后该乘客的应收总额（各日净额之和）。
    """
    rows = conn.execute(
        """
        SELECT id, operator_id, line_id, boarded_at, full_fare
          FROM boardings
         WHERE passenger_id = ? AND is_revoked = 0
         ORDER BY boarded_at, card_no
        """,
        (passenger_id,),
    ).fetchall()

    conn.execute("DELETE FROM charges WHERE passenger_id = ?", (passenger_id,))

    by_day: dict[str, list[RideInput]] = {}
    for row in rows:
        dt = _parse_dt(row["boarded_at"])
        by_day.setdefault(dt.date().isoformat(), []).append(
            RideInput(
                boarding_id=row["id"],
                operator_id=row["operator_id"],
                line_id=row["line_id"],
                boarded_at=dt,
                full_fare=row["full_fare"],
            )
        )

    cap = config.daily_cap()
    total = 0
    for day_rides in by_day.values():
        for result in compute_day(day_rides, cap=cap):
            conn.execute(
                """
                INSERT INTO charges
                    (boarding_id, passenger_id, local_date, operator_id,
                     group_seq, position_in_group, gross_charge, net_charge, capped)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.boarding_id,
                    passenger_id,
                    result.local_date,
                    result.operator_id,
                    result.group_seq,
                    result.position_in_group,
                    result.gross_charge,
                    result.net_charge,
                    1 if result.capped else 0,
                ),
            )
            total += result.net_charge
    return total


def total_passenger_charge(conn, passenger_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(net_charge), 0) AS t FROM charges WHERE passenger_id = ?",
        (passenger_id,),
    ).fetchone()
    return int(row["t"])


def operator_receivable(conn, operator_id: str) -> int:
    """某运营方当前全部应收（所有未撤销上车归属于它的净额合计）。"""
    row = conn.execute(
        "SELECT COALESCE(SUM(net_charge), 0) AS t FROM charges WHERE operator_id = ?",
        (operator_id,),
    ).fetchone()
    return int(row["t"])


def global_conservation(conn) -> tuple[bool, dict[str, int]]:
    """守恒检查：全部乘客扣款合计 == 按运营方应收合计 == charges 净额合计。"""
    charge_total = conn.execute(
        "SELECT COALESCE(SUM(net_charge), 0) AS t FROM charges"
    ).fetchone()["t"]
    by_operator_rows = conn.execute(
        "SELECT operator_id, COALESCE(SUM(net_charge), 0) AS t "
        "FROM charges GROUP BY operator_id"
    ).fetchall()
    by_operator = {r["operator_id"]: int(r["t"]) for r in by_operator_rows}
    operator_sum = sum(by_operator.values())
    return charge_total == operator_sum, {
        "charge_total": int(charge_total),
        "operator_sum": int(operator_sum),
        "by_operator": by_operator,
    }
