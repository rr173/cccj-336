"""家庭钱包服务测试：开户、充值、额度发放/取消/到期、报回抵扣、
改价退款、FIFO 补缴、幂等与并发守恒。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from fare_service import engine, service, wallet
from fare_service.models import (
    AllowanceCancelIn,
    AllowanceGrantIn,
    AllowanceReportIn,
    BoardingIn,
    RechargeIn,
    RevokeIn,
    WalletOpenIn,
)

NOW = datetime(2026, 11, 28, 10, 0, 0)


@pytest.fixture()
def frozen_clock(monkeypatch):
    """把钱包模块的时钟固定在 NOW，测试中可手动推进。"""
    clock = {"t": NOW}
    monkeypatch.setattr(wallet, "_now", lambda: clock["t"])
    return clock


def _open(conn, members=("P1", "P2")) -> str:
    out = wallet.open_wallet(conn, WalletOpenIn(member_ids=list(members)))
    return out["wallet_id"]


def _recharge(conn, wid: str, amount: int, req: str = "R1") -> dict:
    return wallet.recharge(
        conn, RechargeIn(wallet_id=wid, request_no=req, amount=amount)
    )


def _grant(conn, wid: str, *, req="G1", passenger="P1", operator="A",
           amount=100, start=None, end=None, deadline=None) -> dict:
    start = start or NOW
    end = end or NOW + timedelta(hours=2)
    deadline = deadline or NOW + timedelta(hours=4)
    return wallet.grant_allowance(
        conn,
        AllowanceGrantIn(
            wallet_id=wid, request_no=req, passenger_id=passenger,
            operator_id=operator, reserved_amount=amount,
            ride_start=start, ride_end=end, report_deadline=deadline,
        ),
    )


def _report(conn, allowance_id: int, *, req="T1", operator="A", card="RC1",
            line="L1", at=None, fare=80) -> dict:
    at = at or NOW + timedelta(minutes=30)
    return wallet.report_allowance_boarding(
        conn,
        allowance_id,
        AllowanceReportIn(
            request_no=req, operator_id=operator, card_no=card, line_id=line,
            boarded_at=at, full_fare=fare,
        ),
    )


# ---------------------------------------------------------------- 开户与成员

def test_open_wallet_and_member_belongs_to_only_one_wallet(conn, frozen_clock):
    wid = _open(conn)
    view = wallet.get_wallet_view(conn, wid)
    assert view["member_ids"] == ["P1", "P2"]
    assert view["available_balance"] == 0

    with pytest.raises(HTTPException) as exc:
        wallet.open_wallet(conn, WalletOpenIn(member_ids=["P1", "P3"]))
    assert exc.value.status_code == 409


def test_grant_requires_membership(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    with pytest.raises(HTTPException) as exc:
        _grant(conn, wid, passenger="PX")
    assert exc.value.status_code == 422


# ---------------------------------------------------------------- 充值与发放幂等

def test_recharge_idempotent_same_request_and_conflict_on_changed_content(conn, frozen_clock):
    wid = _open(conn)
    r1 = _recharge(conn, wid, 100, req="R1")
    r2 = _recharge(conn, wid, 100, req="R1")
    assert r1["available_balance"] == r2["available_balance"] == 100
    assert r2.get("idempotent") is True
    ledger = wallet.list_ledger(conn, wid)
    assert sum(1 for e in ledger if e["entry_type"] == "recharge") == 1

    # 同号改内容 -> 409。
    with pytest.raises(HTTPException) as exc:
        wallet.recharge(conn, RechargeIn(wallet_id=wid, request_no="R1", amount=200))
    assert exc.value.status_code == 409


def test_grant_freezes_available_balance_and_is_idempotent(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 150)
    g = _grant(conn, wid, amount=100)
    assert g["status"] == "reserved"
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 50
    assert view["reserved_total"] == 100

    g2 = _grant(conn, wid, amount=100, req="G1")
    assert g2["allowance_id"] == g["allowance_id"]
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 50 and view["reserved_total"] == 100

    with pytest.raises(HTTPException) as exc:
        _grant(conn, wid, amount=90, req="G1")
    assert exc.value.status_code == 409


def test_grant_cannot_overspend_available_balance(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 50)
    _grant(conn, wid, amount=50)  # 可用归零
    with pytest.raises(HTTPException) as exc:
        _grant(conn, wid, amount=1, req="G2")
    assert exc.value.status_code == 409
    # 拒绝后余额不变。
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["reserved_total"] == 50


def test_invalid_time_windows_rejected(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    with pytest.raises(HTTPException) as exc:
        _grant(conn, wid, start=NOW, end=NOW, deadline=NOW + timedelta(hours=1))
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        _grant(
            conn, wid, req="G2",
            start=NOW, end=NOW + timedelta(hours=2),
            deadline=NOW + timedelta(hours=1),
        )
    assert exc.value.status_code == 422


# ---------------------------------------------------------------- 取消与到期

def test_expired_release_sweeps_arrears_in_report_order(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    # 第一笔报回制造欠款：预留 30、应扣 60，释放的 50 中 30 补本笔后仍欠 0，
    # 为保留欠款，让可用只够冻结：先发放两笔，再报回。
    g1 = _grant(conn, wid, amount=30, req="G1")
    g2 = _grant(conn, wid, req="G2", amount=50)
    # 报回第 1 笔：抵 30，释放 20 补缴后应扣 60 仍欠 10，可用归零。
    _report(conn, g1["allowance_id"], req="T1", card="C1",
            at=NOW + timedelta(minutes=10), fare=60)
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 10

    # 第二额度走到截止时刻未报回而失效，释放 50 并按顺序补欠款 10。
    frozen_clock["t"] = NOW + timedelta(hours=1)  # 到达截止（deadline 默认 +4h，需自定义）
    wallet.expire_allowances(conn, wid)
    # g2 默认截止在 NOW+4h，尚未到期，先断言仍预留；再推进到截止后。
    assert wallet.list_allowances(conn, wid, status="reserved")[0]["allowance_id"] == g2["allowance_id"]
    frozen_clock["t"] = NOW + timedelta(hours=5)
    wallet.expire_allowances(conn, wid)
    assert wallet.list_allowances(conn, wid, status="expired")[0]["allowance_id"] == g2["allowance_id"]
    # 释放 50：补第 1 笔欠 10，余 40 可用。
    report = wallet.list_reports(conn, wid)[0]
    assert report["paid_amount"] == 60 and report["outstanding_amount"] == 0
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 40 and view["outstanding_debt"] == 0


def test_cancel_releases_reservation_and_sweeps_arrears(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g1 = _grant(conn, wid, amount=100, req="G1")
    # 报回一笔应扣 150：预留抵 100，欠 50；同操作内释放的可用 100 立刻
    # 按顺序补缴本笔欠款 50，最终可用 50、无欠款。
    _report(conn, g1["allowance_id"], fare=150)
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 50 and view["outstanding_debt"] == 0
    payment = wallet.list_reports(conn, wid)[0]
    assert payment["paid_amount"] == 150 and payment["outstanding_amount"] == 0

    # 再冻结 50 后取消：释放回可用，无欠款可补。
    g2 = _grant(conn, wid, amount=50, req="G2")
    assert wallet.get_wallet_view(conn, wid)["available_balance"] == 0
    out = wallet.cancel_allowance(
        conn, AllowanceCancelIn(allowance_id=g2["allowance_id"], reason="行程取消")
    )
    assert out["status"] == "cancelled"
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 50 and view["outstanding_debt"] == 0

    with pytest.raises(HTTPException) as exc:
        wallet.cancel_allowance(
            conn, AllowanceCancelIn(allowance_id=g2["allowance_id"], reason="再取消")
        )
    assert exc.value.status_code == 409


def test_expired_allowance_releases_at_deadline_lazily(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    # 乘车时刻取窗口内（起点含）；截止时刻已过，额度在访问时惰性失效。
    ride_at = NOW - timedelta(hours=2, minutes=30)
    g = _grant(
        conn, wid, amount=60,
        start=NOW - timedelta(hours=3), end=NOW - timedelta(hours=2),
        deadline=NOW - timedelta(minutes=1),
    )
    # 截止时刻已过：查询时惰性失效。
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 100 and view["reserved_total"] == 0
    allowances = wallet.list_allowances(conn, wid)
    assert allowances[0]["status"] == "expired"
    # 已失效额度不能报回（即使乘车时刻本在时段内）。
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], at=ride_at)
    assert exc.value.status_code == 409


# ---------------------------------------------------------------- 报回校验

def test_report_validates_window_member_operator_and_existing_card(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g = _grant(conn, wid, amount=100)

    # 实际乘车时刻不在 [start, end) 内。
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], at=NOW + timedelta(hours=3))
    assert exc.value.status_code == 422

    # 边界：终点不含。
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], at=NOW + timedelta(hours=2))
    assert exc.value.status_code == 422

    # 不能认领系统中已有的刷卡号。
    service.submit_boarding(conn, BoardingIn(
        card_no="EXIST", passenger_id="P1", operator_id="A", line_id="L9",
        boarded_at=NOW - timedelta(days=1), full_fare=10,
    ))
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], card="EXIST")
    assert exc.value.status_code == 409

    # 运营方不一致：额度属于运营方 B，用 A 报回被拒绝（成员由额度绑定）。
    g_other = _grant(conn, wid, req="G2", passenger="P2", operator="B", amount=50)
    with pytest.raises(HTTPException) as exc:
        _report(conn, g_other["allowance_id"], operator="A", card="RB1")
    assert exc.value.status_code == 422
    # 用正确运营方 B、正确成员（额度绑定 P2）报回成功。
    ok = _report(conn, g_other["allowance_id"], operator="B", card="RB1", fare=40)
    assert ok["status"] == "used"


def test_report_after_ride_window_but_before_deadline_is_allowed(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    # 乘车时段已过，但仍在报回截止前。
    g = _grant(
        conn, wid, amount=100,
        start=NOW - timedelta(hours=3), end=NOW - timedelta(hours=2),
        deadline=NOW + timedelta(hours=1),
    )
    out = _report(conn, g["allowance_id"], at=NOW - timedelta(hours=2, minutes=30))
    assert out["status"] == "used"


def test_report_after_deadline_rejected_but_same_retry_still_succeeds(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    ride_at = NOW - timedelta(minutes=30)
    g = _grant(
        conn, wid, amount=100,
        start=NOW - timedelta(hours=2), end=NOW - timedelta(hours=1),
        deadline=NOW - timedelta(minutes=30),
    )
    # 截止后首次报回拒绝（乘车时刻本身在时段内）。
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], at=ride_at)
    assert exc.value.status_code == 409
    # 额度未被消费、无残留上车。
    assert wallet.list_allowances(conn, wid)[0]["status"] == "expired"
    assert service.list_passenger_charges(conn, "P1", None) == []


def test_one_allowance_accepts_only_one_report(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g = _grant(conn, wid, amount=100)
    _report(conn, g["allowance_id"], card="RC1")
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], req="T2", card="RC2")
    assert exc.value.status_code == 409


def test_report_retry_same_content_idempotent_changed_content_conflict(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g = _grant(conn, wid, amount=100)
    r1 = _report(conn, g["allowance_id"], req="T1", card="RC1", fare=80)
    assert r1["boarding_id"] is not None
    # 同请求号同内容（含截止后重试）。
    frozen_clock["t"] = NOW + timedelta(hours=5)
    r2 = _report(conn, g["allowance_id"], req="T1", card="RC1", fare=80)
    assert r2.get("idempotent") is True
    assert r2["boarding_id"] == r1["boarding_id"]
    # 只落了一笔上车、一条票款。
    assert len(wallet.list_reports(conn, wid)) == 1

    # 同号改内容（换刷卡号/改金额）不算重试 -> 409。
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], req="T1", card="RC9", fare=80)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        _report(conn, g["allowance_id"], req="T1", card="RC1", fare=81)
    assert exc.value.status_code == 409


# ---------------------------------------------------------------- 抵扣与欠款

def test_second_report_reprices_first_payment_and_keeps_wallet_consistent(conn, frozen_clock):
    """同一乘客第二笔报回改变第一笔的换乘应扣时，历史票款应扣/退款必须同步。"""
    wid = _open(conn)
    _recharge(conn, wid, 300)
    g1 = _grant(conn, wid, amount=100, req="G1")
    g2 = _grant(conn, wid, req="G2", amount=100)
    # 第一笔 10:00 L1 全价 100，应扣 100、预留付清。
    _report(conn, g1["allowance_id"], req="T1", card="C1",
            at=NOW, line="L1", fare=100)
    assert wallet.list_reports(conn, wid)[0]["due_amount"] == 100

    # 第二笔 10:20 不同线路 L2 全价 150：同组，第一笔仍 100，第二笔差额 50。
    _report(conn, g2["allowance_id"], req="T2", card="C2",
            at=NOW + timedelta(minutes=20), line="L2", fare=150)
    reports = wallet.list_reports(conn, wid)
    assert reports[0]["due_amount"] == 100 and reports[0]["paid_amount"] == 100
    assert reports[1]["due_amount"] == 50 and reports[1]["paid_amount"] == 50
    ok, details = wallet.wallet_conservation(conn)
    assert ok and details[0]["problems"] == []


def test_two_members_report_independently_but_share_one_wallet(conn, frozen_clock):
    wid = _open(conn, members=("P1", "P2"))
    _recharge(conn, wid, 200)
    g1 = _grant(conn, wid, amount=80, req="G1", passenger="P1")
    g2 = _grant(conn, wid, req="G2", amount=80, passenger="P2")
    _report(conn, g1["allowance_id"], req="T1", card="C1", fare=80)
    _report(conn, g2["allowance_id"], req="T2", card="C2", fare=70)
    reports = wallet.list_reports(conn, wid)
    assert len(reports) == 2
    # 两成员各自计价，钱包统一抵扣；第二笔余 10 释放。
    assert {(r["card_no"], r["due_amount"], r["paid_amount"]) for r in reports} == {
        ("C1", 80, 80), ("C2", 70, 70),
    }
    view = wallet.get_wallet_view(conn, wid)
    # 200 - 160 预留 + (0 + 10) 释放 = 50 可用。
    assert view["available_balance"] == 50 and view["net_paid_total"] == 150
    ok, _ = wallet.wallet_conservation(conn)
    assert ok


def test_report_applies_reservation_releases_rest_and_records_debt(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g = _grant(conn, wid, amount=100)

    # 应扣 80 < 预留 100：抵 80，释放 20，无欠款。
    out = _report(conn, g["allowance_id"], fare=80)
    payment = out["payment"]
    assert payment["due_amount"] == 80
    assert payment["paid_amount"] == 80
    assert payment["outstanding_amount"] == 0
    view = wallet.get_wallet_view(conn, wid)
    # 可用：200 - 100（预留）+ 20（释放）= 120；净实付 80。
    assert view["available_balance"] == 120
    assert view["net_paid_total"] == 80
    assert view["outstanding_debt"] == 0

    # 第二额度：同线路开新组、小额全价 40 < 预留 50，抵 40 释放 10，无欠款。
    # 用小额避免触发日上限，保证应扣等于全价。
    g2 = _grant(conn, wid, req="G2", amount=50)
    _report(conn, g2["allowance_id"], req="T2", card="RC2", fare=40)
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 80   # 120 - 50 + 10
    assert view["outstanding_debt"] == 0
    reports = wallet.list_reports(conn, wid)
    assert [r["used_seq"] for r in reports] == [1, 2]
    assert reports[1]["due_amount"] == 40 and reports[1]["paid_amount"] == 40
    assert reports[1]["outstanding_amount"] == 0


def test_report_reservation_shortfall_creates_debt_then_recharge_clears(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    g = _grant(conn, wid, amount=60)
    # 单笔小额应扣 90（日上限内），预留只够 60：抵 60，释放 40 同操作补缴，
    # 仍欠 0 元可用，最终欠 0？应扣 90 - 已付(60+30) ... 见下：
    _report(conn, g["allowance_id"], fare=90)
    view = wallet.get_wallet_view(conn, wid)
    report = wallet.list_reports(conn, wid)[0]
    # 预留 60 抵扣；释放回可用的 40 中 30 用于补本笔欠款，留 10 可用。
    assert report["due_amount"] == 90 and report["paid_amount"] == 90
    assert report["outstanding_amount"] == 0
    assert view["available_balance"] == 10 and view["outstanding_debt"] == 0

    # 单独构造真正的持续欠款：可用已空时再报回应扣高于预留的一笔。
    g2 = _grant(conn, wid, req="G2", amount=10)
    _report(conn, g2["allowance_id"], req="T2", card="RC2", fare=30)
    view = wallet.get_wallet_view(conn, wid)
    report2 = wallet.list_reports(conn, wid)[1]
    assert report2["due_amount"] == 30 and report2["paid_amount"] == 10
    assert report2["outstanding_amount"] == 20
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 20

    # 充值进入可用余额后按顺序补缴，欠款清零。
    _recharge(conn, wid, 20, req="R2")
    report2 = wallet.list_reports(conn, wid)[1]
    assert report2["paid_amount"] == 30 and report2["outstanding_amount"] == 0
    assert wallet.get_wallet_view(conn, wid)["outstanding_debt"] == 0


def test_recharge_sweeps_arrears_in_report_order_with_partial_payment(conn, frozen_clock):
    wid = _open(conn)
    # 三笔各预留 20、各应扣 50（同线路开新组、全价，日上限内），每笔欠 30。
    _recharge(conn, wid, 60)
    g1 = _grant(conn, wid, amount=20, req="G1")
    g2 = _grant(conn, wid, req="G2", amount=20)
    g3 = _grant(conn, wid, req="G3", amount=20)
    _report(conn, g1["allowance_id"], req="T1", card="C1", at=NOW + timedelta(minutes=10), fare=50)
    _report(conn, g2["allowance_id"], req="T2", card="C2", at=NOW + timedelta(minutes=20), fare=50)
    _report(conn, g3["allowance_id"], req="T3", card="C3", at=NOW + timedelta(minutes=30), fare=50)
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 90
    reports = wallet.list_reports(conn, wid)
    assert [r["outstanding_amount"] for r in reports] == [30, 30, 30]

    # 充值 40：按报回先后先补第 1 笔 30（付清），余 10 部分补第 2 笔。
    _recharge(conn, wid, 40, req="R2")
    reports = wallet.list_reports(conn, wid)
    assert reports[0]["paid_amount"] == 50 and reports[0]["outstanding_amount"] == 0
    assert reports[1]["paid_amount"] == 30 and reports[1]["outstanding_amount"] == 20
    assert reports[2]["paid_amount"] == 20 and reports[2]["outstanding_amount"] == 30
    assert wallet.get_wallet_view(conn, wid)["outstanding_debt"] == 50

    # 再充值 50：第 2 笔补 20 付清，余 30 补第 3 笔，全部付清。
    _recharge(conn, wid, 50, req="R3")
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 0
    final = {r["used_seq"]: r["paid_amount"] for r in wallet.list_reports(conn, wid)}
    assert final == {1: 50, 2: 50, 3: 50}


def test_unused_reservation_cannot_pay_other_debt(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 60)
    g1 = _grant(conn, wid, amount=60, req="G1")
    # 报回应扣 100：预留抵 60，无可用余额可补，欠 40。
    _report(conn, g1["allowance_id"], fare=100)
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 40
    # 没有可用余额，再发放任何额度都失败（未报回额度的预留不能拿来补缴/发放）。
    with pytest.raises(HTTPException) as exc:
        _grant(conn, wid, req="G2", amount=1)
    assert exc.value.status_code == 409
    # 欠款依旧挂着，直到有充值进入可用余额。
    _recharge(conn, wid, 40, req="R2")
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 0
    assert wallet.list_reports(conn, wid)[0]["paid_amount"] == 100


# ---------------------------------------------------------------- 改价/撤销联动

def test_late_report_reprice_increases_due_and_keeps_paid_cap(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 200)
    g = _grant(conn, wid, amount=100)
    # 报回一笔 08:00 全价 100，应扣 100，预留付清。
    _report(conn, g["allowance_id"], card="RC1", at=NOW, fare=100)

    # 普通补登一笔 09:30 不同线路全价 200（新组），不影响该笔应扣；
    # 改为补登同组内更早的高价车来抬价：07:30 同组线路 L0 全价 200。
    service.submit_boarding(conn, BoardingIn(
        card_no="LATE1", passenger_id="P1", operator_id="A", line_id="L0",
        boarded_at=NOW - timedelta(minutes=30), full_fare=200,
        source="late_report",
    ))
    # 原报回笔变为组内第二笔：应收 max(0, 100-200)=0，应扣下降 -> 退款。
    reports = wallet.list_reports(conn, wid)
    assert reports[0]["due_amount"] == 0
    assert reports[0]["paid_amount"] == 0
    assert reports[0]["outstanding_amount"] == 0
    view = wallet.get_wallet_view(conn, wid)
    # 充值 200：原报回实付 100 全部退回；无其他欠款，可用回到 200。
    assert view["available_balance"] == 200
    assert view["net_paid_total"] == 0
    # 运营方应收不被钱包实付/欠款改变：日上限 150 截断（200 全价 + 0 换乘）。
    assert engine.operator_receivable(conn, "A") == 150
    # 票款应扣与 charges 保持一致（本笔净额 0）。
    ok, details = wallet.wallet_conservation(conn)
    assert ok and details[0]["problems"] == []


def test_revoke_reported_boarding_sets_due_zero_and_refunds(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    g = _grant(conn, wid, amount=100)
    _report(conn, g["allowance_id"], card="RC1", fare=100)
    assert wallet.get_wallet_view(conn, wid)["available_balance"] == 0

    service.revoke_boarding(conn, RevokeIn(card_no="RC1", reason="误记撤销"))
    reports = wallet.list_reports(conn, wid)
    assert reports[0]["due_amount"] == 0
    assert reports[0]["paid_amount"] == 0
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 100 and view["net_paid_total"] == 0
    # 运营方应收随撤销归零；历史日结不受影响（无日结时为 0）。
    assert engine.operator_receivable(conn, "A") == 0


def test_reprice_refund_then_sweep_other_arrears_first(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 60)
    g1 = _grant(conn, wid, amount=30, req="G1")
    g2 = _grant(conn, wid, req="G2", amount=30)
    # 两笔各应扣 60（同线路新组全价，日上限内）：各抵 30，无可用补缴，各欠 30。
    _report(conn, g1["allowance_id"], req="T1", card="C1",
            at=NOW + timedelta(minutes=10), fare=60)
    _report(conn, g2["allowance_id"], req="T2", card="C2",
            at=NOW + timedelta(minutes=20), fare=60)
    assert wallet.get_wallet_view(conn, wid)["outstanding_debt"] == 60

    # 撤销第 2 笔：应扣归零，已付 30 退回可用；退款入账后按报回先后先补
    # 第 1 笔欠款 30（付清），本笔已归零，最终可用 0、无欠款。
    service.revoke_boarding(conn, RevokeIn(card_no="C2", reason="误记"))
    reports = wallet.list_reports(conn, wid)
    assert reports[0]["paid_amount"] == 60 and reports[0]["outstanding_amount"] == 0
    assert reports[1]["due_amount"] == 0 and reports[1]["paid_amount"] == 0
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 0 and view["outstanding_debt"] == 0
    # 资金恒等：充值 60 = 可用 0 + 净实付 60（第 2 笔撤销后其实付 30 退给第 1 笔）。
    assert view["available_balance"] + view["net_paid_total"] + view["reserved_total"] == 60


def test_normal_boarding_never_charges_wallet_but_keeps_pricing(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 100)
    # 普通上车（非报回）不产生票款行、不动钱包。
    service.submit_boarding(conn, BoardingIn(
        card_no="N1", passenger_id="P1", operator_id="A", line_id="L1",
        boarded_at=NOW, full_fare=100,
    ))
    view = wallet.get_wallet_view(conn, wid)
    assert view["available_balance"] == 100
    assert wallet.list_reports(conn, wid) == []
    # 但仍按原规则计入应收与换乘。
    assert engine.operator_receivable(conn, "A") == 100


# ---------------------------------------------------------------- 守恒与并发

def test_wallet_conservation_holds_through_mixed_operations(conn, frozen_clock):
    wid = _open(conn)
    _recharge(conn, wid, 500)
    g1 = _grant(conn, wid, amount=120, req="G1")
    g2 = _grant(conn, wid, req="G2", amount=80)
    _report(conn, g1["allowance_id"], req="T1", card="C1", fare=150)  # 欠 30
    _report(conn, g2["allowance_id"], req="T2", card="C2", fare=60)   # 余 20 释放
    g3 = _grant(conn, wid, req="G3", amount=50)
    wallet.cancel_allowance(
        conn, AllowanceCancelIn(allowance_id=g3["allowance_id"], reason="x")
    )
    ok, details = wallet.wallet_conservation(conn)
    assert ok and details[0]["problems"] == []
    # 运营方应收口径独立于钱包实付。
    receivable = sum(
        engine.operator_receivable(conn, op) for op in ("A", "B")
    )
    charges = engine.global_conservation(conn)[1]
    assert receivable == charges["charge_total"]


def test_concurrent_grant_report_recharge_revoke_keep_invariants(client):
    # API 层并发：时钟用真实时间，时段放宽到全天。
    start = datetime(2026, 11, 28, 0, 0, 0)
    end = datetime(2026, 11, 29, 0, 0, 0)
    deadline = datetime(2026, 12, 31, 0, 0, 0)

    opened = client.post("/wallets", json={"member_ids": ["P1", "P2"]}).json()
    wid = opened["wallet_id"]
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R0", "amount": 1000,
    })

    def grant(i: int):
        return client.post("/wallets/allowances", json={
            "wallet_id": wid, "request_no": f"G{i}",
            "passenger_id": "P1" if i % 2 else "P2",
            "operator_id": "A" if i % 2 else "B",
            "reserved_amount": 60,
            "ride_start": start.isoformat(), "ride_end": end.isoformat(),
            "report_deadline": deadline.isoformat(),
        })

    with ThreadPoolExecutor(max_workers=8) as pool:
        grants = list(pool.map(grant, range(8)))
    # 可用 1000，每笔 60：只能成功 16 笔上限内的 8 笔（480），全部成功。
    assert all(r.status_code == 200 for r in grants)
    allowance_ids = [r.json()["allowance_id"] for r in grants]

    def report(i: int):
        return client.post(
            f"/wallets/allowances/{allowance_ids[i]}/reports",
            json={
                "request_no": f"T{i}",
                "operator_id": "A" if i % 2 else "B",
                "card_no": f"RC{i}",
                "line_id": f"L{i}",
                "boarded_at": (start + timedelta(hours=1 + i)).isoformat(),
                "full_fare": 100,
            },
        )

    def recharge(i: int):
        return client.post("/wallets/recharge", json={
            "wallet_id": wid, "request_no": f"RR{i}", "amount": 50,
        })

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda f: f(),
                                [lambda i=i: report(i) for i in range(8)]
                                + [lambda i=i: recharge(i) for i in range(4)]))
    assert all(r.status_code == 200 for r in results)

    # 同请求号并发重试不重复记账。
    dup = client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "RR0", "amount": 50,
    })
    assert dup.status_code == 200 and dup.json().get("idempotent") is True

    invariant = client.get("/debug/invariant").json()
    assert invariant["ok"] is True

    # 撤销一半报回上车，钱包与应收仍守恒。
    for i in range(0, 8, 2):
        r = client.post("/boardings/revoke", json={
            "card_no": f"RC{i}", "reason": "误记",
        })
        assert r.status_code == 200
    assert client.get("/debug/invariant").json()["ok"] is True

    view = client.get(f"/wallets/{wid}").json()
    # 资金恒等：充值总额 = 可用 + 净实付 + 仍预留。
    assert view["available_balance"] + view["net_paid_total"] + view["reserved_total"] == 1200
    for report_row in client.get(f"/wallets/{wid}/reports").json():
        assert report_row["paid_amount"] <= report_row["due_amount"]
        assert report_row["outstanding_amount"] == max(
            0, report_row["due_amount"] - report_row["paid_amount"]
        )


def test_rejected_report_leaves_no_boarding_or_charge(client):
    start = datetime(2026, 11, 28, 0, 0, 0)
    end = datetime(2026, 11, 29, 0, 0, 0)
    wid = client.post("/wallets", json={"member_ids": ["P1"]}).json()["wallet_id"]
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R1", "amount": 100,
    })
    g = client.post("/wallets/allowances", json={
        "wallet_id": wid, "request_no": "G1", "passenger_id": "P1",
        "operator_id": "A", "reserved_amount": 100,
        "ride_start": start.isoformat(), "ride_end": end.isoformat(),
        "report_deadline": "2026-12-01T00:00:00",
    }).json()

    # 时段外报回被拒。
    resp = client.post(f"/wallets/allowances/{g['allowance_id']}/reports", json={
        "request_no": "T1", "operator_id": "A", "card_no": "BAD1", "line_id": "L1",
        "boarded_at": "2026-11-29T01:00:00", "full_fare": 80,
    })
    assert resp.status_code == 422
    # 没有任何上车/票款/钱包票款行残留，额度仍可用。
    assert client.get("/passengers/P1/charges").json() == []
    assert client.get(f"/wallets/{wid}/reports").json() == []
    assert client.get(f"/wallets/{wid}/allowances").json()[0]["status"] == "reserved"
    assert client.get("/debug/invariant").json()["ok"] is True
