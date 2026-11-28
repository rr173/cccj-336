"""全局配置。

票价全部以整数（最小货币单位，如分）计价。日上限可通过环境变量
``FARE_DAILY_CAP`` 覆盖，便于测试；换乘窗口固定 60 分钟。
"""
from __future__ import annotations

import os

# 同组首刷起算的换乘窗口（分钟），含等号边界（恰好 60 分钟仍算同组）。
TRANSFER_WINDOW_MINUTES = 60

# 每位乘客、每个当地日期的应收总额上限（整数）。
# 不按组价或运营方比例摊平，只是按顺序收至上限。
DEFAULT_DAILY_CAP = 1000


def daily_cap() -> int:
    raw = os.getenv("FARE_DAILY_CAP")
    if raw is None or raw.strip() == "":
        return DEFAULT_DAILY_CAP
    value = int(raw)
    if value < 0:
        raise ValueError("FARE_DAILY_CAP 不能为负数")
    return value


def sqlite_path() -> str:
    return os.getenv("FARE_SQLITE_PATH", "/workspace/fare_service.db")
