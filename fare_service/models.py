"""Pydantic 请求与响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class BoardingIn(BaseModel):
    card_no: str = Field(min_length=1, description="唯一刷卡号")
    passenger_id: str = Field(min_length=1)
    operator_id: str = Field(min_length=1)
    line_id: str = Field(min_length=1)
    boarded_at: datetime = Field(description="当地日期时刻 ISO8601")
    full_fare: int = Field(ge=0, description="该次全价，整数（最小货币单位）")
    source: str | None = Field(
        default=None,
        description="retransmit 表示同内容重传；late_report 表示运营员补登迟报",
    )

    @field_validator("card_no", "passenger_id", "operator_id", "line_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v


class RevokeIn(BaseModel):
    card_no: str = Field(min_length=1)
    reason: str = Field(min_length=1, description="撤销理由，如误记")


class SettlementIn(BaseModel):
    operator_id: str = Field(min_length=1)
    business_date: str | None = Field(
        default=None,
        description="日结归属日期（YYYY-MM-DD），仅作标注；待结补差按全量口径计算",
    )

    @field_validator("operator_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v


class ChargeOut(BaseModel):
    boarding_id: int
    card_no: str
    operator_id: str
    line_id: str
    boarded_at: datetime
    local_date: str
    full_fare: int
    group_seq: int
    position_in_group: int
    gross_charge: int
    net_charge: int
    capped: bool
    is_revoked: bool


class AdjustmentOut(BaseModel):
    id: int
    change_type: str
    boarding_id: int | None
    card_no: str | None
    reason: str
    net_delta: int
    before_total: int
    after_total: int
    created_at: datetime


class BoardingResult(BaseModel):
    boarding_id: int
    created: bool
    change_type: str
    passenger_charge_total: int
    net_delta: int
    reason: str
    charge: ChargeOut | None = None


class SettlementOut(BaseModel):
    settlement_id: int
    operator_id: str
    business_date: str
    settlement_type: str
    current_receivable: int
    signed_base: int
    signed_supplement: int
    amount: int
    created_at: datetime


class OperatorSummary(BaseModel):
    operator_id: str
    current_receivable: int
    signed_base: int
    signed_supplement: int
    pending_supplement: int
    settlement_count: int


class InvariantOut(BaseModel):
    ok: bool
    charge_total: int
    operator_sum: int
    by_operator: dict[str, int]
    detail: str


# ---------------------------------------------------------------- 家庭钱包

class WalletOpenIn(BaseModel):
    member_ids: list[str] = Field(min_length=1, description="开户时确定的钱包成员，每人最多归属一个钱包")

    @field_validator("member_ids")
    @classmethod
    def _strip_members(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values]
        if any(not v for v in cleaned):
            raise ValueError("成员编号不能为空字符串")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("成员编号不能重复")
        return cleaned


class RechargeIn(BaseModel):
    wallet_id: str = Field(min_length=1)
    request_no: str = Field(min_length=1, description="充值请求号：同号同内容重试不重复记账")
    amount: int = Field(gt=0, description="充值金额，整数（最小货币单位）")


class AllowanceGrantIn(BaseModel):
    wallet_id: str = Field(min_length=1)
    request_no: str = Field(min_length=1, description="发放请求号：同号同内容重试不重复记账")
    passenger_id: str = Field(min_length=1)
    operator_id: str = Field(min_length=1)
    reserved_amount: int = Field(gt=0, description="预留金额，只能用钱包可用余额")
    ride_start: datetime = Field(description="允许乘车时段起点（含）")
    ride_end: datetime = Field(description="允许乘车时段终点（不含）")
    report_deadline: datetime = Field(description="报回截止时刻，不得早于乘车时段终点")

    @field_validator("wallet_id", "passenger_id", "operator_id", "request_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v


class AllowanceCancelIn(BaseModel):
    allowance_id: int
    reason: str = Field(min_length=1, description="取消理由")


class AllowanceReportIn(BaseModel):
    request_no: str = Field(min_length=1, description="报回请求号：同内容重试认作同一次，改内容/换刷卡号不算重试")
    operator_id: str = Field(min_length=1, description="报回运营方，必须与额度指定运营方一致")
    card_no: str = Field(min_length=1, description="报回上车的刷卡号；不能认领系统中已存在的刷卡")
    line_id: str = Field(min_length=1)
    boarded_at: datetime = Field(description="实际乘车时刻，以此判定是否在允许时段内")
    full_fare: int = Field(ge=0, description="该次全价，按原规则计价")

    @field_validator("request_no", "operator_id", "card_no", "line_id")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不能为空字符串")
        return v
