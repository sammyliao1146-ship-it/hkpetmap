# HK Pet Map 后端平台

本地演示从「探索 → 活动 → 平台活动预约」进入。在命令行创建平台活动，使用演示会员码登录，留位、确认或取消，再刷新查看历史和站内通知。公开课程仍然使用原主办方的报名链接。这里的名额只属于平台创建的场次。

## 系统结构

```mermaid
flowchart LR
  User[浏览器] --> Edge[Cloudflare Worker]
  Edge -->|公开 GET| CDN[边缘缓存]
  Edge --> API[FastAPI]
  API -->|地点详情和规划候选| L1[进程内 MemoryCache]
  L1 -->|未命中| L2[Redis 共享缓存]
  L2 -->|未命中| Map[已发布地点快照]
  Sync[原有数据同步程序] -->|事务发布版本和通知| L2
  L2 -. 版本通知 .-> API
  API -->|附近地点| Geo[PostGIS GiST]
  Map -->|按版本更新空间索引| Geo
  API -->|短期名额准入| Gate[Redis Lua]
  Gate -->|同步扣减| PG[(PostgreSQL)]
  Gate -->|异步申请| Jobs[PostgreSQL booking_requests]
  Jobs -->|锁定申请并写入留位| Relay
  API -->|需模型| Quota[同 IP 并发与模型调用预算]
  Quota -->|按供应商熔断| LLM[模型服务]
  API -->|本地回答| Map
  PG -->|同一事务| Outbox[预约事件 Outbox]
  Outbox --> Relay[平台 Worker]
  Relay --> Queue[Redis Streams]
  Queue -->|消费组| Inbox[会员站内通知]
  Inbox -->|唯一消息 ID 和投递标记| PG
  Relay -->|过期留位释放| PG
```

FastAPI 仍是模块化单体。独立的 `platform_ops worker` 负责过期处理、消息投递、消费及空间索引更新。原有的 `scripts.sync_worker` 继续负责政府公开数据同步。地图和 AI 助手可独立运行。缺少 `PET_PLATFORM_DATABASE_URL` 时，预约入口隐藏，预约写接口返回 503。原对话记录的 `DATABASE_URL` 保持独立。

## 本地运行

### 使用 Docker Compose

从项目根目录运行。首次生成密码后保留同一个值，重用现有数据库卷时仍需使用它。可以将此变量保存在本机未跟踪的 `.env` 文件中。

```sh
export PET_LOCAL_PASSWORD="$(openssl rand -hex 24)"
docker compose -f compose.platform.yml up -d --build
docker compose -f compose.platform.yml exec api python -m scripts.platform_ops demo
```

打开 [本地应用](http://127.0.0.1:8001)，英文界面进入 **Explore → Activities**。最后一条命令会创建一个 100 名额的演示场次和一个会员，会员码只显示一次。Compose 只向本机开放应用端口。数据库和 Redis 使用内部网络。演示服务直接提供构建好的前端，线上 Worker 配置不变。

```sh
docker compose -f compose.platform.yml exec api python -m scripts.platform_ops status
docker compose -f compose.platform.yml down
```

### 使用已有 PostgreSQL 和 Redis

使用 Python 3.12、Node.js 24、PostgreSQL 17、Redis 7 或更高版本。在本机的 `.env` 设置 `PET_PLATFORM_DATABASE_URL`、`REDIS_URL` 和独立的 `CACHE_PREFIX`。启用 PostGIS 时设 `PET_POSTGIS=true`，确认数据库已提供该扩展，首次迁移账户具有建表和启用扩展的权限。普通运行账户只需业务表的读写权限。未启用时，附近查询使用本地距离计算。

```sh
python -m pip install -e '.[dev]'
npm --prefix frontend ci
npm --prefix frontend run build
python -m scripts.platform_ops migrate
python -m scripts.platform_ops demo
python -m scripts.platform_ops worker
```

在同一环境另开一个终端启动 API 和静态页面。

```sh
python -m uvicorn scripts.serve_platform:app --host 127.0.0.1 --port 8001 --no-access-log
```

也可沿用 `main:app` 和前端开发服务器。会员凭证由运营命令生成，只在浏览器组件内存中使用。退出或离开活动面板后需要重新登录。运营命令仅供有数据库权限的人员使用。

| 命令，均以 `python -m scripts.platform_ops` 开头 | 用途 |
|---|---|
| `issue` | 生成会员 ID 和一次性显示的私有访问码 |
| `revoke <会员UUID>` | 撤销该会员令牌 |
| `event --title "宠物训练课" --venue "九龙" --capacity 20 --starts "2030-01-10T14:00:00+08:00"` | 创建独立平台场次，可选 `--opens` 预约开放时间 |
| `index` | 立即同步空间索引，需开启 PostGIS 并完成迁移 |
| `status` | 查看排队、超时、失败申请和消息投递计数，检查库存与有效订单是否相符 |
| `replay <消息UUID>` | 修复故障后重放一条死信 |

## 接口

统一前缀为 `/api/v1`。预约读写和坐标查询返回 `private, no-store`。会员接口以 `Authorization: Bearer <会员码>` 识别用户。数据库只保存高熵随机凭证的摘要。会员端不能传入他人的会员 ID。

| 方法与路径 | 说明 |
|---|---|
| `GET /bookings/events` | 公开平台场次、剩余名额、预约开放时间和启用状态 |
| `GET /bookings/me` | 会员预约历史和最近 50 条站内通知 |
| `POST /bookings/events/{id}/reserve` | 必须传入 UUID 格式的 `Idempotency-Key` 请求头，同一次操作重试沿用原值 |
| `POST /bookings/events/{id}/reserve-async` | 同样要求 `Idempotency-Key`。启用后返回 HTTP 202，凭 `request_id` 查询结果 |
| `GET /bookings/requests/{request_id}` | 仅本人可查。返回 `queued`、`succeeded` 或 `failed`。成功返回 `reservation_id`，失败返回 `error` |
| `POST /bookings/reservations/{id}/confirm` | 确认本人的有效留位 |
| `POST /bookings/reservations/{id}/cancel` | 取消本人尚未开始的预约，重复取消不重复释放名额 |
| `GET /geo/nearby?latitude=22.28602&longitude=114.15763&radius_m=1000&category=malls&limit=10` | 根据距离和 ID 排序，返回距离、地点、快照版本及实际使用的检索引擎 |

## 并发和故障处理

- **库存**。Redis Lua 按场次维护在途凭证，同步申请 10 秒，异步申请 30 秒，使用服务端时间清理崩溃遗留的凭证。库存镜像只接收更高版本，30 秒后自动过期。Redis 不可用时同步留位直接进入数据库事务，异步入口暂停接收新任务。请求都要通过数据库条件扣减，名额不会因 Redis 重启而增加。
- **事务**。同一会员及请求键由事务级 advisory lock 串行化。数据库条件更新同时检查库存和开放时间。预约表使用有效预约的部分唯一索引，一人一场最多一个有效预约。库存扣减、创建预约、写 Outbox 任一步失败都会整体回滚。取消后重新预约需使用新的请求键。
- **状态**。留位为 `pending`，15 分钟或开场时到期，以较早者为准。确认后为 `confirmed`。取消和过期分别进入 `cancelled` 和 `expired`。操作持有预约行锁并在获得锁后读取数据库时间，只有首次成功转入退位状态才会恢复名额。工作人员应保持 Worker 常驻，否则超时释放和通知可能延迟。
- **重试**。返回 429 和 `Retry-After` 表示请求限流或名额暂时均在处理中。409 表示已满、状态冲突、重复预约或键复用错误。重试前先查询本人预约。提交成功后响应丢失可用原请求键取回相同记录。
- **队列**。Outbox 用 `FOR UPDATE SKIP LOCKED` 领取到期消息，Redis Streams 传递消息 ID 和每次处理的 `delivery_id`。同一次处理的重复投递共用一个标识，消费者先锁定匹配行，提交失败计数和下次投递时间时清空标识。迟到副本不能跳过退避或重复累加失败。直到消费端事务完成，未投递的行每隔 45 秒可以再次投递。消费者在同一事务写入带唯一消息 ID 的 Inbox 并标记投递完成，提交后执行 `XACK` 和 `XDEL`。每批最多读取 100 条，最多并行处理 4 条。消费者失联超过 30 秒时由 `XAUTOCLAIM` 接管。处理错误指数退避，第五次失败进入数据库死信状态。该流只服务一个消费组。流可重复投递，站内通知按 ID 去重。
- **地点缓存**。Python 的有界 `MemoryCache` 是 L1，Redis 为 L2。地点详情、检索结果和规划候选使用版本化键，同进程请求由 SingleFlight 合并。Redis 发布快照时在同一事务写内容、版本并发出 Pub/Sub 通知。各 Web 实例独立重载，断线时有轮询恢复。旧查询可以完成，但只能填充旧版本键。浏览器和边缘层仍按各自版本检查周期和 TTL 更新。
- **地理检索**。相同快照版本才使用 PostGIS 的 `geography(Point,4326)` 和 GiST 索引。读取版本和地点使用同一条 SQL。先用 `ST_DWithin` 扩大少量半径召回，再按应用原有球面距离精确过滤。扩展不可用、版本不一致或超时会退回本地快照。规划候选按地点版本及停车场坐标版本复用一公里覆盖索引，车位等易变字段每次从当前记录获取。距离均为直线距离。
- **资源隔离**。免模型查询仍经过原入口限流和对话追踪，但不再占用主模型或轻量模型并发名额。

## 异步预约的启用与回退

1. 先在平台数据库执行 `python -m scripts.platform_ops migrate`。增量迁移创建 `petmap.booking_requests` 并为 Outbox 添加 `delivery_id`。旧发布进程和消费者应在切换前停止，避免旧消费者绕过新投递标识。新消费者发现旧格式的消息时，交由数据库重新调度。
2. 启动新版 `python -m scripts.platform_ops worker`。过期释放、异步留位、发布和消费分别轮询，满批立即处理下一批。过期释放每批锁定 100 行，以 `FOR UPDATE SKIP LOCKED` 跳过正在确认或取消的预约。批量改状态、按场次汇总归还名额和逐条写入 Outbox 在同一事务提交。空闲时等待 2 秒，因此新到期的零星订单可能多等接近 2 秒。
3. 在 API 进程设置 `PET_ASYNC_BOOKINGS=true` 并重启。默认值为 `false`。前端按场次目录返回的 `async_enabled` 决定使用哪个入口。收到 202 后先显示排队状态，轮询完成才显示留位。成功后仍需用户确认。会员码只保存在页面内存中，重新登录可以从 `/bookings/me` 找回排队中的申请。
4. 关闭开关并重启 API 即可停止新申请。保持新版 worker 运行，已受理的请求仍可处理和查询。原同步接口始终可用。

Redis 在途凭证用于限制同时进入队列的申请。每份申请使用独立凭证，失败释放，进程中断后按租期回收。PostgreSQL 同时保存任务和库存，worker 在数据库事务中领取任务、扣减库存、创建留位、写出通知事件和保存结果。内部失败按 1、2、4、8 秒退避，最多尝试 5 次。超过 30 秒未能分配的申请由 worker 标记为 `queue_timeout`。数据库停机或 worker 停止期间，状态更新会延迟。库存镜像只按提交后的版本对齐。并行处理不承诺严格先到先得。

## 模型流量控制

聊天、流式聊天、预取和规划沿用同一 IP 滑动窗口。默认 60 秒前 20 次走正常通道，第 21 至 60 次优先轻量模型，第 61 次开始拒绝。附近餐厅和已有数据能直接回答的问题在申请模型名额前完成，仍保留入口限流、会话与追踪。

| 配置 | 默认值 | 作用 |
|---|---:|---|
| `LLM_PER_IP` | 2 | 同一可信来源 IP 的并发模型请求数。Redis 有序集合按租期清理崩溃进程，正常结束或取消时主动清理。共享出口的用户会共用额度 |
| `LLM_MAX_CONCURRENCY`、`LLM_FALLBACK_CONCURRENCY` | 8、32 | 每个 API 进程主模型和轻量模型的并发数，每个通道默认最多等 250 毫秒 |
| `LLM_RPM`、`LLM_TPM` | 0、0 | 0 分别表示不启用该项。按供应商账户的实际可用额度配置。共用 Redis 和 `CACHE_PREFIX` 的实例共享预算 |
| `LLM_OUTPUT_RESERVE` | 1024 | 调用未指定输出上限时的预留 Token 数 |
| `LLM_CALL_TIMEOUT_SECONDS` | 15 | 单次调用时间上限，涵盖上游 SSE 的流式正文，外层仍受阶段与整次请求的超时限制 |
| `LLM_FAILURE_THRESHOLD`、`LLM_COOLDOWN_SECONDS` | 5、30 | 单进程内按供应商主机统计连续故障，冷却期结束后只允许一次试探 |

每次实际发出的模型 POST 都在发送前通过同一段 Redis Lua 同时检查两个令牌桶。容量为一分钟额度，按 Redis 时间连续补充，允许短时突发。TPM 先按请求体字节数除以 3 向上取整，再加预留输出。普通 JSON 响应带有用量时按实际 Token 补扣或退回。未报告用量、上游流式响应和失败请求保留预扣。配置了全局预算时，无法访问 Redis 会拒绝新的模型调用，防止多实例突破额度。未配置时，单 IP 限制退回进程内执行。

供应商返回 408、429、5xx 或出现网络故障、单次调用超时会计入熔断。服务端自身的限流、取消和业务校验失败不计入。已具备结构化偏好的行程在选点服务不可用时，从已校验且有车场覆盖的候选中生成基础行程，并标注 `degraded`。需要意图校验的对话不能绕过校验。模型熔断不会阻止本地查询。

## 本机监控

Compose 默认不开启监控。准备好 `PET_LOCAL_PASSWORD` 并单独设置 Grafana 管理员密码。以下命令在当前终端创建一个密码，首次启动后需妥善保存。已有 Grafana 数据卷继续使用原密码。

```sh
export GRAFANA_ADMIN_PASSWORD="$(openssl rand -hex 24)"
docker compose -f compose.platform.yml -f compose.monitoring.yml up -d --build
```

从 [Prometheus 抓取状态](http://127.0.0.1:9090/targets) 检查两个目标，在 [Grafana 平台仪表盘](http://127.0.0.1:3000/d/hkpet-platform) 用 `admin` 登录。Prometheus 每 10 秒读取 API 和 worker 的内部 9100 端口，保留 7 天。原生进程可通过 `METRICS_HOST=127.0.0.1` 和各自不同的非零 `METRICS_PORT` 启用独立监听器。每个进程使用独立端口。公网 API 未挂载指标路由。

[本地告警页](http://127.0.0.1:9090/alerts) 提供 6 条规则，分别检查抓取中断、库存偏差、死信、队列积压、数据库或 Redis 采样失败，以及熔断持续拒绝请求。规则在 Prometheus 中显示，未配置向外部发送通知。阈值属于本地演示配置，可在 [alerts.yml](../observability/alerts.yml) 调整。

24 个面板覆盖 HTTP 分位数与状态码、模型用量和熔断、缓存命中和 SingleFlight、队列深度及年龄、过期延迟和库存核对。缓存命中率统计地点查询缓存接口，HTTP 耗时覆盖完整响应，首段输出耗时统计审核通过后可发送的内容。worker 每 15 秒核对一次库存和数据库连接。数据库或 Redis 无法采样时对应值为 NaN。队列深度是共享状态，多 worker 观察同一个队列时取最大值。出现库存偏差时先运行 `python -m scripts.platform_ops status` 检查涉及的活动。死信应排障后按消息 UUID 单独重放。

## 实验和验证

只使用专用测试数据库和 Redis。设置 `PET_TEST_PLATFORM_URL` 和 `PET_TEST_REDIS_URL` 运行集成测试，原对话测试还需配置另一个临时 `PET_TEST_DATABASE_URL`。压测会实际创建 1,000 个测试会员，须单独使用新的空测试库。不要指向业务数据。

```sh
python -m pytest -q
python -m scripts.benchmark_coverage
python -m scripts.benchmark_plan_hot
# worker 实验单独使用没有 petmap schema 的空测试库
python -m scripts.benchmark_worker
# 切换到另一个全新测试库
python -m scripts.benchmark_reservations
# 以下两条命令分别换用新的空 PET_TEST_PLATFORM_URL 再执行
python -m scripts.benchmark_reservations --http
python -m scripts.benchmark_reservations --shared-client
cd frontend
npm run check:i18n
npm run check:language
node --test scripts/*.test.mjs
npm run build
```

### 本次改造复测

以下数字均为本机隔离实验。数据库使用 PostgreSQL 17，Redis 通过私有 Unix 套接字连接，不含公网、CDN 或付费模型耗时。

| 场景 | 方法 | 实测 |
|---|---|---|
| 单 worker 处理 1,000 个同时到期的留位 | 旧版与新版交替各 3 轮，每轮新建数据库，使用同一份 `python -m scripts.benchmark_worker --expiry-only` 的数据与计时逻辑。按每行 `updated_at - expires_at` 统计 P95 | 旧版 18.6390、18.5924、18.5930 秒，新版 33.7、35.7、34.2 毫秒。每轮均归还 1,000 个名额并写入 1,000 条过期事件 |
| 1,000 个会员，100 并发，100 个名额 | 暂停消费后在服务层入队，再启动 worker | 100 个请求入队，900 个在途限流，最终 100 名不同会员留位，余量 0。另有 1,000 条过期通知，共投递 1,100 条 |
| 同一投递尝试注入写入失败，重复送达 2 次 | 检查数据库失败次数、退避和恢复重投 | 仅记 1 次失败，恢复后 Inbox 仅 1 条记录 |
| 主通道 8 个和轻量通道 32 个名额占满 | 25 次预置缓存的附近餐厅查询，直接调用聊天处理函数 | 25 次均从缓存返回，分类器调用 0 次 |
| 1,721 个地点、11 个活动、575 个停车场 | L1 命中时全量序列化和按选中区域加载各交替 25 次 | 中位数 25.42 → 5.34 毫秒，下降 79.0%。选区、排序、事实、停车信息一致。已排除车位拉取、HTTP 与模型调用 |
| 3 个共享额度的控制器同时发起 50 次请求 | Redis 全局 RPM 设为 10，令牌桶初始满额 | 10 次获准，40 次被拒绝。使用模拟上游单独验证超时、熔断和半开恢复 |

### 早期基准记录

一次本地实验在独立 PostgreSQL 17 和 Redis 8.6 上执行。1,000 名不同会员、100 并发、100 个名额，最终 100 个不同会员留位，196 次在途限流，704 次满额，余量为 0，消费后产生 100 条通知。测试直接调用预约服务，绕过 HTTP、鉴权和网络，不代表生产吞吐。

另做了本机 HTTP 测试。脚本启动仅绑定 127.0.0.1 的 Uvicorn，使用真实预约路由、鉴权、中间件、数据库和 Redis。每次使用独立空库，100 并发共发 1,000 个请求，开始计时前生成会员，停止计时后消费通知。四次均有 100 位不同会员留位成功、库存归零、100 条站内通知。其余请求属于在途限流或已售完。成功 P95 只统计 100 次成功留位，全部 P95 包括 429 和 409。统计从进入并发槽开始，不包含等待脚本信号量的时间。

| 本机压测客户端配置 | 轮次 | 留位 / 在途限流 / 已满 | 全部请求 P95 | 成功留位 P95 |
|---|---|---|---:|---:|
| 100 个独立客户端，各 1 条连接 | 1 | 100 / 85 / 815 | 221.94 ms | 194.19 ms |
| 100 个独立客户端，各 1 条连接 | 2 | 100 / 113 / 787 | 315.55 ms | 324.05 ms |
| 共享 100 连接的单个客户端 | 1 | 100 / 96 / 804 | 3,078.42 ms | 289.01 ms |
| 共享 100 连接的单个客户端 | 2 | 100 / 104 / 796 | 3,023.21 ms | 249.50 ms |

客户端和服务端共用本机事件循环，连接池配置、调度和负载生成开销都会影响测量。上述差异不能归因于某一次服务端优化。评估真实容量需要独立压测机、稳定的网络环境和持续负载。

在仓库的 1,721 个地点和 575 个停车场中生成了 11,895 条一公里覆盖关系，单次构建约 33.3 ms。每组交替测试 8 轮，模拟候选结果缓存未命中。完整候选集合、顺序和车场分组输入一致。

| 场景 | 原计算中位数 | 复用覆盖表中位数 | 降幅 |
|---|---:|---:|---:|
| 全港 | 229.1 ms | 101.5 ms | 55.7% |
| 九龙 | 306.6 ms | 91.6 ms | 70.1% |
| 香港岛 | 196.3 ms | 96.0 ms | 51.1% |

这些数据只反映规划候选构建阶段。另一次使用 PGlite 和 PostGIS 3.7 执行空间 SQL，从 1,674 个有坐标的地点查询商场，执行计划出现 `Bitmap Index Scan on location_gist`。本机原生 PostgreSQL 未加载 PostGIS。上线前需在目标数据库验证扩展、权限、索引与实际负载，并为会员凭证发放、失效、限流、死信、备份及监控配置运营流程。
