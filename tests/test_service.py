"""服务/API 测试：重传、补登净差、撤销、日结补差、跨日、并发守恒。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from fare_service import engine, service
from fare_service.models import BoardingIn, RevokeIn, SettlementIn


def _boarding(card, passenger, operator, line, ts, fare, source=None) -> BoardingIn:
    return BoardingIn(
        card_no=card,
        passenger_id=passenger,
        operator_id=operator,
        line_id=line,
        boarded_at=ts,
        full_fare=fare,
        source=source,
    )


# ---------------------------------------------------------------- 重传与冲突

def test_duplicate_card_same_content_is_idempotent(conn):
    p = _boarding("C1", "P1", "A", "L1", "2026-11-28T08:00:00", 100)
    first = service.submit_boarding(conn, p)
    second = service.submit_boarding(conn, p)
    assert first["created"] is True
    assert second["created"] is False
    assert second["change_type"] == "retransmit"
    assert second["net_delta"] == 0
    assert first["boarding_id"] == second["boarding_id"]


def test_duplicate_card_different_content_rejected(client):
    client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A",
        "line_id": "L1", "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })
    resp = client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A",
        "line_id": "L9", "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })
    assert resp.status_code == 409


# ------------------------------------------------ 迟到补登改变已入账换乘并留净差

def test_late_report_changes_existing_transfer_and_records_delta(conn):
    # 先有两笔：A/L1 60，B/L2 90（同组，第二笔应收 30），合计 90。
    service.submit_boarding(
        conn, _boarding("C1", "P1", "A", "L1", "2026-11-28T08:00:00", 60)
    )
    service.submit_boarding(
        conn, _boarding("C2", "P1", "B", "L2", "2026-11-28T08:30:00", 90)
    )
    assert engine.total_passenger_charge(conn, "P1") == 90

    # 迟到补登：08:15 的 A/L9 全价 100，插入后成为组内第二笔。
    # 新顺序：L1(60) -> L9(100, 差40) -> L2(90, 不再超最高100 => 0)
    result = service.submit_boarding(
        conn,
        _boarding("C0", "P1", "A", "L9", "2026-11-28T08:15:00", 100,
                  source="late_report"),
    )
    assert result["change_type"] == "late_report"
    assert result["net_delta"] == 10  # 60+40=100，较原 90 多扣 10
    assert engine.total_passenger_charge(conn, "P1") == 100

    charges = {c["line_id"]: c["net_charge"]
               for c in service.list_passenger_charges(conn, "P1", "2026-11-28")}
    assert charges == {"L1": 60, "L9": 40, "L2": 0}

    adjustments = service.list_passenger_adjustments(conn, "P1")
    late = [a for a in adjustments if a["change_type"] == "late_report"]
    assert len(late) == 1 and late[0]["net_delta"] == 10
    assert late[0]["before_total"] == 90 and late[0]["after_total"] == 100
    assert "补登迟报" in late[0]["reason"]


def test_revoke_recomputes_and_records_negative_delta(conn):
    service.submit_boarding(
        conn, _boarding("C1", "P1", "A", "L1", "2026-11-28T08:00:00", 100)
    )
    service.submit_boarding(
        conn, _boarding("C2", "P1", "B", "L2", "2026-11-28T08:20:00", 140)
    )
    assert engine.total_passenger_charge(conn, "P1") == 140

    out = service.revoke_boarding(conn, RevokeIn(card_no="C1", reason="误记"))
    assert out["change_type"] == "revoke"
    # 撤销首笔后，C2 变成新组首笔，全价 140：净差 140 - 140 = 0
    assert engine.total_passenger_charge(conn, "P1") == 140
    assert out["net_delta"] == 0

    # 再撤销 C2，应收归零，净差 -140。
    out2 = service.revoke_boarding(conn, RevokeIn(card_no="C2", reason="误记"))
    assert out2["net_delta"] == -140
    assert engine.total_passenger_charge(conn, "P1") == 0

    # 重复撤销幂等。
    again = service.revoke_boarding(conn, RevokeIn(card_no="C2", reason="误记"))
    assert again["change_type"] == "revoke_idempotent"
    assert again["net_delta"] == 0


# ------------------------------------------------------------------ 运营方日结

def test_settlement_base_then_supplement_and_negative_carry(conn):
    # A 公司 60，B 公司 30（同组差额归 B），日合计 90，未触上限。
    service.submit_boarding(
        conn, _boarding("C1", "P1", "A", "L1", "2026-11-28T08:00:00", 60)
    )
    service.submit_boarding(
        conn, _boarding("C2", "P1", "B", "L2", "2026-11-28T08:30:00", 90)
    )

    s1 = service.issue_settlement(conn, SettlementIn(operator_id="A"))
    assert s1["settlement_type"] == "base"
    assert s1["amount"] == 60

    # 日结后补登一笔（新组，全价 50 归 A），日合计 140 仍在上限内。
    service.submit_boarding(
        conn, _boarding("C3", "P1", "A", "L3", "2026-11-28T09:30:00", 50)
    )
    summary = service.operator_summary(conn, "A")
    assert summary["current_receivable"] == 110
    assert summary["pending_supplement"] == 50

    s2 = service.issue_settlement(conn, SettlementIn(operator_id="A"))
    assert s2["settlement_type"] == "supplement"
    assert s2["amount"] == 50
    # 已签补差不重复计：再出一次日结金额为 0。
    s3 = service.issue_settlement(conn, SettlementIn(operator_id="A"))
    assert s3["settlement_type"] == "supplement"
    assert s3["amount"] == 0
    assert service.operator_summary(conn, "A")["pending_supplement"] == 0

    # 旧日结不可变：历史三行金额保持 60、50、0。
    history = service.list_settlements(conn, "A")
    assert [h["amount"] for h in history] == [60, 50, 0]


def test_negative_pending_supplement_is_signed_with_next_settlement(conn):
    service.submit_boarding(
        conn, _boarding("C1", "P1", "A", "L1", "2026-11-28T08:00:00", 100)
    )
    base = service.issue_settlement(conn, SettlementIn(operator_id="A"))
    assert base["amount"] == 100

    # 日结后撤销该笔，当前应收降到 0，待结补差为 -100。
    service.revoke_boarding(conn, RevokeIn(card_no="C1", reason="误记"))
    summary = service.operator_summary(conn, "A")
    assert summary["pending_supplement"] == -100

    # 负差随下一单签署：金额 -100，签完待结归零。
    supp = service.issue_settlement(conn, SettlementIn(operator_id="A"))
    assert supp["settlement_type"] == "supplement"
    assert supp["amount"] == -100
    assert service.operator_summary(conn, "A")["pending_supplement"] == 0


def test_cross_date_groups_and_cap_are_per_local_date(client):
    client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A",
        "line_id": "L1", "boarded_at": "2026-11-28T23:50:00", "full_fare": 100,
    })
    client.post("/boardings", json={
        "card_no": "C2", "passenger_id": "P1", "operator_id": "B",
        "line_id": "L2", "boarded_at": "2026-11-29T00:10:00", "full_fare": 140,
    })
    day1 = client.get("/passengers/P1/charges", params={"local_date": "2026-11-28"}).json()
    day2 = client.get("/passengers/P1/charges", params={"local_date": "2026-11-29"}).json()
    assert len(day1) == 1 and day1[0]["group_seq"] == 1 and day1[0]["net_charge"] == 100
    assert len(day2) == 1 and day2[0]["group_seq"] == 1 and day2[0]["net_charge"] == 140


# ------------------------------------------------------------------ 并发与守恒

def test_concurrent_late_reports_keep_conservation(client):
    # 先铺底若干笔。
    for i in range(5):
        client.post("/boardings", json={
            "card_no": f"BASE{i}", "passenger_id": "P1", "operator_id": "A",
            "line_id": f"L{i}", "boarded_at": f"2026-11-28T08:{i:02d}:00",
            "full_fare": 50 + i * 10,
        })

    def post(card: int):
        return client.post("/boardings", json={
            "card_no": f"LATE{card}", "passenger_id": "P1",
            "operator_id": "A" if card % 2 else "B",
            "line_id": f"X{card}",
            "boarded_at": f"2026-11-28T08:0{card}:30",
            "full_fare": 60 + card,
            "source": "late_report",
        })

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(post, range(10)))
    assert all(r.status_code == 200 for r in responses)

    invariant = client.get("/debug/invariant").json()
    assert invariant["ok"] is True

    # 两侧独立加总必须相等。
    charges = client.get("/passengers/P1/charges").json()
    passenger_total = sum(c["net_charge"] for c in charges if not c["is_revoked"])
    operator_a = client.get("/operators/A/summary").json()["current_receivable"]
    operator_b = client.get("/operators/B/summary").json()["current_receivable"]
    assert passenger_total == operator_a + operator_b == invariant["charge_total"]


def test_concurrent_settlement_and_late_report_do_not_lose_money(client):
    client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A",
        "line_id": "L1", "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })

    def settle():
        return client.post("/operators/settlements", json={"operator_id": "A"})

    def late():
        return client.post("/boardings", json={
            "card_no": "C2", "passenger_id": "P1", "operator_id": "A",
            "line_id": "L2", "boarded_at": "2026-11-28T08:20:00",
            "full_fare": 130, "source": "late_report",
        })

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda f: f(), [settle, late, settle, settle]))
    assert all(r.status_code == 200 for r in results)

    summary = client.get("/operators/A/summary").json()
    # 无论操作如何交错，已签基础+已签补差+待结 = 当前应收。
    assert (summary["signed_base"] + summary["signed_supplement"]
            + summary["pending_supplement"]) == summary["current_receivable"]
    assert client.get("/debug/invariant").json()["ok"] is True


def test_revoked_boarding_is_visible_to_passenger(client):
    client.post("/boardings", json={
        "card_no": "C1", "passenger_id": "P1", "operator_id": "A",
        "line_id": "L1", "boarded_at": "2026-11-28T08:00:00", "full_fare": 100,
    })
    client.post("/boardings/revoke", json={"card_no": "C1", "reason": "误记"})
    charges = client.get("/passengers/P1/charges").json()
    assert len(charges) == 1 and charges[0]["is_revoked"] is True
    assert charges[0]["net_charge"] == 0
