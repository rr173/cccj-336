# 公交票款服务（FastAPI + SQLite）

两家公交公司共用乘客交通账户。服务负责：换乘计价、日上限顺序扣减、迟到补登/
误记撤销后的净差重算、运营方不可变日结与补差。**不做真实支付**，只记录每次
应扣、净差理由和按运营方归集的应收。

## 计价规则（按乘客、按当地日期独立，以日为界）

1. 当日上车按 `(上车时刻, 刷卡号)` 排序，从第一笔起建立换乘组。
2. 对相邻两笔：
   - **线路相同**（同线路重复上车，无论运营方是否相同）→ 不享受换乘，开新组；
     “运营方与线路都相同不享受换乘”是该规则的特例。
   - 线路不同（运营方或线路不同）时，若距**本组首刷**不超过 60 分钟
     （恰好 60 分钟算同组）→ 进入当前组；否则开新组。
3. 组内第一笔按全价收；后续每笔应收
   `max(0, 本次全价 − 组内既往最高全价)`（低价换乘应收 0，不退不摊）。
4. 每次应收**全部归当次上车的运营方**，不按组价或运营方比例摊平。
5. 每位乘客每个当地日期设总额上限（`FARE_DAILY_CAP`，默认 1000）：按排序
   顺序逐笔收，先满足的先扣，收满后后续笔净额为 0（`capped=true`），组价
   不重新摊分。
6. 不同日期绝不进入同一组，日上限也按日独立计算。

## 迟到补登、撤销与净差

- 所有写入都触发该乘客全部未撤销上车的**整组重算**：换乘归属、组内最高全价、
  日上限顺序全部重新推导，因此一次迟报可以改变后面已经入账的换乘。
- 每次补登/撤销在 `adjustments` 留一条记录：变更前后乘客应扣总额、净差
  （正数=多扣，负数=少扣/退回口径）与中文理由。
- 撤销是幂等的：已撤销的刷卡号再次撤销不重复计差。
- 已撤销上车仍会出现在乘客账单中，标记 `is_revoked=true`、净额 0。

## 重复刷卡号

`boardings.card_no` 有唯一约束。重复刷卡号只允许**同内容重传**（乘客、运营方、
线路、时刻、全价全部一致），服务幂等返回既有记录且净差为 0；任何字段不同
一律 `409` 拒绝。

## 运营方日结（不可变）

- `POST /operators/settlements` 只追加、从不修改或删除历史日结。
- 某运营方第一次日结为 `base`，此后一律为 `supplement`。
- 出具时快照：
  - `current_receivable`：该方当前全部应收（未撤销上车归属于它的净额合计）；
  - `signed_base` / `signed_supplement`：累计已签基础 / 已签补差；
  - `amount = current_receivable − signed_base − signed_supplement`，即**待结补差**。
- 待结补差可为负（日结后撤销导致），负数随下一单一起签；已签补差不会重复计。
- 出具旧日结后再补登/撤销，只影响之后的补差日结，历史行金额保持不变。

## 并发一致性

进程内一把全局 `RLock`（`db.write_lock`）配合 SQLite WAL，把每个写请求的
“改原始上车 → 整乘客重算 → 写净差 → 读运营方应收/日结”包成一个串行事务。
两家公司同时关闭日结或并发提交迟到刷卡时，外部只能看到完整的重算结果。

恒等关系（`GET /debug/invariant` 可随时自检）：

```
全部乘客扣款合计 == Σ 各运营方应收 == charges.net_charge 合计
对任一运营方：已签基础 + 已签补差 + 待结补差 == 当前应收
```

多进程/多机部署时需把进程锁换成 `BEGIN IMMEDIATE` 事务升级或外部分布式锁。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/boardings` | 登记上车；`source="late_report"` 表示补登迟报；同内容重传幂等 |
| POST | `/boardings/revoke` | 撤销误记上车（幂等） |
| GET | `/passengers/{id}/charges?local_date=YYYY-MM-DD` | 乘客每次应扣（含撤销/截断标记） |
| GET | `/passengers/{id}/adjustments` | 补登/撤销净差与理由 |
| GET | `/operators/{id}/summary` | 当前应收、已签基础/补差、待结补差 |
| POST | `/operators/settlements` | 出具日结（首次 base，其后 supplement） |
| GET | `/operators/{id}/settlements` | 日结历史（不可变） |
| GET | `/debug/invariant` | 扣款/应收守恒自检 |

## 运行与测试

```bash
pip install -r requirements.txt

# 启动（默认 /workspace/fare_service.db，日上限 1000）
FARE_DAILY_CAP=1000 uvicorn fare_service.main:app --port 8000

# 测试（测试夹具把日上限调成 150 以便验证顺序扣减，使用内存 SQLite）
pytest tests -q
```

环境变量：`FARE_SQLITE_PATH`（SQLite 文件）、`FARE_DAILY_CAP`（整数日上限）。
所有金额均为整数最小货币单位；时刻为 ISO8601 当地时间，日期取其当地日期部分。

## 目录

```
fare_service/
  config.py    # 日上限、窗口、数据库路径
  db.py        # 表结构、连接、全局写锁与事务
  engine.py    # 换乘组/差额/日上限计价引擎与守恒检查
  models.py    # Pydantic 模型
  service.py   # 登记、重传、补登、撤销、净差、日结
  main.py      # FastAPI 路由
tests/         # 18 个引擎与服务/并发测试
```
