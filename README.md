# 冰球罚时服务（Penalty Box Service）

给罚时员用的罚时 API：按秒推进比赛钟，登记两队进球与队员小罚，查询每张罚单的
计时起止、罚完时刻与实际放行时刻，并支持在不违反已确认放行的前提下撤销误记的进球。

纯 Python 标准库实现，SQLite 持久化，Docker Compose 一键启动。

## 规则口径

1. 小罚每次 **120 秒**。
2. 每队**最多两人同时计时**；第 3 张及以后的罚单进入队列，一有空位就按
   **受罚顺序**（登记先后）递补开始计时。
3. 进球时，若**失球队正在计时的人数多于进球方**，则失方队在席队员中
   **最先受罚**的一位立即罚完（`end_reason=GOAL`），并立刻递补队列中的下一位；
   人数相同或更少时进球不影响罚时。
4. 同一秒内：**先处理所有到期罚单，再按登记顺序处理本秒事件**（登记/进球）。
5. 队员**罚完之后**才能按单确认放行；放行时刻单独记录，不改变罚完时刻。
6. 撤销指定进球：先在“假设该进球不存在”的事件流上重放，若任何**已确认放行**
   会早于重算后的罚完时刻，则**拒绝撤销并列出全部冲突罚单，原记录保留**；
   否则撤销生效并更新两队罚时（已撤销的进球在重放中视为不存在）。
7. 多人同时撤销/同时放行：服务在同一把锁内**按请求数组顺序逐笔办理**，
   逐笔返回成功或失败，结果等价于串行处理。
8. 全部状态落 SQLite，重启后从原比赛时刻继续；比赛钟只能前进不能回拨。

## 启动

### Docker Compose

```bash
docker compose up --build -d
curl http://localhost:8080/health
```

数据保存在命名卷 `penalty-data`（容器内 `/data/penalty.db`），容器重建不丢数据。

### 本地直接运行（无需任何第三方依赖）

```bash
PENALTY_DB=./data/penalty.db PENALTY_PORT=8080 \
  python3 -m app.main
```

环境变量：`PENALTY_HOST`（默认 0.0.0.0）、`PENALTY_PORT`（默认 8080）、
`PENALTY_DB`（默认 /data/penalty.db）。

### 测试

```bash
python3 -I -m unittest discover -s tests -t .
```

## API 一览

所有请求/响应均为 JSON。队名固定为 `HOME` / `AWAY`，时刻单位为比赛秒。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET  | `/health` | 健康检查 |
| GET  | `/state` | 比赛钟 + 全部罚单 + 全部进球（含被赦免的罚单号） |
| GET  | `/tickets` | 罚单列表 |
| GET  | `/tickets/{id}` | 单张罚单 |
| GET  | `/goals` | 进球列表 |
| POST | `/clock/tick` | 推进比赛钟，体 `{"seconds": n}` |
| POST | `/penalties` | 登记小罚，体 `{"team","player","game_second"?}` |
| POST | `/goals` | 登记进球，体 `{"team","game_second"?}` |
| POST | `/tickets/{id}/release` | 按单确认放行，体 `{"game_second"?}` |
| POST | `/releases/batch` | 多人同时放行，体 `[{"ticket_id":..}, ...]` |
| POST | `/goals/{id}/undo` | 申请撤销指定进球 |
| POST | `/goals/undo/batch` | 多人同时撤销，体 `[goal_id, ...]` |
| GET  | `/admin/undo-log` | 撤销申请审计（接受/拒绝、冲突罚单、逐笔顺序） |
| POST | `/admin/reset` | 清空全部数据（测试/运维） |

说明：

* 每张罚单的单号在**登记时即固定**，`/penalties` 返回的 `id` 就是此后查询、
  放行、进球赦免与撤销审计使用的唯一编号；预录未来时刻的罚单不会改变已有
  罚单的编号。
* 登记类接口不传 `game_second` 时默认取当前比赛钟；允许登记**未来时刻**的事件，
  比赛钟走到该秒时自动生效（此时罚单先以 `PENDING` 展示，`timing_start_at` 为空）。
* 放行接口不允许指定未来时刻，只能在当前比赛钟确认。
* 错误响应统一为 `{"error": {"code", "message", ...}}`，常见码：
  `INVALID_TEAM`、`BACKDATED_EVENT`、`NOT_COMPLETE`、`ALREADY_RELEASED`、
  `TICKET_NOT_FOUND`、`GOAL_NOT_FOUND`、`GOAL_ALREADY_UNDONE`、
  `UNDO_BLOCKED_BY_RELEASE`。
* 升级旧版数据库时，旧版已确认的放行仍归旧版当时实际放行的那张罚单；迁移在
  单事务内完成，升级中断后重启会自动续做，多次重启不会丢失或串号。
* `/admin/undo-log` 只追加不覆盖：同一进球历次撤销裁定（接受/拒绝）全部保留，
  冲突单号使用当时那张罚单的登记号。

### 罚单对象字段

```json
{
  "id": 1,
  "team": "HOME",
  "player": "A9",
  "status": "SERVING | PENDING | COMPLETE",
  "assessed_at": 0,          // 登记时刻
  "timing_start_at": 0,      // 实际开始计时时刻（排队时为 null）
  "serve_end_at": 120,       // 罚完时刻（到期或被进球赦免的时刻）
  "end_reason": "TIME | GOAL | null",
  "released_at": null        // 实际确认放行时刻（未放行为 null）
}
```

## 典型流程示例

```bash
# 0 秒连记三名 HOME 队员小罚：前两人计时，第三人排队
curl -s -X POST localhost:8080/penalties -H 'Content-Type: application/json' \
  -d '{"team":"HOME","player":"A9"}'
curl -s -X POST localhost:8080/penalties -H 'Content-Type: application/json' \
  -d '{"team":"HOME","player":"A14"}'
curl -s -X POST localhost:8080/penalties -H 'Content-Type: application/json' \
  -d '{"team":"HOME","player":"A23"}'

# 走到第 30 秒，AWAY 进球：A9 立即罚完，A23 递补开始计时
curl -s -X POST localhost:8080/clock/tick -H 'Content-Type: application/json' -d '{"seconds":30}'
curl -s -X POST localhost:8080/goals -H 'Content-Type: application/json' -d '{"team":"AWAY"}'

# A9 已罚完，按单放行
curl -s -X POST localhost:8080/tickets/1/release -H 'Content-Type: application/json' -d '{}'

# 事后发现进球误记，申请撤销：
# 因 A9 已在第 30 秒放行、重算罚完为第 120 秒 → 409 拒绝并列出冲突罚单
curl -s -X POST localhost:8080/goals/4/undo
```

冲突响应示例：

```json
{
  "error": {
    "code": "UNDO_BLOCKED_BY_RELEASE",
    "message": "撤销该进球会使已确认的放行早于新的罚完时刻，撤销被拒绝",
    "goal_id": 4,
    "conflicts": [{
      "ticket_id": 1, "player": "A9", "team": "HOME",
      "released_at": 30,
      "current_serve_end_at": 30,
      "recomputed_serve_end_at": 120
    }]
  }
}
```

## 设计要点

* **事件溯源**：`events` 表（登记/进球，含 `active` 标记）是唯一事实来源；
  罚单单号在登记时分配并写入 `events.ticket_id`，不随重放窗口变化。
  每次查询由确定性引擎 `app/engine.py` 从头重放得到罚单计时，撤销进球只是
  把该进球标记为失效后重放，天然得到更新后的两队罚时。
* 放行是罚时员的**人工确认动作**，与计时计算分离，单独存 `releases` 表，
  因此撤销校验可以直接比较“已放行时刻”与“重算罚完时刻”。
* 服务层用一把进程锁把每个写操作（含批量接口的逐笔办理）包成单事务；
  SQLite WAL 保证崩溃一致性，重启后重放即可恢复全部派生状态。
