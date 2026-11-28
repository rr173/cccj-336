# 公交票款服务（FastAPI + SQLite）

两家公交公司共用乘客交通账户。服务负责：换乘计价、日上限顺序扣减、迟到补登/
误记撤销后的净差重算、运营方不可变日结与补差、**家庭预存交通钱包**的额度
预留、离线乘车报回抵扣与欠款追缴，以及乘客申诉时的**票款复核单**（联合运营方
核对同一份明细并留档，只记事实、不改账）。**不做真实支付**，只记录每次应扣、
净差理由、按运营方归集的应收与钱包内部记账。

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

## 家庭预存交通钱包

仅做服务端内部记账，**不接支付、不接车载设备、不做登录**。成员开户时确定，
每人最多归属一个钱包；普通上车不从钱包扣款，但仍参与上面的换乘计价与日上限。

### 额度生命周期

- 家长为某成员、某运营方发放一笔额度：指定预留金额、允许乘车时段 `[start, end)`
  （起点含、终点不含）和不早于终点的报回截止时刻。发放只能冻结钱包**可用余额**，
  未报回额度的预留不得用于其他扣款。
- 未用额度可**取消**；到达报回截止时刻仍未报回则**失效**。两者都释放预留，
  到期采用访问时惰性处理（任何钱包读写前先结算到期额度）。
- 运营方在截止前可凭**额度编号**报回一笔有效上车，即使此时乘车时段已过：
  - 以实际乘车时刻判定是否落在 `[start, end)` 内（终点不含）；
  - 校验报回运营方与额度指定运营方一致，成员由额度绑定；
  - 不能认领系统中已存在的刷卡号；一笔额度只接受一笔报回。
- 报回成功即按原规则计价（与普通上车同表、同引擎，参与换乘组和日上限）：
  先用本笔预留抵当时实际应扣，剩余预留释放；预留不足部分成为该笔**未付票款**。

### 改价、退款与按顺序补缴

普通补登、撤销或其他报回触发整乘客重算后，钱包在同一事务内同步：

- 已付超过当前应扣的部分**退回钱包**（已付降到应扣）；应扣上升只扩大欠款；
  撤销视为应扣归零。
- 一次操作先确定全部受影响票款与退款，再把可用余额按**报回成功的先后顺序**
  （`used_seq` FIFO）补缴未付票款，未付清可部分补缴。
- 充值、取消释放、到期释放同样按此顺序补缴。
- 钱包的实付与欠款**不改变**运营方按原规则确认的应收，也不改历史已签日结。

### 幂等

- 充值、发放、报回都带请求号：同号同内容重试不重复记账，同号改内容一律 `409`。
- 报回的相同重试（包括截止之后）仍认作同一次；改内容或换刷卡号不算重试。

### 钱包记账与守恒

所有资金变动写 `wallet_ledger`（带符号的可用/预留/净实付三栏 delta），随时可加总
自检（并入 `GET /debug/invariant`）：

```
累计充值 == 可用余额 + 仍预留 + 累计净实付
仍预留   == 状态 reserved 额度的预留合计
每笔票款 已付 <= 应扣；欠款 == Σ max(0, 应扣 − 已付)
票款应扣 == charges.net_charge（撤销为 0）
```

## 接驳车拼车调度

在原票款服务之上新增接驳车能力：运营员接单、安排车辆，司机确认真实接送。
**规划中的接送不提前计入乘车记录**，只有司机接客确认才通过既有票款接口
登记上车；重排、取消、退单都不能回滚已经登记的刷卡与已确认事实。

### 批次、走廊与订单

- 每个调度批次属于一个运营方和一条线路，含一条**双向走廊**：站点按顺序
  排列（至多 8 个），相邻站之间给定正整数行驶分钟数；车辆可折返。
- 每辆车给定载客上限、起始站和可出发时刻；一个批次至多 3 辆车。
- 每笔订单是一位乘客的一段行程：不同起终站、允许接客的**闭区间**、最晚
  送达时刻、该次全价与唯一刷卡号。发单先后顺序固定；同批次同一乘客只
  允许一笔未结束订单，未结束订单至多 10 笔。
- 订单五态清晰区分：`pending`（待安排）、`scheduled`（已安排未上车）、
  `onboard`（已上车未送达）、`delivered`（已送达）、`cancelled`（已取消）。

### （重新）规划的硬约束与优化目标

运营员可随时请求重新规划所有尚未执行的接送，方案在每辆车**已确认到达的
站点和时刻之后**延续：行驶时间按走廊计算、可在站点等候、停站上下客不额外
耗时。硬约束：

- 接客实际时刻落在订单窗口内（闭区间），送达不得晚于最晚时刻；
- 任何行驶区段载客数不超过车辆容量，同单由一辆车先接后送；
- 已上车未送达乘客**钉在原车**并送到原终点，其余已安排未上车订单允许换车
  或暂不安排。

满足硬约束后：先安排尽可能多的未上车订单；数量相同时按发单顺序取**字典序
最小**的订单序号列表。若连已上车乘客都无法按时送达，返回 409 明确报告
无可行方案并**保留原状态**（不写新版本、不改任何订单/车辆）。

### 司机确认与票款联动

- 司机凭**所见方案版本**确认本车下一项到站动作；过期方案或跳过下一项一律
  拒绝。服务以**方案时刻**记该次到站，车辆在确认后才推进站点和时刻；不同
  车辆可独立推进，后续重排以各自最新已确认事实为起点。
- **接客确认**才把订单对应的上车写入原票款系统：乘客、运营方、线路、刷卡号
  与全价取自订单，乘车时刻取本次方案时刻，走既有换乘计价与钱包联动；
  **送达不重复登记上车**。若原系统拒绝刷卡（如刷卡号冲突），接客动作与
  车辆载客状态在同一事务内一起回滚，均不生效。
- 相同确认（`idempotency_key`）重试返回同一次事实，即使此后方案已更新。

### 取消与并发

- 乘客只能取消**尚未上车**的订单，取消后不能再被司机接走；已上车订单不能
  取消，已完成订单和上车事实永久保留。
- 取消与接客确认并发时，全局写锁串行化，只有一方生效；并发的重排与司机
  确认不会基于旧座位或旧方案接受动作。重启后订单、当前计划与真实执行进度
  均从 SQLite 恢复。

### 接驳车 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/shuttle/batches` | 创建批次（运营方、线路、走廊站点与行驶分钟、车辆） |
| POST | `/shuttle/batches/{id}/orders` | 乘客发单（同乘客未结束唯一、未结束 ≤10） |
| POST | `/shuttle/batches/{id}/replan` | 重新规划尚未执行的接送；不可行 409 并保留原状态 |
| GET | `/shuttle/batches/{id}` | 批次详情：五态分组、车辆真实位置/在车乘客/后续动作、确认事实 |
| POST | `/shuttle/vehicles/{id}/confirm` | 司机确认下一项到站动作（带方案版本与幂等键） |
| POST | `/shuttle/orders/{id}/cancel` | 乘客取消未上车订单 |

启动示例（建批次 → 发单 → 规划 → 司机接客/送达）：

```bash
pip install -r requirements.txt
uvicorn fare_service.main:app --port 8000

# 1) 建批次：4 站走廊（相邻 10 分钟），1 辆 2 座车 08:00 从 S0 可出发
curl -sX POST localhost:8000/shuttle/batches -H 'Content-Type: application/json' -d '{
  "operator_id": "A", "line_id": "SHUTTLE-1",
  "stations": ["S0", "S1", "S2", "S3"], "travel_minutes": [10, 10, 10],
  "vehicles": [{"vehicle_code": "V1", "capacity": 2,
                "start_station_index": 0,
                "available_from": "2026-11-28T08:00:00"}]}'

# 2) 发单：S0 -> S3，接客窗口 09:00-09:30，最晚 10:30 送达
curl -sX POST localhost:8000/shuttle/batches/1/orders -H 'Content-Type: application/json' -d '{
  "passenger_id": "P1", "card_no": "CARD-1",
  "origin_index": 0, "destination_index": 3,
  "pickup_start": "2026-11-28T09:00:00", "pickup_end": "2026-11-28T09:30:00",
  "latest_dropoff": "2026-11-28T10:30:00", "full_fare": 100}'

# 3) 运营员规划（返回各车后续停站动作、已安排与未安排原因）
curl -sX POST localhost:8000/shuttle/batches/1/replan -H 'Content-Type: application/json' -d '{}'

# 4) 司机凭方案版本依次确认接客、送达（此刻才登记票款上车）
curl -sX POST localhost:8000/shuttle/vehicles/1/confirm -H 'Content-Type: application/json' -d '{"plan_version": 1, "idempotency_key": "pick-1"}'
curl -sX POST localhost:8000/shuttle/vehicles/1/confirm -H 'Content-Type: application/json' -d '{"plan_version": 1, "idempotency_key": "drop-1"}'

# 5) 查批次详情（五态分组、确认事实）与乘客票款（接客时刻 09:00 入账）
curl -s localhost:8000/shuttle/batches/1
curl -s localhost:8000/passengers/P1/charges
```

## 票款复核单

乘客对某日公交扣费有异议时，客服联合当日相关运营方核对**同一份**明细，并出具
一张可供事后查阅的复核单。复核单只记录各方认可的账务事实，**不触发退款、
不改任何账目**（charges、settlements、钱包均不受影响）。

### 开案与核对依据

- 客服按「乘客 + 当地日期」开案。同一乘客同一日期同时只能有一个未结案。
- 核对依据包含该乘客当日**全部未撤销上车**，逐笔显示刷卡号、运营方、线路、
  上车时刻与**当前应扣**（与乘客账单同口径，含换乘差额与日上限截断）。
- 若该笔由家庭钱包报回，还显示该票款的**实付**与**欠款**；普通上车没有这两项。
- 只列该乘客本人的上车，**不披露同钱包其他成员的记录**。
- 每版依据生成后内容固定（快照 + 指纹）。只有该版明细中出现的运营方才需要会签。

### 会签与可见性

- 运营方以**本人身份**会签当前有效版；同一运营方对同一版本重复会签**只计一次**。
- 客服可查看案件的全部版本依据与各版签署进度。
- 运营方只能读**自己参与的版本**及其签署进度；未参与的案件/版本对其不可见（404）。
- 调用身份用测试请求头表示，无需登录系统：
  - 客服：`X-Actor-Role: agent`（缺省即客服）
  - 运营方：`X-Actor-Role: operator` + `X-Operator-Id: <编号>`

### 失效与刷新

- 开案后，任何**已生效**操作只要改变该案明细，就使未结案的当前依据失效：
  刷卡补登、撤销、以及只改变实付的余额补缴（如充值补缴）都会触发。
- 同一次操作内部的中间状态、同内容重传、幂等撤销、明细无变化的操作**不**使其失效。
- 一旦失效，旧版会签**永不复活**；即使之后明细恢复原样，也必须重新刷新并重签。
- 客服可按当前账务**刷新**：生成新版本，参与方随新明细重新确定，所有参与方
  （包括仍在参与的运营方）都须**重签**。新版本没有有效上车时，可由客服直接出单。

### 出单与并发

- 客服只能对**指定的当前有效版**出单，且须已收齐该版全部运营方会签。
- 并发改账、刷新、会签、出单由全局写锁串行，以**操作生效先后**为准：
  不能用已失效依据结案，也**不会重复出单**（一案一单）。
- 已出复核单连同明细与签署记录**永久保留**；后续补登/支付变动**不改历史复核单**，
  也**不阻断原有业务**（日结、钱包、接驳车照常）。

### 复核单 API

| 方法 | 路径 | 身份 | 说明 |
| --- | --- | --- | --- |
| POST | `/review/cases` | 客服 | 按乘客 + 当地日期开案，生成第 1 版依据 |
| GET | `/review/cases?passenger_id=&local_date=` | 客服 | 查询复核案件 |
| GET | `/review/cases/{id}` | 客服 / 运营方 | 版本依据与签署进度（运营方仅见自己参与的版本） |
| GET | `/review/cases/{id}/versions/{no}` | 客服 / 运营方 | 某一版固定依据及签署进度 |
| POST | `/review/cases/{id}/refresh` | 客服 | 按当前账务刷新失效依据，生成新版本 |
| POST | `/review/cases/{id}/sign` | 运营方 | 会签当前有效版（重复会签只计一次） |
| POST | `/review/cases/{id}/issue` | 客服 | 对指定当前有效版出单（须收齐会签） |
| GET | `/review/sheets?passenger_id=&local_date=` | 客服 | 查询已出复核单 |
| GET | `/review/sheets/{id}` | 客服 / 运营方 | 查看复核单详情（含明细与签署记录） |

启动示例（开案 → 两方会签 → 补登触发失效 → 刷新重签 → 出单）：

```bash
pip install -r requirements.txt
uvicorn fare_service.main:app --port 8000

# 0) 铺底：P1 当天两笔上车（100 + 换乘差额 40），分属 A、B
curl -sX POST localhost:8000/boardings -H 'Content-Type: application/json' -d '{
  "card_no": "C1", "passenger_id": "P1", "operator_id": "A", "line_id": "L1",
  "boarded_at": "2026-11-28T08:00:00", "full_fare": 100}'
curl -sX POST localhost:8000/boardings -H 'Content-Type: application/json' -d '{
  "card_no": "C2", "passenger_id": "P1", "operator_id": "B", "line_id": "L2",
  "boarded_at": "2026-11-28T08:20:00", "full_fare": 140}'

# 1) 客服开案（第 1 版依据：C1 应扣 100、C2 换乘差额 40，参与方 A、B）
curl -sX POST localhost:8000/review/cases -H 'Content-Type: application/json' \
  -H 'X-Actor-Role: agent' -d '{"passenger_id": "P1", "local_date": "2026-11-28"}'

# 2) A、B 分别以本人身份会签第 1 版（重复会签只计一次）
curl -sX POST localhost:8000/review/cases/1/sign \
  -H 'X-Actor-Role: operator' -H 'X-Operator-Id: A'
curl -sX POST localhost:8000/review/cases/1/sign \
  -H 'X-Actor-Role: operator' -H 'X-Operator-Id: B'

# 3) 开案后补登一笔改变明细：第 1 版立即失效，旧会签不再可用
curl -sX POST localhost:8000/boardings -H 'Content-Type: application/json' -d '{
  "card_no": "C3", "passenger_id": "P1", "operator_id": "A", "line_id": "L3",
  "boarded_at": "2026-11-28T08:10:00", "full_fare": 150, "source": "late_report"}'

# 4) 客服刷新：按当前账务生成第 2 版，参与方重新确定，A、B 都须重签
curl -sX POST localhost:8000/review/cases/1/refresh -H 'X-Actor-Role: agent'
curl -sX POST localhost:8000/review/cases/1/sign \
  -H 'X-Actor-Role: operator' -H 'X-Operator-Id: A'
curl -sX POST localhost:8000/review/cases/1/sign \
  -H 'X-Actor-Role: operator' -H 'X-Operator-Id: B'

# 5) 客服只能对当前有效版出单，且须收齐会签（重复出单 409）
curl -sX POST localhost:8000/review/cases/1/issue -H 'Content-Type: application/json' \
  -H 'X-Actor-Role: agent' -d '{"version_no": 2}'

# 6) 查案件版本与进度；运营方只会看到自己参与的版本
curl -s localhost:8000/review/cases/1 -H 'X-Actor-Role: agent'
curl -s localhost:8000/review/cases/1 -H 'X-Actor-Role: operator' -H 'X-Operator-Id: A'

# 7) 查已出复核单（含明细与签署记录，永久保留）
curl -s 'localhost:8000/review/sheets?passenger_id=P1' -H 'X-Actor-Role: agent'
curl -s localhost:8000/review/sheets/1 -H 'X-Actor-Role: agent'
```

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
| POST | `/wallets` | 开立家庭钱包（成员开户时确定，每人最多一个钱包） |
| POST | `/wallets/recharge` | 充值（请求号幂等），随后按顺序补缴欠款 |
| GET | `/wallets/{id}` | 可用余额、仍预留、累计净实付、欠款与成员 |
| POST | `/wallets/allowances` | 发放预留额度（只能用可用余额，请求号幂等） |
| POST | `/wallets/allowances/cancel` | 取消未用额度并释放预留 |
| POST | `/wallets/allowances/{id}/reports` | 运营方报回一笔上车（请求号幂等，含截止后重试） |
| GET | `/wallets/{id}/allowances` | 额度列表（可按 status 过滤） |
| GET | `/wallets/{id}/reports` | 每笔报回的应扣、已付、欠款（按报回先后） |
| GET | `/wallets/{id}/ledger` | 钱包资金流水 |
| GET | `/debug/invariant` | 扣款/应收 + 钱包资金守恒 + 复核单自检 |

> 接驳车调度相关接口见上方「接驳车拼车调度」章节，票款复核单接口见
> 「票款复核单」章节，原有票款/钱包接口保持不变。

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
  config.py         # 日上限、窗口、数据库路径
  db.py             # 表结构、连接、全局写锁与可嵌套事务
  engine.py         # 换乘组/差额/日上限计价引擎与守恒检查
  models.py         # Pydantic 模型（含接驳车批次/订单/确认/取消）
  service.py        # 登记、重传、补登、撤销、净差、日结
  wallet.py         # 钱包开户/充值、额度发放/取消/到期、报回抵扣、退款与 FIFO 补缴
  shuttle_planner.py# 走廊计算与拼车规划（硬约束 DFS + 最多订单/字典序优化）
  shuttle.py        # 接驳车批次/发单/重排/司机确认/取消/详情，接客复用票款登记
  review.py         # 票款复核单：开案快照、会签、失效/刷新、出单（只记事实不改账）
  main.py           # FastAPI 路由
tests/              # 引擎、服务/并发、家庭钱包、接驳车与复核单测试
```
