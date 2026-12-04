# 单卷块搬移 API（FastAPI + SQLite）

卷管理服务：把一个虚拟磁盘卷建模为固定 **4 KiB** 块的线性数组，块地址（LBA）从 0 开始。
分配状态与块内容都保存在 SQLite 中，支持区间空洞/已分配块查询，以及两段可重叠的区间搬移。

## 1. 数据模型与语义

- 表 `blocks(lba INTEGER PRIMARY KEY, data BLOB NOT NULL)`：**有行 = 已分配，无行 = 空洞（hole）**。
- 写入一个**全零块也会保留行**，因此全零块算作已分配，不是空洞。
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

脚本会先清理 LBA 0..20（可重复执行），依次演示：写块（含全零块）、读空洞 404、区间查询、
**重叠搬移**、源区腾空验证、**目标被占用返回 409 且状态不变**、释放后重试成功、卷统计。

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
- `tests/test_api.py`：全部 HTTP 端点、状态码（404 空洞 / 409 占用 / 422 校验）。
- `tests/test_concurrency.py`：4 个搬移线程与 3 个读取线程并发，校验区间始终被
  “已分配 + 空洞”恰好划分一次、已分配块始终可读且长度为 4 KiB、全局分配总数不变。

## 6. 目录结构

```
app/
  main.py        # FastAPI 路由与请求模型
  storage.py     # SQLite 存储、区间查询、事务化搬移
tests/           # pytest 测试套件
scripts/
  api_examples.sh# 可执行端到端示例（curl）
Dockerfile
docker-compose.yml
requirements.txt
```
