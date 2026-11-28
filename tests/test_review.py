"""票款复核单测试：开案固定明细、会签与可见性、失效/刷新、并发、出单与否决。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from fare_service import review, service, wallet
from fare_service.models import (
    AllowanceGrantIn,
    AllowanceReportIn,
    BoardingIn,
    RechargeIn,
    RevokeIn,
    WalletOpenIn,
)

AGENT = {"X-Actor-Role": "agent"}
DAY = "2026-11-28"


def _operator(op: str) -> dict[str, str]:
    return {"X-Actor-Role": "operator", "X-Operator-Id": op}


def _board(client, card, operator="A", line="L1", at="2026-11-28T08:00:00", fare=100):
    return client.post("/boardings", json={
        "card_no": card, "passenger_id": "P1", "operator_id": operator,
        "line_id": line, "boarded_at": at, "full_fare": fare,
    })


def _open_case(client, passenger="P1", day=DAY) -> dict:
    resp = client.post("/review/cases", json={
        "passenger_id": passenger, "local_date": day,
    }, headers=AGENT)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sign(client, case_id: int, op: str):
    return client.post(f"/review/cases/{case_id}/sign", headers=_operator(op))


def _issue(client, case_id: int, version_no: int):
    return client.post(f"/review/cases/{case_id}/issue", json={
        "version_no": version_no,
    }, headers=AGENT)


# ---------------------------------------------------------------- 开案与快照

def test_case_snapshot_lists_all_live_rides_with_operator_and_current_due(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    # 同组换乘：不同线路，分钟窗口内，需付差额 40。
    _board(client, "C2", operator="B", line="L2", at="2026-11-28T08:20:00", fare=140)
    _board(client, "C3", operator="A", line="L3", at="2026-11-28T19:00:00", fare=50)

    case = _open_case(client)
    assert case["status"] == "open"
    assert case["active_version_no"] == 1
    version = case["versions"][0]
    assert version["status"] == "active"
    assert version["participants"] == ["A", "B"]
    assert version["pending_operators"] == ["A", "B"]
    assert version["ready_to_issue"] is False
    assert [i["card_no"] for i in version["items"]] == ["C1", "C2", "C3"]
    dues = {i["card_no"]: i["due_amount"] for i in version["items"]}
    # 测试夹具日上限 150：100 + 40 已用 140，C3 被顺序截断为 10。
    assert dues == {"C1": 100, "C2": 40, "C3": 10}
    # 普通上车没有实付/欠款两项。
    for item in version["items"]:
        assert item["is_wallet_reported"] is False
        assert "paid_amount" not in item and "outstanding_amount" not in item
    assert version["total_due"] == 150


def test_snapshot_only_includes_that_passenger_and_unrevoked_rides(client):
    _board(client, "C1", at="2026-11-28T08:00:00")
    _board(client, "C2", at="2026-11-28T09:00:00")
    _board(client, "C9", at="2026-11-28T10:00:00")
    # 另一名乘客（同钱包成员）与另一日期的上车不应出现。
    client.post("/boardings", json={
        "card_no": "O1", "passenger_id": "P2", "operator_id": "A", "line_id": "L1",
        "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })
    client.post("/boardings", json={
        "card_no": "O2", "passenger_id": "P1", "operator_id": "A", "line_id": "L1",
        "boarded_at": "2026-11-29T08:00:00", "full_fare": 100,
    })
    client.post("/boardings/revoke", json={"card_no": "C9", "reason": "误记"})

    case = _open_case(client)
    cards = [i["card_no"] for i in case["versions"][0]["items"]]
    assert cards == ["C1", "C2"]


def test_wallet_reported_item_discloses_paid_and_outstanding_only_for_it(client, monkeypatch):
    # 固定钱包时钟，保证报回在时段/截止内。
    now = datetime(2026, 11, 28, 10, 0, 0)
    monkeypatch.setattr(wallet, "_now", lambda: now)
    wid = client.post("/wallets", json={"member_ids": ["P1"]}).json()["wallet_id"]
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R1", "amount": 60,
    })
    g = client.post("/wallets/allowances", json={
        "wallet_id": wid, "request_no": "G1", "passenger_id": "P1",
        "operator_id": "A", "reserved_amount": 60,
        "ride_start": now.isoformat(),
        "ride_end": (now + timedelta(hours=2)).isoformat(),
        "report_deadline": (now + timedelta(hours=4)).isoformat(),
    }).json()
    # 应扣 100，预留 60 全部抵扣，欠款 40。
    client.post(f"/wallets/allowances/{g['allowance_id']}/reports", json={
        "request_no": "T1", "operator_id": "A", "card_no": "RC1", "line_id": "L1",
        "boarded_at": (now + timedelta(minutes=10)).isoformat(), "full_fare": 100,
    })
    _board(client, "C1", operator="B", line="L9", at="2026-11-28T12:00:00", fare=30)

    case = _open_case(client)
    items = {i["card_no"]: i for i in case["versions"][0]["items"]}
    assert items["RC1"]["is_wallet_reported"] is True
    assert items["RC1"]["due_amount"] == 100
    assert items["RC1"]["paid_amount"] == 60
    assert items["RC1"]["outstanding_amount"] == 40
    assert items["C1"]["is_wallet_reported"] is False
    assert "paid_amount" not in items["C1"]


def test_second_open_case_for_same_passenger_day_rejected(client):
    _board(client, "C1")
    _open_case(client)
    resp = client.post("/review/cases", json={
        "passenger_id": "P1", "local_date": DAY,
    }, headers=AGENT)
    assert resp.status_code == 409


# ---------------------------------------------------------------- 会签与可见性

def test_signatures_and_operator_visibility(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    _board(client, "C2", operator="B", line="L2", at="2026-11-28T08:20:00", fare=140)
    case = _open_case(client)
    cid = case["case_id"]

    # A 会签；重复会签只计一次。
    signed = _sign(client, cid, "A").json()
    assert signed["idempotent"] is False
    again = _sign(client, cid, "A").json()
    assert again["idempotent"] is True
    progress = {p["operator_id"]: p["signed"] for p in again["signature_progress"]}
    assert progress == {"A": True, "B": False}
    assert again["pending_operators"] == ["B"]

    # 运营方只看到自己参与的版本。
    a_view = client.get(f"/review/cases/{cid}", headers=_operator("A")).json()
    assert [v["version_no"] for v in a_view["versions"]] == [1]
    # 未参与的运营方看不到案件（404），也不泄露存在。
    assert client.get(f"/review/cases/{cid}", headers=_operator("Z")).status_code == 404
    assert client.get(
        f"/review/cases/{cid}/versions/1", headers=_operator("Z")
    ).status_code == 404

    # 客服看全部参与方与签署进度。
    agent_view = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert agent_view["versions"][0]["pending_operators"] == ["B"]


def test_operator_cannot_issue_or_refresh(client):
    _board(client, "C1")
    case = _open_case(client)
    cid = case["case_id"]
    assert client.post(f"/review/cases/{cid}/issue", json={"version_no": 1},
                       headers=_operator("A")).status_code == 403
    assert client.post(f"/review/cases/{cid}/refresh",
                       headers=_operator("A")).status_code == 403


def test_agent_cannot_sign(client):
    _board(client, "C1")
    cid = _open_case(client)["case_id"]
    assert client.post(f"/review/cases/{cid}/sign", headers=AGENT).status_code == 403


def test_issue_requires_all_signatures_and_active_version(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    _board(client, "C2", operator="B", line="L2", at="2026-11-28T08:20:00", fare=140)
    cid = _open_case(client)["case_id"]

    assert _issue(client, cid, 1).status_code == 409  # 尚未会签
    _sign(client, cid, "A")
    assert _issue(client, cid, 1).status_code == 409  # 仍缺 B
    _sign(client, cid, "B")
    assert _issue(client, cid, 9).status_code == 409  # 非当前有效版

    sheet = _issue(client, cid, 1)
    assert sheet.status_code == 200
    body = sheet.json()
    assert body["total_due"] == 140
    assert body["case_status"] == "closed"
    assert [i["card_no"] for i in body["items"]] == ["C1", "C2"]

    # 重复出单被拒（一案一单）。
    assert _issue(client, cid, 1).status_code == 409


def test_empty_version_can_be_issued_directly_by_agent(client):
    # 当日无有效上车：依据为空、无参与方，客服可直接出单。
    case = _open_case(client)
    version = case["versions"][0]
    assert version["items"] == [] and version["participants"] == []
    assert version["ready_to_issue"] is True
    resp = _issue(client, case["case_id"], 1)
    assert resp.status_code == 200
    assert resp.json()["total_due"] == 0


# ---------------------------------------------------------------- 失效与刷新

def test_late_report_invalidates_version_and_old_signatures_never_revive(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")

    # 补登插入组内第二笔，改变明细 -> 当前依据失效。
    resp = client.post("/boardings", json={
        "card_no": "C2", "passenger_id": "P1", "operator_id": "A", "line_id": "L2",
        "boarded_at": "2026-11-28T08:20:00", "full_fare": 140, "source": "late_report",
    })
    assert resp.status_code == 200

    case = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert case["active_version_no"] is None
    assert case["versions"][0]["status"] == "invalidated"
    assert "失效" in case["versions"][0]["invalidation_reason"]

    # 不能对已失效版出单，也不能再会签旧版。
    assert _issue(client, cid, 1).status_code == 409
    assert _sign(client, cid, "A").status_code == 409

    # 撤销这笔，明细恢复到原样；旧版会签也不复活。
    client.post("/boardings/revoke", json={"card_no": "C2", "reason": "误记"})
    case = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert case["versions"][0]["status"] == "invalidated"
    assert _sign(client, cid, "A").status_code == 409


def test_retransmit_and_revoke_idempotent_do_not_invalidate(client):
    _board(client, "C1", operator="A", at="2026-11-28T08:00:00", fare=100)
    _board(client, "C2", operator="A", line="L5", at="2026-11-28T09:00:00", fare=60)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")

    # 同内容重传：明细无变化。
    client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A", "line_id": "L1",
        "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })
    # 撤销再重复撤销：第二次幂等。
    client.post("/boardings/revoke", json={"card_no": "C2", "reason": "误记"})
    # 撤销会改变明细，先刷新，再测重复撤销。
    case = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert case["active_version_no"] is None
    refreshed = client.post(f"/review/cases/{cid}/refresh", headers=AGENT).json()
    assert refreshed["active_version_no"] == 2
    _sign(client, cid, "A")
    client.post("/boardings/revoke", json={"card_no": "C2", "reason": "再撤销"})
    case = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert case["active_version_no"] == 2  # 幂等撤销不改明细


def test_balance_topup_changing_only_paid_invalidates(client, monkeypatch):
    now = datetime(2026, 11, 28, 10, 0, 0)
    monkeypatch.setattr(wallet, "_now", lambda: now)
    wid = client.post("/wallets", json={"member_ids": ["P1"]}).json()["wallet_id"]
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R1", "amount": 60,
    })
    g = client.post("/wallets/allowances", json={
        "wallet_id": wid, "request_no": "G1", "passenger_id": "P1",
        "operator_id": "A", "reserved_amount": 60,
        "ride_start": now.isoformat(),
        "ride_end": (now + timedelta(hours=2)).isoformat(),
        "report_deadline": (now + timedelta(hours=4)).isoformat(),
    }).json()
    client.post(f"/wallets/allowances/{g['allowance_id']}/reports", json={
        "request_no": "T1", "operator_id": "A", "card_no": "RC1", "line_id": "L1",
        "boarded_at": (now + timedelta(minutes=10)).isoformat(), "full_fare": 100,
    })
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")

    # 再充值 40：只补缴欠款（实付 60 -> 100），应扣不变；仍属明细变化 -> 失效。
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R2", "amount": 40,
    })
    case = client.get(f"/review/cases/{cid}", headers=AGENT).json()
    assert case["active_version_no"] is None
    assert case["versions"][0]["status"] == "invalidated"

    # 刷新后新版显示更新后的实付、欠款清零，须重新会签。
    refreshed = client.post(f"/review/cases/{cid}/refresh", headers=AGENT).json()
    item = refreshed["versions"][-1]["items"][0]
    assert item["paid_amount"] == 100 and item["outstanding_amount"] == 0
    assert refreshed["versions"][-1]["pending_operators"] == ["A"]


def test_refresh_recomputes_participants_and_requires_resign(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    _board(client, "C2", operator="B", line="L2", at="2026-11-28T08:20:00", fare=140)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")
    _sign(client, cid, "B")

    # B 的车被撤销，只剩 A 参与；旧版失效。
    client.post("/boardings/revoke", json={"card_no": "C2", "reason": "误记"})
    refused = client.post(f"/review/cases/{cid}/refresh", headers=AGENT)
    assert refused.status_code == 200
    v2 = refused.json()["versions"][-1]
    assert v2["version_no"] == 2
    assert v2["participants"] == ["A"]
    # 仍在参与的 A 也必须重签（旧版会签不沿用）。
    assert v2["pending_operators"] == ["A"]
    assert _issue(client, cid, 2).status_code == 409
    _sign(client, cid, "A")
    assert _issue(client, cid, 2).status_code == 200


def test_cross_member_fifo_sweep_invalidates_other_members_case(client, monkeypatch):
    """同钱包成员的退款按 FIFO 补缴到另一成员报回票款时，也应使其依据失效。"""
    now = datetime(2026, 11, 28, 10, 0, 0)
    monkeypatch.setattr(wallet, "_now", lambda: now)
    wid = client.post("/wallets", json={"member_ids": ["P1", "P2"]}).json()["wallet_id"]
    client.post("/wallets/recharge", json={
        "wallet_id": wid, "request_no": "R1", "amount": 100,
    })

    def grant(req: str, passenger: str, amount: int) -> int:
        return client.post("/wallets/allowances", json={
            "wallet_id": wid, "request_no": req, "passenger_id": passenger,
            "operator_id": "A", "reserved_amount": amount,
            "ride_start": now.isoformat(),
            "ride_end": (now + timedelta(hours=2)).isoformat(),
            "report_deadline": (now + timedelta(hours=4)).isoformat(),
        }).json()["allowance_id"]

    def report(aid: int, req: str, card: str, at, fare: int):
        return client.post(f"/wallets/allowances/{aid}/reports", json={
            "request_no": req, "operator_id": "A", "card_no": card,
            "line_id": "L1", "boarded_at": at.isoformat(), "full_fare": fare,
        })

    # P1 报回 50：预留 20，抵扣后其余按顺序补缴，最终付清，可用余额 50。
    g1 = grant("G1", "P1", 20)
    report(g1, "T1", "RC1", now + timedelta(minutes=10), 50)

    # P2 报回 100（同线路开新组，全价）：预留 10 后可用 40 补缴，仍欠 50。
    g2 = grant("G2", "P2", 10)
    report(g2, "T2", "RC2", now + timedelta(minutes=20), 100)

    p2_cid = client.post("/review/cases", json={
        "passenger_id": "P2", "local_date": DAY,
    }, headers=AGENT).json()["case_id"]
    item = client.get(
        f"/review/cases/{p2_cid}/versions/1", headers=AGENT
    ).json()["items"][0]
    assert item["card_no"] == "RC2"
    assert item["paid_amount"] == 50 and item["outstanding_amount"] == 50
    client.post(f"/review/cases/{p2_cid}/sign", headers=_operator("A"))

    # 撤销 P1 的报回上车（P1 不是本案乘客）：退款 50 进入可用余额，按 FIFO
    # 补缴 P2 的欠款，改变 P2 报回票款实付 -> P2 的未结案依据随之失效。
    client.post("/boardings/revoke", json={"card_no": "RC1", "reason": "误记"})
    p2 = client.get(f"/review/cases/{p2_cid}", headers=AGENT).json()
    assert p2["active_version_no"] is None
    assert p2["versions"][-1]["status"] == "invalidated"


def test_refresh_rejected_while_current_version_valid(client):
    _board(client, "C1")
    cid = _open_case(client)["case_id"]
    assert client.post(f"/review/cases/{cid}/refresh", headers=AGENT).status_code == 409


def test_operator_sees_only_versions_it_participated_in(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    _board(client, "C2", operator="B", line="L2", at="2026-11-28T08:20:00", fare=140)
    cid = _open_case(client)["case_id"]

    # 撤销 B 的车 -> 旧版失效；刷新后 B 不再是参与方。
    client.post("/boardings/revoke", json={"card_no": "C2", "reason": "误记"})
    client.post(f"/review/cases/{cid}/refresh", headers=AGENT)

    b_view = client.get(f"/review/cases/{cid}", headers=_operator("B")).json()
    # B 仍能看到自己参与过的第 1 版，但看不到第 2 版。
    assert [v["version_no"] for v in b_view["versions"]] == [1]
    assert b_view["active_version_no"] is None
    assert client.get(
        f"/review/cases/{cid}/versions/2", headers=_operator("B")
    ).status_code == 404
    # B 已不是当前版的参与方，不能会签。
    assert _sign(client, cid, "B").status_code == 403
    # A 能看到两版，且只有第 2 版是当前有效版。
    a_view = client.get(f"/review/cases/{cid}", headers=_operator("A")).json()
    assert [v["version_no"] for v in a_view["versions"]] == [1, 2]
    assert a_view["active_version_no"] == 2


# ---------------------------------------------------------------- 历史不变

def test_issued_sheet_is_immutable_and_does_not_block_business(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")
    sheet = _issue(client, cid, 1).json()
    sheet_id = sheet["sheet_id"]

    # 出单后补登/撤销不改历史复核单，也不阻断原有业务。
    client.post("/boardings", json={
        "card_no": "C2", "passenger_id": "P1", "operator_id": "A", "line_id": "L2",
        "boarded_at": "2026-11-28T09:00:00", "full_fare": 50, "source": "late_report",
    })
    client.post("/boardings/revoke", json={"card_no": "C1", "reason": "误记"})
    # 新的开案（已结案则可再开同乘客同日的新案）。
    resp = client.post("/review/cases", json={
        "passenger_id": "P1", "local_date": DAY,
    }, headers=AGENT)
    assert resp.status_code == 200
    # 日结照常可用。
    assert client.post("/operators/settlements", json={"operator_id": "A"}).status_code == 200

    history = client.get(f"/review/sheets/{sheet_id}", headers=AGENT).json()
    assert history["total_due"] == sheet["total_due"] == 100
    assert [i["card_no"] for i in history["items"]] == ["C1"]
    assert history["issued_at"] is not None
    # 案件已结案后不能再会签/刷新。
    assert _sign(client, cid, "A").status_code == 409
    assert client.post(f"/review/cases/{cid}/refresh", headers=AGENT).status_code == 409


def test_sheet_visible_to_participating_operator_only(client):
    _board(client, "C1", operator="A", at="2026-11-28T08:00:00", fare=100)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")
    sheet_id = _issue(client, cid, 1).json()["sheet_id"]
    assert client.get(f"/review/sheets/{sheet_id}", headers=_operator("A")).status_code == 200
    assert client.get(f"/review/sheets/{sheet_id}", headers=_operator("Z")).status_code == 404
    # 客服查询列表。
    listing = client.get("/review/sheets", headers=AGENT,
                         params={"passenger_id": "P1"}).json()
    assert [s["sheet_id"] for s in listing] == [sheet_id]


# ---------------------------------------------------------------- 并发

def test_concurrent_late_report_prevents_issue_with_stale_version(client):
    _board(client, "C1", operator="A", line="L1", at="2026-11-28T08:00:00", fare=100)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")

    def late():
        return client.post("/boardings", json={
            "card_no": "C2", "passenger_id": "P1", "operator_id": "A", "line_id": "L2",
            "boarded_at": "2026-11-28T08:20:00", "full_fare": 140,
            "source": "late_report",
        })

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda f: f(), [late, lambda: _issue(client, cid, 1)]))
    # 无论先后：若改账先生效，出单必须被拒；若出单先生效，改账照常。
    assert results[0].status_code == 200
    if results[1].status_code == 200:
        # 出单生效在改账之前：复核单记录的是改账前的明细。
        sheet = results[1].json()
        assert [i["card_no"] for i in sheet["items"]] == ["C1"]
    else:
        assert results[1].status_code == 409
    # 守恒与复核自检均通过，绝不出现「用失效依据结案」。
    assert client.get("/debug/invariant").json()["ok"] is True


def test_concurrent_issue_only_one_succeeds(client):
    _board(client, "C1", operator="A", at="2026-11-28T08:00:00", fare=100)
    cid = _open_case(client)["case_id"]
    _sign(client, cid, "A")

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: _issue(client, cid, 1), range(4)))
    assert sum(1 for r in results if r.status_code == 200) == 1
    assert all(r.status_code in (200, 409) for r in results)
    sheets = client.get("/review/sheets", headers=AGENT).json()
    assert len(sheets) == 1


# ---------------------------------------------------------------- 服务层直接调用

def test_service_layer_flow_with_conservation(conn):
    service.submit_boarding(conn, BoardingIn(
        card_no="S1", passenger_id="P1", operator_id="A", line_id="L1",
        boarded_at=datetime(2026, 11, 28, 8, 0), full_fare=100,
    ))
    case = review.create_case(conn, "P1", DAY)
    cid = case["case_id"]
    review.sign_case(conn, cid, "A")
    with pytest.raises(HTTPException) as exc:
        review.issue_sheet(conn, cid, 99)
    assert exc.value.status_code == 409
    sheet = review.issue_sheet(conn, cid, 1)
    assert sheet["total_due"] == 100
    ok, problems = review.review_conservation(conn)
    assert ok and problems == []
