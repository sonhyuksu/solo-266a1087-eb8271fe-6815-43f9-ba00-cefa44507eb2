# 单卷块管理 API（FastAPI + SQLite）

卷管理服务：把一个虚拟磁盘卷建模为固定 **4 KiB** 块的线性数组，块地址（LBA）从 0 开始。
分配状态与块内容都保存在 SQLite 中，支持区间空洞/已分配块查询、两段可重叠的区间搬移，以及
**一次最多 3 段的批量分配**（连续、对齐、互不重叠，整批原子提交）。

## 1. 数据模型与语义

- 表 `blocks(lba INTEGER PRIMARY KEY, data BLOB NOT NULL)`：**有行 = 已分配，无行 = 空洞（hole）**。
- 写入一个**全零块也会保留行**，因此全零块算作已分配，不是空洞；批量分配写入的也正是全零块。
- 卷容量由环境变量 `VOLUME_BLOCKS`（块数）决定，默认 1024 块（4 MiB）。
- 搬移 `POST /blocks/move` 的保证：
  1. **占用前置条件**：目标区间落在源区间之外的 LBA 必须全部是空洞，否则返回 `409` 且状态不变；重叠区内已占用是允许的。
  2. **同一份快照**：占用判断与读取源数据基于同一事务、同一份卷状态（`BEGIN IMMEDIATE` 后一次性读取快照）。
  3. **搬移结果**：目标区间逐块保留搬移前源区间的内容与空洞；源区间在目标区间之外的部分全部腾空为空洞。
  4. **原子性**：整个搬移在单个 SQLite 事务内完成，失败回滚——内容和分配状态保持原样。任何区间读取只能看到搬移前或搬移后的完整状态。
  5. **`rewritten_blocks`**：只统计正文（payload）被真正物理重写到已存在目标行的块；仅通过改地址映射（`UPDATE lba`）完成搬移的块不计入。

### 重叠搬移的实现要点

搬移在事务内分四个阶段，全部依据事务开始时的快照分类，因此与方向（向前/向后）无关：

| 类别 | 判定（快照） | 动作 | 计入 rewritten？ |
| --- | --- | --- | --- |
| 重写 rewrite | 源 LBA 有行 **且** 目标 LBA 有行（只可能出现在重叠区） | `UPSERT` 写入源正文 | 是 |
| 映射搬移 relocation | 源 LBA 有行、目标 LBA 无行 | `UPDATE blocks SET lba=目标`（仅改地址） | 否 |
| 空洞随迁 hole | 源 LBA 无行 | 确保目标 LBA 为空洞（必要时删行） | 否 |
| 源区腾空 | 属于源但不属于目标的 LBA | 删行 | 否 |

relocation 的目标在快照中无行；事务内已证明该类 `(源,目标)` 互不冲突，因此不会触发主键冲突。

### 批量分配 `POST /blocks/allocate` 的语义

一次请求包含 **1~3 个段**，每段给出：

| 字段 | 含义 |
| --- | --- |
| `count` | 本段需要的**连续**块数（>0） |
| `range_start` / `range_end` | 允许占用的地址窗口，**左闭右开**（`range_end` 不包含），必须落在卷内 |
| `alignment` | 对齐单位（块，>0）；选中的起点 LBA 必须是它的整数倍 |

保证：

1. **只使用空洞**：选址依据事务开始时的已提交状态，凡 `blocks` 表中有行的 LBA（包括全零块）一律视为占用，绝不覆盖。
2. **段内连续、起点对齐、段间互不重叠**，且整段落在各自的地址窗口内。
3. **同一份已提交状态决定选址与占用**：`BEGIN IMMEDIATE` 后一次性读出全部已分配 LBA，回溯搜索与随后的 `INSERT`
   处于同一事务；并发的写块、释放、搬移都在同一把串行锁外排队，不会在选址与占用之间改变卷状态。
4. **整批原子**：无解（返回 `409`）或插入阶段任何写入失败都会 `ROLLBACK`，整批不占任何空间；
   区间查询只能看到分配前或分配后的完整状态。
5. 成功时把选中的块全部写为**全零块**（有行即占用），返回每段起点，并给出
   **分配后最长连续空洞块数 `longest_hole_blocks`**，供下一批申请参考。

#### 选址算法：为什么不是逐段贪心

逐段"取第一个可用起点"（first-fit）会漏解。例如两段都被限制在窗口 `[0,8)`、对齐 4：

- 段 A 要 2 块（可行起点 0、4），段 B 要 4 块且窗口只有 `[0,5)`（唯一可行起点 0）；
- 贪心先把 A 放在 0，B 就再也放不下，误判无解；而全局可行解是 **A@4、B@0**。

实现采用**带回溯的完整搜索**（`app/storage.py` 的 `_plan_batch`）：

- 先把卷状态压缩为空洞区段列表 `[start, end]`；
- 每一层用 **MRV（最少候选值优先）** 挑出当前可行起点最少的段先放置，尽早剪掉死分支；
- 候选起点按空洞区段 × 地址窗口求交，再按对齐单位步进，并排除同批次已放置段的占用；
- 搜索是穷举且完整的：存在可行布局就一定能找到，找不到才返回无解。
  段数上限 3、默认卷 1024 块，候选规模很小，MRV 剪枝后实际搜索量极低。

分配响应示例：

```json
{
  "segments": [
    {"index": 0, "start": 0, "count": 2, "range_start": 0, "range_end": 16, "alignment": 4},
    {"index": 1, "start": 16, "count": 3, "range_start": 16, "range_end": 32, "alignment": 8}
  ],
  "allocated_blocks": 5,
  "longest_hole_blocks": 14
}
```

无解时的 `409` 响应（状态不变）：

```json
{
  "error": "the batch cannot be placed in the current free holes",
  "detail": {"segments": [{"index": 0, "count": 20, "range_start": 0, "range_end": 32, "alignment": 1}]}
}
```

## 2. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/volume/stats` | 卷容量、已分配/空洞块数 |
| GET | `/blocks/{lba}` | 读块，返回 `application/octet-stream`（4 KiB）；空洞返回 `404` |
| PUT | `/blocks/{lba}` | 写块，请求体必须恰好 4096 字节，否则 `422`（全零块同样分配） |
| DELETE | `/blocks/{lba}` | 释放块为空洞 |
| GET | `/ranges?start=&count=` | 查询区间内的已分配块、空洞（同时给出 LBA 列表与合并后的连续区段 extents） |
| POST | `/blocks/move` | 搬移，请求体 `{"source":int,"destination":int,"count":int}` |
| POST | `/blocks/allocate` | 批量分配 1~3 段，请求体 `{"segments":[{"count","range_start","range_end","alignment"}, ...]}`；无解返回 `409`，参数非法返回 `422` |

搬移响应示例：

```json
{ "source": 0, "destination": 2, "moved_blocks": 4, "rewritten_blocks": 1 }
```

目标被占用时的 `409` 响应：

```json
{
  "error": "destination range is occupied outside the source range",
  "detail": { "occupied_lbas": [20], "allocated_extents": [{"start": 20, "end": 20}] }
}
```

交互式文档：服务启动后访问 `http://localhost:8000/docs`（Swagger UI）。

## 3. 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000，SQLite 文件在命名卷 volume-data 的 /data/volume.db
```

停止与清理：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 同时删除数据卷
```

不使用 Docker 的本地启动方式：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
VOLUME_DB_PATH=./data/volume.db .venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 4. 可执行 API 示例

脚本会先清理 LBA 0..40（可重复执行），依次演示：写块（含全零块）、读空洞 404、区间查询、
**重叠搬移**、源区腾空验证、**目标被占用返回 409 且状态不变**、释放后重试成功、
**批量分配（含逐段贪心会漏解的布局与无解 409）**、卷统计。

```bash
./scripts/api_examples.sh
# 或自定义地址：
BASE_URL=http://127.0.0.1:8000 ./scripts/api_examples.sh
```

## 5. 测试

```bash
.venv/bin/pip install pytest httpx   # 仅测试需要
.venv/bin/python -m pytest -q
```

- `tests/test_storage.py`：块语义、全零块占用、区段合并、前后向重叠搬移、相同区间、映射链、
  目标占用拒绝、失败原子性、快照一致性。
- `tests/test_allocation.py`：批量分配的连续性/对齐/窗口/互不重叠、全零块占用、最长空洞、
  **逐段贪心漏解但回溯找到解的两种布局**、碎片化无解、无解整批不占空间、参数校验、
  **插入中途失败时整批回滚且存储仍可继续使用**。
- `tests/test_allocation_api.py`：`/blocks/allocate` 的 HTTP  happy path、409 无解、422 校验。
- `tests/test_api.py`：其余 HTTP 端点、状态码（404 空洞 / 409 占用 / 422 校验）。
- `tests/test_concurrency.py`：搬移线程与读取线程并发，校验单次区间查询始终被
  “已分配 + 空洞”恰好划分一次，静止快照上已分配块均可读且长度为 4 KiB、全局分配总数不变。
- `tests/test_allocation_concurrency.py`：4 个分配线程与写块（含全零块）、搬移、读取线程交错，
  校验每次响应的段都连续/对齐/在窗口内/互不重叠、区间查询只呈现完整状态；另含聚焦竞争用例：
  多线程抢同一片小空洞，成功批次互不重叠且恰好把空洞占满，占满后下一批得到干净的 `409`。

## 6. 目录结构

```
app/
  main.py        # FastAPI 路由与请求模型
  storage.py     # SQLite 存储、区间查询、回溯选址、事务化分配与搬移
tests/           # pytest 测试套件（存储、API、并发）
scripts/
  api_examples.sh# 可执行端到端示例（curl）
Dockerfile
docker-compose.yml
requirements.txt
```
