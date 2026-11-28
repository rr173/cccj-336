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

from fastapi import Depends, FastAPI, Header, HTTPException, Query

from . import db, engine, review, service, shuttle, wallet
from .models import (
    AdjustmentOut,
    AllowanceCancelIn,
    AllowanceGrantIn,
    AllowanceReportIn,
    BoardingIn,
    BoardingResult,
    ChargeOut,
    InvariantOut,
    OperatorSummary,
    RechargeIn,
    ReviewCaseIn,
    ReviewIssueIn,
    RevokeIn,
    SettlementIn,
    SettlementOut,
    ShuttleBatchIn,
    ShuttleCancelIn,
    ShuttleConfirmIn,
    ShuttleOrderIn,
    WalletOpenIn,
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


# ---------------------------------------------------------------- 家庭钱包

@app.post("/wallets", tags=["家庭钱包"])
def open_wallet(payload: WalletOpenIn, conn: ConnDep):
    """开立家庭钱包；成员开户时确定，每人最多归属一个钱包。"""
    return wallet.open_wallet(conn, payload)


@app.post("/wallets/recharge", tags=["家庭钱包"])
def recharge_wallet(payload: RechargeIn, conn: ConnDep):
    """充值（内部记账，不接支付）；同请求号同内容重试幂等，随后按顺序补缴欠款。"""
    return wallet.recharge(conn, payload)


@app.get("/wallets/{wallet_id}", tags=["家庭钱包"])
def get_wallet(wallet_id: str, conn: ConnDep):
    """可用余额、仍预留合计、累计净实付、未付票款欠款与成员。"""
    return wallet.get_wallet_view(conn, wallet_id)


@app.get("/wallets/{wallet_id}/allowances", tags=["家庭钱包"])
def list_wallet_allowances(
    wallet_id: str,
    conn: ConnDep,
    status: Annotated[str | None, Query(
        description="可选：reserved / used / cancelled / expired"
    )] = None,
):
    """额度列表（含仍预留的额度与每笔报回的应扣/已付/欠款）。"""
    return wallet.list_allowances(conn, wallet_id, status)


@app.get("/wallets/{wallet_id}/reports", tags=["家庭钱包"])
def list_wallet_reports(wallet_id: str, conn: ConnDep):
    """每笔报回票款的应扣、已付与欠款，按报回成功先后排序。"""
    return wallet.list_reports(conn, wallet_id)


@app.get("/wallets/{wallet_id}/ledger", tags=["家庭钱包"])
def list_wallet_ledger(wallet_id: str, conn: ConnDep):
    """钱包资金流水（充值、冻结、释放、抵扣、退款、补缴）。"""
    return wallet.list_ledger(conn, wallet_id)


@app.post("/wallets/allowances", tags=["家庭钱包"])
def grant_allowance(payload: AllowanceGrantIn, conn: ConnDep):
    """家长为成员预留乘车额度；只能用钱包可用余额，同请求号重试幂等。"""
    return wallet.grant_allowance(conn, payload)


@app.post("/wallets/allowances/cancel", tags=["家庭钱包"])
def cancel_allowance(payload: AllowanceCancelIn, conn: ConnDep):
    """取消未使用额度并释放预留；释放金额按顺序补缴欠款。"""
    return wallet.cancel_allowance(conn, payload)


@app.post("/wallets/allowances/{allowance_id}/reports", tags=["家庭钱包"])
def report_allowance(allowance_id: int, payload: AllowanceReportIn, conn: ConnDep):
    """运营方在截止前凭额度编号报回一笔有效上车；相同重试幂等（含截止后）。"""
    return wallet.report_allowance_boarding(conn, allowance_id, payload)


# ---------------------------------------------------------------- 接驳车拼车调度

@app.post("/shuttle/batches", tags=["接驳车调度"])
def create_shuttle_batch(payload: ShuttleBatchIn, conn: ConnDep):
    """创建调度批次：一个运营方 + 一条线路 + 一条双向走廊，至多 3 辆车、8 个站点。"""
    return shuttle.create_batch(conn, payload)


@app.post("/shuttle/batches/{batch_id}/orders", tags=["接驳车调度"])
def create_shuttle_order(batch_id: int, payload: ShuttleOrderIn, conn: ConnDep):
    """乘客发单（一位乘客一段行程）；同批次同乘客只允许一笔未结束订单，至多 10 笔。"""
    return shuttle.create_order(conn, batch_id, payload)


@app.post("/shuttle/batches/{batch_id}/replan", tags=["接驳车调度"])
def replan_shuttle_batch(
    batch_id: int,
    conn: ConnDep,
    payload: ShuttleReplanIn | None = None,
):
    """重新规划所有尚未执行的接送；已上车乘客钉车送达，不可行时 409 并保留原状态。"""
    return shuttle.replan(conn, batch_id, payload)


@app.get("/shuttle/batches/{batch_id}", tags=["接驳车调度"])
def get_shuttle_batch(batch_id: int, conn: ConnDep):
    """批次详情：走廊、车辆真实位置/在车乘客/后续动作、订单五态分组与确认事实。"""
    return shuttle.get_batch(conn, batch_id)


@app.post("/shuttle/vehicles/{vehicle_id}/confirm", tags=["接驳车调度"])
def confirm_shuttle_action(vehicle_id: int, payload: ShuttleConfirmIn, conn: ConnDep):
    """司机确认本车下一项到站动作；过期方案/跳项拒绝，相同确认重试返回同一次事实。"""
    return shuttle.confirm_action(conn, vehicle_id, payload)


@app.post("/shuttle/orders/{order_id}/cancel", tags=["接驳车调度"])
def cancel_shuttle_order(order_id: int, payload: ShuttleCancelIn, conn: ConnDep):
    """乘客取消尚未上车的订单；已上车不能取消，取消后不能再被司机接走。"""
    return shuttle.cancel_order(conn, order_id, payload)


# ---------------------------------------------------------------- 票款复核单

def review_actor(
    x_actor_role: Annotated[
        str | None,
        Header(alias="X-Actor-Role", description="测试调用身份：agent（客服，默认）/ operator（运营方）"),
    ] = None,
    x_operator_id: Annotated[
        str | None,
        Header(alias="X-Operator-Id", description="运营方身份编号（operator 身份必填）"),
    ] = None,
) -> tuple[str, str | None]:
    """用测试请求头表示调用身份，无需接入登录系统。"""
    role = (x_actor_role or "agent").strip().lower()
    if role not in ("agent", "operator"):
        raise HTTPException(status_code=400, detail="X-Actor-Role 只能为 agent 或 operator")
    if role == "operator":
        if x_operator_id is None or not x_operator_id.strip():
            raise HTTPException(
                status_code=401, detail="运营方身份需通过 X-Operator-Id 请求头提供"
            )
        return role, x_operator_id.strip()
    return role, None


ActorDep = Annotated[tuple[str, str | None], Depends(review_actor)]


def require_agent(actor: ActorDep) -> tuple[str, str | None]:
    if actor[0] != "agent":
        raise HTTPException(status_code=403, detail="该操作仅限客服身份")
    return actor


AgentDep = Annotated[tuple[str, str | None], Depends(require_agent)]


@app.post("/review/cases", tags=["票款复核"])
def create_review_case(payload: ReviewCaseIn, conn: ConnDep, _: AgentDep):
    """客服按乘客 + 当地日期开案，固化当日全部未撤销上车为第 1 版核对依据。"""
    return review.create_case(conn, payload.passenger_id, payload.local_date)


@app.get("/review/cases", tags=["票款复核"])
def list_review_cases(
    conn: ConnDep,
    _: AgentDep,
    passenger_id: Annotated[str | None, Query()] = None,
    local_date: Annotated[str | None, Query()] = None,
):
    """客服查看复核案件（可按乘客、当地日期过滤）。"""
    return review.list_cases(conn, passenger_id, local_date)


@app.get("/review/cases/{case_id}", tags=["票款复核"])
def get_review_case(case_id: int, conn: ConnDep, actor: ActorDep):
    """客服看全部版本的依据与签署进度；运营方只看自己参与的版本。"""
    return review.get_case(conn, case_id, actor[0], actor[1])


@app.get("/review/cases/{case_id}/versions/{version_no}", tags=["票款复核"])
def get_review_version(case_id: int, version_no: int, conn: ConnDep, actor: ActorDep):
    """查看某一版固定依据及其签署进度（运营方仅限自己参与的版本）。"""
    return review.get_version(conn, case_id, version_no, actor[0], actor[1])


@app.post("/review/cases/{case_id}/refresh", tags=["票款复核"])
def refresh_review_case(case_id: int, conn: ConnDep, _: AgentDep):
    """按当前账务刷新失效依据：生成新版本，参与方重新确定、须重新会签。"""
    return review.refresh_case(conn, case_id)


@app.post("/review/cases/{case_id}/sign", tags=["票款复核"])
def sign_review_case(case_id: int, conn: ConnDep, actor: ActorDep):
    """运营方以本人身份会签当前有效版；重复会签只计一次。"""
    if actor[0] != "operator":
        raise HTTPException(status_code=403, detail="会签仅限运营方身份（X-Actor-Role: operator）")
    return review.sign_case(conn, case_id, actor[1])


@app.post("/review/cases/{case_id}/issue", tags=["票款复核"])
def issue_review_sheet(case_id: int, payload: ReviewIssueIn, conn: ConnDep, _: AgentDep):
    """客服对指定的当前有效版出单，须已收齐该版全部运营方会签。"""
    return review.issue_sheet(conn, case_id, payload.version_no)


@app.get("/review/sheets", tags=["票款复核"])
def list_review_sheets(
    conn: ConnDep,
    _: AgentDep,
    passenger_id: Annotated[str | None, Query()] = None,
    local_date: Annotated[str | None, Query()] = None,
):
    """客服查询已出复核单（可按乘客、当地日期过滤）。"""
    return review.list_sheets(conn, passenger_id, local_date)


@app.get("/review/sheets/{sheet_id}", tags=["票款复核"])
def get_review_sheet(sheet_id: int, conn: ConnDep, actor: ActorDep):
    """查看已出复核单（含明细与签署记录）；运营方仅限自己参与的版本。"""
    return review.get_sheet(conn, sheet_id, actor[0], actor[1])


@app.get("/debug/invariant", response_model=InvariantOut, tags=["运维"])
def invariant(conn: ConnDep):
    """守恒自检：乘客扣款合计必须等于按运营方应收合计，并校验钱包与复核单。"""
    ok, info = engine.global_conservation(conn)
    wallet_ok, wallet_details = wallet.wallet_conservation(conn)
    review_ok, review_problems = review.review_conservation(conn)
    problems = [p for d in wallet_details for p in d["problems"]]
    overall_ok = ok and wallet_ok and review_ok
    if overall_ok:
        detail = "守恒成立"
    else:
        detail = "扣款与运营方应收不一致" if not ok else ""
        if problems:
            extra = "钱包守恒异常：" + "；".join(problems)
            detail = (detail + "；" if detail else "") + extra
        if review_problems:
            extra = "复核单自检异常：" + "；".join(review_problems)
            detail = (detail + "；" if detail else "") + extra
    return {
        "ok": overall_ok,
        "charge_total": info["charge_total"],
        "operator_sum": info["operator_sum"],
        "by_operator": info["by_operator"],
        "detail": detail,
    }
