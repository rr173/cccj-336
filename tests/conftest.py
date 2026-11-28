"""测试夹具：每个用例一个内存 SQLite + 小日上限，API 与服务层都可测。"""
from __future__ import annotations

import os

import pytest

# 必须在导入 fare_service 之前设置：小上限便于验证顺序扣减。
os.environ["FARE_SQLITE_PATH"] = ":memory:"
os.environ["FARE_DAILY_CAP"] = "150"

from fastapi.testclient import TestClient  # noqa: E402

from fare_service import db  # noqa: E402
from fare_service.main import app, get_conn  # noqa: E402


@pytest.fixture()
def conn():
    connection = db.connect(":memory:")
    db.init_db(connection)
    yield connection
    connection.close()


@pytest.fixture()
def client(conn):
    # 内存库每个连接独立，因此让应用直接复用夹具连接。
    app.state._conn = conn

    def _override():
        return conn

    app.dependency_overrides[get_conn] = _override
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    app.state._conn = None
