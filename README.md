# 地质建模供数服务 · 单孔 / 单指标

复测或撤销化验后，告诉地质建模员**哪几米要重导、哪几米要撤下旧品位**。
FastAPI + SQLite，整米建档，厘米级深度计算，内容变化才换版，旧版确认不能清掉新版。

- 交互式文档：<http://127.0.0.1:8000/docs>
- 一键试跑脚本：[`demo/demo.py`](demo/demo.py)（纯标准库，38 项断言）
- 可逐条点击的请求集：[`api-requests.http`](api-requests.http)

---

## 一、做成了什么

| 需求 | 实现 |
| --- | --- |
| 单孔、单指标，建档填整米孔深 | 单例档案 `POST /archive`：孔号、指标、`total_depth_m`（正整数米） |
| 化验按样段号新增 / 更正 / 撤销 | `POST /assays`、`PUT/PATCH /assays/{seg_no}`、`POST /assays/{seg_no}/cancel`（另有 `DELETE`、`POST .../correct` 别名），并有 `assay_revision` 操作留痕 |
| 厘米整数、[起, 止) 含起不含止 | `start_cm/end_cm` 严格整数校验，`start < end`，且不得超出孔深 |
| 品位 + 原测/复测 | `grade`（有限数值）、`kind=original/retest`，也接受中文 `"原测"/"复测"` |
| 同一深度复测优先 | 优先级 `retest=2 > original=1`，按深度切分区间逐段判定 |
| 多条最高优先 → 冲突 | 并列最高的记录覆盖的深度标为冲突，输出合并后的冲突区间及候选样段 |
| 整米无缺测无冲突才加权出品位 | 按各样段在本米内**实际计入的厘米长度**加权：`Σgrade×length / 100` |
| 附采用样段和各自计入区间 | `adopted[].seg_no / grade / length_cm / intervals`；一个样段被复测从中间截断时，会给出两段不相邻区间 |
| 异常列出缺测/冲突区间，提示撤旧 | `status=abnormal`、`missing[]`、`conflicts[]`、`action=withdraw_old_value`、中文 `advisory`，不出品位 |
| 只有内容有变的米才换版并待处理 | 规范化内容（含采用样段/区间，不只品位）算 SHA-256，与该米最新版不同才追加 `v+1` 并置为 pending |
| 品位相同、采用样段变了也换版 | 样段号与计入区间都进规范化内容，测试 `test_same_grade_different_adopted_still_bumps_version` 锁定 |
| 查询待处理米段的最新内容和版号 | `GET /supply/pending`（或 `GET /supply`），每条直接带 `version` 与完整最新内容 |
| 迟到的旧版确认不能清新版 | `POST /supply/meters/{n}/confirm {"version": v}` 仅当 `v == pending_version` 才清除；旧版返回 **409 `stale_version`** 且状态不变；重复确认同版幂等 |
| 化验变动与供数状态一同生效 | 化验写入、留痕、全米重算、换版、待处理状态在**同一个 `BEGIN IMMEDIATE` 事务**，任何异常整体回滚（有注入故障的回滚测试） |
| Docker Compose 启动 | [`Dockerfile`](Dockerfile) + [`docker-compose.yml`](docker-compose.yml)，SQLite 落命名卷，带 healthcheck |
| 建模前核查留出样段是否仍被取用 | `POST /checks/held-out-usage`（只读）：留出样段号 + 待查特征 + 取数配方，精确分数系数按 `(米段号, 版号)` 合并；净系数为零不算取用；旧版精确查、不回落现行版；命中 / 待核 / 通过三类结论 |
| 附复测/撤销/旧版确认/核查请求 | [`api-requests.http`](api-requests.http) 按顺序编号；[`demo/demo.py`](demo/demo.py) 自动试跑并断言 |

### 米段编号约定

`meter_no` 从 **1** 开始：第 n 米 = 厘米区间 `[(n-1)*100, n*100)`。
所有返回内容都同时带 `meter_no / start_cm / end_cm`，避免口径歧义。

---

## 二、用 Docker Compose 启动

```bash
docker compose up --build
# 首次建库，服务监听 http://localhost:8000
```

另开一个终端试跑完整业务剧本（复测 → 旧版确认被拒 → 新版确认 → 撤销 → 缺测/冲突）：

```bash
python3 demo/demo.py                      # 默认 http://127.0.0.1:8000
```

或在 VS Code / JetBrains 里打开 [`api-requests.http`](api-requests.http) 从上到下逐条发送。

停止并清空演示数据卷：

```bash
docker compose down -v
```

> `docker-compose.yml` 里为方便试跑设置了 `ALLOW_RESET=1`，允许 `POST /admin/reset`
> 一键清库重跑；正式/共享环境请改成 `"0"`（默认即关闭，接口返回 403）。

### 不用 Docker 的本地运行

需要 Python 3.11+：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

uvicorn app.main:app --host 127.0.0.1 --port 8000
pytest -q
python demo/demo.py
```

数据库路径由 `DB_PATH` 控制，默认 `data/geo_supply.db`。

---

## 三、三个关键操作的 curl 长这样

```bash
B=http://127.0.0.1:8000

# 建档：3 米孔深
curl -s -X POST $B/archive -H 'Content-Type: application/json' \
  -d '{"hole_code":"ZK-001","indicator_code":"Au","total_depth_m":3}'

# 原测 S1（0..100cm，品位 2.0）
curl -s -X POST $B/assays -H 'Content-Type: application/json' \
  -d '{"seg_no":"S1","start_cm":0,"end_cm":100,"grade":2.0,"kind":"original"}'

# 复测：新样段号 S1R 覆盖同一深度，retest 优先 -> 米1 换 v2
curl -s -X POST $B/assays -H 'Content-Type: application/json' \
  -d '{"seg_no":"S1R","start_cm":0,"end_cm":100,"grade":3.0,"kind":"retest"}'

# 迟到的旧版确认 -> 409 stale_version，v2 仍待处理
curl -i -X POST $B/supply/meters/1/confirm \
  -H 'Content-Type: application/json' -d '{"version":1}'

# 确认当前版 v2 -> 200
curl -s -X POST $B/supply/meters/1/confirm \
  -H 'Content-Type: application/json' -d '{"version":2}'

# 撤销 S1 -> 该米变 abnormal，missing=[[0,100]]，action=withdraw_old_value
curl -s -X POST $B/assays/S1/cancel

# 看待处理米段的最新内容与版号
curl -s $B/supply/pending | python3 -m json.tool
```

---

## 四、API 一览

| 方法 & 路径 | 说明 |
| --- | --- |
| `POST /archive` / `GET /archive` | 建单例档案 / 查档案 |
| `POST /assays` | 新增化验（样段号唯一，重复 409） |
| `GET /assays?status=all\|active\|canceled` | 化验列表 |
| `GET /assays/{seg_no}` | 化验详情 |
| `PUT /assays/{seg_no}`（也支持 `PATCH`、`POST .../correct`） | 更正，可只传变动字段 |
| `POST /assays/{seg_no}/cancel`（也支持 `DELETE`） | 撤销（软撤销，幂等） |
| `GET /supply/pending`（别名 `GET /supply`） | **待处理米段的最新内容 + 版号** |
| `GET /supply/meters` | 全部米段最新内容/版号/待处理状态 |
| `GET /supply/meters/{n}` | 单米最新内容（无版本时返回隐式 v0 全缺测基线） |
| `GET /supply/meters/{n}/versions` | 单米全部历史版本 |
| `POST /supply/meters/{n}/confirm` | 确认某版；JSON body `{"version": n}` 或 `?version=n`；另有 `POST /supply/confirm` |
| `POST /checks/held-out-usage` | **只读核查**：留出样段是否仍被取数配方取用 |
| `POST /admin/reset` | 演示清库（需 `ALLOW_RESET=1`） |

### 供数内容示例

整米干净时：

```json
{
  "meter_no": 2, "start_cm": 100, "end_cm": 200,
  "status": "ok", "grade": 6.0, "version": 3,
  "adopted": [
    {"seg_no": "S2A", "kind": "original", "grade": 4.0,
     "length_cm": 50, "intervals": [[100, 150]]},
    {"seg_no": "S2B", "kind": "original", "grade": 8.0,
     "length_cm": 50, "intervals": [[150, 200]]}
  ],
  "missing": [], "conflicts": [],
  "action": "export_grade", "pending": true
}
```

异常时（撤旧）：

```json
{
  "meter_no": 3, "status": "abnormal", "grade": null, "adopted": [],
  "missing": [],
  "conflicts": [{
    "start_cm": 240, "end_cm": 260, "length_cm": 20,
    "candidates": [
      {"seg_no": "R3A", "kind": "retest", "grade": 9.0},
      {"seg_no": "R3B", "kind": "retest", "grade": 7.0}
    ]
  }],
  "action": "withdraw_old_value",
  "advisory": "该米存在缺测或冲突，本次不出新品位；如已下发过旧品位，请撤下旧值。"
}
```

---

## 五、关键语义说明
1. **逐深度判定**：取米边界和所有化验端点做切分，相邻端点之间覆盖集合不变；
   每段按“最高优先级的并列记录数”决定唯一采用 / 冲突 / 缺测，最后把同性质的
   相邻片段合并成区间输出。
2. **换版比较的是完整供数内容**：状态、品位、采用样段号、样段类型/品位、
   计入区间、缺测与冲突区间全部进规范化 JSON（键排序）再算 SHA-256。
   因此同品位但采用样段或区间变化一定换版。
3. **版本号按米独立递增**：每次内容变化 `latest_version += 1` 并自动成为新的
   `pending_version`；已确认版号保留在 `confirmed_version`，历史版本不覆盖。
4. **确认的防旧版机制**：只有请求版号等于当前 `pending_version` 才执行
   `UPDATE ... WHERE pending_version = ?`；旧版得到 409 `stale_version`，
   响应同时给出 `latest_version/pending_version`，状态原封不动。
5. **隐式 v0 基线**：建档本身不产生版本（所有米等于“整米缺测”基线）；
   某米第一次偏离基线才出 v1。之后即使内容回落到与 v1 相同，只要相对最新版
   变了就会再换新版（如撤销复测回落到原测），保证“当前供数内容”可追踪。
6. **事务边界**：一次化验请求内完成「写 assay + 写 revision + 全孔重算 +
   写 supply_version + 更新 meter_state」，显式 `BEGIN IMMEDIATE`，
   出错 `ROLLBACK`。SQLite 单文件落在 `/data` 卷，重启不丢。

---

## 六、留出样段取用核查（`POST /checks/held-out-usage`，只读）

建模员开训前要确认：待用的取数配方有没有把**留作验证的样段**又算进去。

### 请求

```json
{
  "held_out_seg_nos": ["A", "B"],
  "features": ["grade_avg"],
  "recipe": [
    {"id": "base", "terms": [
      {"meter_no": 1, "version": 1, "weight": "1/2"},
      {"meter_no": 1, "version": 2, "weight": "1/2"}
    ]},
    {"id": "grade_avg", "terms": [{"ref": "base", "weight": 2}]}
  ]
}
```

- `recipe` 是一组**定义**；每个定义由若干**项**组成，每项二选一：
  - 直接项：`{"meter_no": n, "version": v, "weight": w}`；
  - 引用项：`{"ref": "另一个定义 id", "weight": w}`（复用中间项）。
- `features` 必须是 `recipe` 里的定义 id（可以直接查中间项本身）。
- `weight` 用**精确分数**：整数、`"1/3"` 这类分数串、`"0.25"` 十进制串，
  或 JSON 浮点（按最短十进制表示解析，`0.1` 就是 `1/10`）。

### 判定规则

| 情况 | 结果 |
| --- | --- |
| 某特征的净系数非零，且对应版**已出数**的 `adopted` 里有留出样段 | `hit`：列出 `seg_no / meter_no / version / coefficient` |
| 净系数**恰好为零**（+1/2 与 −1/2 抵消，含经中间项多路合并） | 不算取用，记入 `excluded_zero_net` |
| 仍取用的 (米段号, 版号) 在库里**找不到**、是隐式 v0、或该版 `abnormal` 未出数 | `pending_review`（待核），**不会**拿现行版顶替 |
| 既无命中、也无待核 | `passed` |

- 每个特征按 `(米段号, 版号)` **精确合并**系数；同一版被多条路径引用时系数相加。
- 只查配方里**净系数非零**的版本；查的是该版**自己的** `adopted` 明细。
- 命中与待核可以同时存在：整体 `status=hit`，但 `pending_review` 照列，不因命中而丢待核。
- 同一请求的所有读操作在**同一个只读事务 / 同一已提交快照**里完成（WAL + `BEGIN`），
  核查过程中并发写入的新版本不会被半途看见；接口本身不写任何表。
- 复杂度与“定义数 × 叶子版本数”成正比：每个中间项只算一次系数表，
  复用中间项时整表搬运，**不按引用路径逐条展开**（测试里 40 层双引用、2^40 条路径
  仍即时返回）。
- 配方校验（422）：重复定义 `recipe_duplicate_definition`、未知引用
  `recipe_unknown_ref`、循环引用 `recipe_cycle`（附 `cycle` 路径）、
  待查特征未定义 `recipe_feature_not_defined`、合并量/系数过大
  `recipe_too_complex` / `recipe_coefficient_too_large`。
  校验覆盖整份配方（包括本次 `features` 未用到的定义）：重复定义、
  未知引用与循环引用在全图上检查；合并量上限只对本次实际用到的子图计算。

### 响应示例（旧版命中）

```json
{
  "read_only": true,
  "status": "hit",
  "results": [{
    "feature": "grade_avg",
    "status": "hit",
    "checked_version_count": 1,
    "hits": [
      {"seg_no": "A", "meter_no": 1, "version": 1, "coefficient": "1"}
    ],
    "pending_review": [],
    "excluded_zero_net": []
  }],
  "summary": {"features_checked": 1, "referenced_version_count": 1,
              "hit_count": 1, "pending_count": 0,
              "hit_features": 1, "pending_features": 0, "passed_features": 0},
  "message": "发现 1 处留出样段仍被取用，这些特征不能用于建模验证。"
}
```

---

## 七、交付前自测结果

执行环境：Linux + Python 3.11.2（沙箱内通过 get-pip + venv 安装
fastapi 0.165.0 / uvicorn 0.54.0 / pytest 9.2.0 / httpx 0.28.1）。

- `pytest -q`：**44 passed**。原有 21 项覆盖跨米加权、同样段多段计入区间、
  复测优先、双复测冲突、原测重叠冲突、缺测合并、同品位换采用样段必换版、
  完整复测/撤销/旧版确认流程、更正换版、低优先级不换版、中文 kind、
  输入校验、越界米段、**注入供数写失败后化验与版本整体回滚**、重置开关、
  PATCH/query 版号别名。
- 新增 23 项核查测试（`tests/test_held_out_check.py`）覆盖：
  * 抵消：`1/3+1/3-2/3`、`0.1+0.2-0.3`、`0.25-0.25`、`1-1`、`1e-3-0.001`
    都判为净系数 0、不算取用；非零残差（`2/3+1/3-1/2 = 1/2`）报出净系数；
  * 中间项复用：两特征共享同一中间项，系数按各自权重相乘后合并；
    数百项同版引用精确汇总为整系数；40 层、每层双引用（2^40 条路径）
    在 5 秒内返回且系数正确，证明没有逐条展开引用路径；
  * 旧版精确命中：米1 v1 采用 S1、v2 采用 S1R，查 v1 命中 S1，
    查 v2 通过，同配方引用两版时两处都报，**不拿现行版顶替**；
  * 待核：不存在的版号 `version_not_found`、隐式 v0 `implicit_baseline`、
    `abnormal` 未出数 `no_output`；冲突候选不算采用；
  * 命中与待核同时存在时整体 `hit` 且待核照列；
  * 只读：核查前后化验/留痕/版本/状态表行数与内容不变；服务层 trace
    证明只发一个 `BEGIN`、无 `COMMIT`/写语句，且并发提交的归档更新
    在核查快照里不可见；
  * 配方校验：循环引用（附 `cycle` 路径）、未知引用、重复定义、
    特征未定义、非法/布尔/NaN 权重、直接项与 ref 互斥；
  * 未建档返回 409 `archive_required`。
- `python3 demo/demo.py` 对真实 uvicorn 进程（临时 SQLite）：
  **38 项断言全部通过**（原 33 项 + 5 项核查：现行版命中、未采用通过、
  抵消通过、旧版精确命中、不存在版号待核），完整输出见
  [`demo/DEMO_OUTPUT.txt`](demo/DEMO_OUTPUT.txt)。
- **重启持久化实测**：写入后杀掉 uvicorn、用同一 DB 文件重启，
  `GET /supply/pending` 仍返回 `[(1,v4,abnormal),(2,v3,ok),(3,v3,abnormal)]`，
  此时用 v1 确认米1 仍返回 `409 stale_version`。
- `docker-compose.yml` 已用 PyYAML 解析核对，Dockerfile 基于
  `python:3.12-slim` 并固定了与自测相同的依赖版本。

### 未完成项 / 已知边界（如实说明）

1. **本沙箱没有 docker / compose / podman 守护进程**，因此
   `docker compose up --build` 没能在交付环境真实跑过；只做了 YAML 解析与
   Dockerfile/依赖核对。镜像构建与 compose 启动需在有 Docker 的机器上最终确认，
   应用本身已用等价的本地 uvicorn 方式实测。
2. 按题意做**单孔、单指标单例**，没有多孔/多指标的路径与隔离；若以后扩展，
   所有表与唯一约束需要加 `hole_id/indicator` 维度。
3. 无鉴权、无分页（样段/版本量按单钻孔场景设计）、CORS 全开；
   `ALLOW_RESET=1` 仅建议试用环境。
4. 品位规范化输出保留 6 位小数（内部计算不先舍入，仅在成稿内容上 round），
   以保证哈希稳定；如业务要求其他精度可在 `domain.round_grade` 调整。
5. 没有做“批量导入化验”接口；批量场景可在一个事务里循环同一 service 逻辑，
   当前每个请求独立事务。
6. **核查接口的取数口径**按本题实现为“版内容里的采用明细”：一个版本若
   `status=ok`，用 `adopted[].seg_no` 与留出样段比对；`abnormal` 版本不出数，
   一律列为待核（不根据 conflict 候选推断取用）。若实际取数会用到区间/品位
   的更多细节（例如只取某段区间），需要把配方项扩展为带区间的引用。
7. 核查的待核判定基于**核查当刻的库状态**：若某个被引用的版本随后补录成功，
   需要重新核查；接口不会把“待核”结果持久化。载荷上限（定义 5000、
   总项 50000、合并量 200 万、系数 8192 位）是可调常量，见
   `app/recipe.py` / `app/schemas.py`。
