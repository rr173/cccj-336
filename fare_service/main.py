"""FastAPI 入口：票款服务 HTTP API。

启动：``uvicorn fare_service.main:app --reload``
环境变量：
  - ``FARE_SQLITE_PATH``：SQLite 文件路径（默认 /workspace/fare_service.db）
  - ``FARE_DAILY_CAP``：每位乘客每日应收上限（整数，默认 1000）

本服务不做真实支付，只记录每次应扣、净差与运营方应收/日结。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Query

from . import db, engine, service
from .models import (
    AdjustmentOut,
    BoardingIn,
    BoardingResult,
    ChargeOut,
    InvariantOut,
    OperatorSummary,
    RevokeIn,
    SettlementIn,
    SettlementOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = get_conn()
    db.init_db(conn)
    yield


app = FastAPI(title="公交票款服务", version="1.0.0", lifespan=lifespan)


def get_conn() -> sqlite3.Connection:
    conn = getattr(app.state, "_conn", None)
    if conn is None:
        conn = db.connect()
        db.init_db(conn)
        app.state._conn = conn
    return conn


ConnDep = Annotated[sqlite3.Connection, Depends(get_conn)]


@app.post("/boardings", response_model=BoardingResult, tags=["上车"])
def submit_boarding(payload: BoardingIn, conn: ConnDep):
    """登记上车；重复刷卡号仅允许同内容重传（幂等）。

    boarded_at 早于当前时刻即按补登迟报处理，重算后产生净差记录。
    """
    return service.submit_boarding(conn, payload)


@app.post("/boardings/revoke", response_model=BoardingResult, tags=["上车"])
def revoke_boarding(payload: RevokeIn, conn: ConnDep):
    """撤销确认为误记的上车；重复撤销幂等，不重复计差。"""
    return service.revoke_boarding(conn, payload)


@app.get("/passengers/{passenger_id}/charges", response_model=list[ChargeOut], tags=["乘客"])
def passenger_charges(
    passenger_id: str,
    conn: ConnDep,
    local_date: Annotated[str | None, Query(description="YYYY-MM-DD，可选")] = None,
):
    """乘客查看每次应扣（含被日上限截断为 0 的笔与已撤销笔）。"""
    return service.list_passenger_charges(conn, passenger_id, local_date)


@app.get(
    "/passengers/{passenger_id}/adjustments",
    response_model=list[AdjustmentOut],
    tags=["乘客"],
)
def passenger_adjustments(passenger_id: str, conn: ConnDep):
    """乘客查看因补登/撤销产生的净差及理由。"""
    return service.list_passenger_adjustments(conn, passenger_id)


@app.get("/operators/{operator_id}/summary", response_model=OperatorSummary, tags=["运营方"])
def operator_summary(operator_id: str, conn: ConnDep):
    """当前应收、已签基础/补差、待结补差（可为负）。"""
    return service.operator_summary(conn, operator_id)


@app.post("/operators/settlements", response_model=SettlementOut, tags=["运营方"])
def issue_settlement(payload: SettlementIn, conn: ConnDep):
    """出具日结：首次为 base，其后一律为 supplement；旧日结不可改。"""
    return service.issue_settlement(conn, payload)


@app.get(
    "/operators/{operator_id}/settlements",
    response_model=list[SettlementOut],
    tags=["运营方"],
)
def list_settlements(operator_id: str, conn: ConnDep):
    return service.list_settlements(conn, operator_id)


@app.get("/debug/invariant", response_model=InvariantOut, tags=["运维"])
def invariant(conn: ConnDep):
    """守恒自检：乘客扣款合计必须等于按运营方应收合计。"""
    ok, info = engine.global_conservation(conn)
    return {
        "ok": ok,
        "charge_total": info["charge_total"],
        "operator_sum": info["operator_sum"],
        "by_operator": info["by_operator"],
        "detail": "守恒成立" if ok else "扣款与运营方应收不一致",
    }
