> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Biobank Cryo Index (`biobank_cryo_index`)

生物样本库液氮罐位增量索引与故障撤位回滚系统（Python 3.11 纯标准库 CLI + HTTP JSON API）。

## 核心能力

- **冻存盒增量仲裁 (`cryo_rack_ingest`)**：校验 `9x9`（81 槽）/ `10x10`（100 槽）守恒与半开温区 `[min_c, max_c)` / 维护窗 `[start, end)`，按优先级确定性裁决多规则碰撞。
- **生物安全双模索引 (`biosafety_dual_index`)**：针对 `LN2_VAPOR`（-190C）、`MECH_80`（-80C）与 `FREEZER_20`（-20C）建立 BSL-1/2/3 严格隔离倒排段及 `bisect` 数值索引，绑定 `(generation_id, config_hash)` 缓存失效键。
- **失温墓碑掩码 (`dewar_tombstone_map`)**：在液氮罐越限 `-150C` 告警时级联屏蔽罐/架/盒，检测重叠维护窗并按版本号裁决。
- **乐观锁发版与撤位回滚 (`cryo_gen_committer` / `thermal_abort_reverter`)**：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观版本号与原子 JSON 快照执行发版及回滚，并联动下游全部子系统同步失效缓存。
- **混合检索与不可变账本 (`aliquot_slot_matcher` / `biobank_index_ledger`)**：执行 BM25 + 热特征向量 RRF/IPS 融合、稳定 LogSumExp 校准、空相关集安全 `NDCG@k` 评估，并记录 SHA-256 哈希链审计账本。

## 快速运行

### 1. 运行标准单元测试（零第三方依赖）

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### 2. CLI 一键演示（支持只读代码挂载）

```bash
# 基准入库、发版、检索与账本核验
PYTHONPATH=src python3 -m biobank_cryo_index.cli demo

# 退化脏数据、-150C 失温告警、陈旧提交拦截与撤位回滚
PYTHONPATH=src python3 -m biobank_cryo_index.cli degraded
```

### 3. 启动标准库 HTTP API 与容器编排

```bash
PYTHONPATH=src python3 -m biobank_cryo_index.server --host 0.0.0.0 --port 8000
# 或使用 Docker Compose（默认映射宿主机 18605 -> 容器 8000）
docker compose up --build
```

主要接口：

- `GET /healthz`：健康检查与当前活跃世代指针
- `GET /routes`：路由清单
- `POST /api/v1/biobank/ingest`：冻存盒增量仲裁
- `POST /api/v1/biobank/commit`：乐观锁提交新世代
- `POST /api/v1/biobank/search`：BSL 隔离混合选位检索（支持 `eval_timestamp_utc` 维护时点投影；回执 `receipt` 给出 `scope == selectable + isolated` 对账统计、分原因隔离数与当时点唯一生效维护记录）
- `POST /api/v1/biobank/revert`：失温撤位回滚
- `GET /api/v1/biobank/ledger`：哈希链账本与守恒核验
- `GET /api/v1/biobank/tombstones`：当前失温墓碑与维护窗冲突
- `GET /api/v1/biobank/cache-stats`：跨模块缓存失效统计

## 文档与契约

- [数学与数据契约规范](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
