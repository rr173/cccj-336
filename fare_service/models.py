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
