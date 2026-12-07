# 系统设计文档 · 生物样本库液氮罐位增量索引与故障撤位回滚（`biobank_cryo_index`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向生物样本库 Vapor-phase LN2（-190C）、-80C 机械冷柜与 -20C 冻存区，实现 9x9/10x10 冻存盒余位增量冲突裁决、BSL-1/2/3 隔离双模倒排+数值范围索引、失温（-150C 越限）级联墓碑屏蔽、SQLite WAL 乐观锁世代快照发版/回滚，以及稳定 LogSumExp 概率校准与 RRF/IPS 多路融合检索。
- 使用者与场景：生物样本库自动化调度系统与温控守护进程在样本入库选位、跨区余位检索及液氮罐失温告警时完成毫秒级可回滚状态切换与全链路审计。
- **业务对象与输出**：对象：临床样本库冻存盒余位增量流与温区生物安全双模索引；结果：一致性可入库液氮槽发布快照与失温告警撤位回滚单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 冻存盒增量流与冲突裁决 | 校验 9x9/10x10 槽位守恒与半开温区窗并确定性裁决同盒规则冲突 | `POST /api/v1/biobank/ingest` | `src/biobank_cryo_index/cryo_rack_ingest/rack_stream.py` `src/biobank_cryo_index/cryo_rack_ingest/contracts.py` `src/biobank_cryo_index/cryo_rack_ingest/service.py` | `tests/test_cryo_rack_ingest.py` |
| 生物安全双模倒排数值索引 | 按 BSL-1/2/3 严格隔离构建倒排倒排表与 bisect 温区数值段索引 | `GET /api/v1/biobank/cache-stats` | `src/biobank_cryo_index/biosafety_dual_index/dual_segment.py` `src/biobank_cryo_index/biosafety_dual_index/contracts.py` `src/biobank_cryo_index/biosafety_dual_index/service.py` | `tests/test_biosafety_dual_index.py` |
| 液氮罐失温墓碑与维护窗 | 失温越限级联屏蔽罐/架/盒并处理半开维护窗重叠冲突 | `GET /api/v1/biobank/tombstones` | `src/biobank_cryo_index/dewar_tombstone_map/dewar_tombstone.py` `src/biobank_cryo_index/dewar_tombstone_map/contracts.py` `src/biobank_cryo_index/dewar_tombstone_map/service.py` | `tests/test_dewar_tombstone_map.py` |
| 液氮槽世代快照乐观锁提交 | 基于 SQLite WAL 乐观版本号原子发版快照并跨模块失效缓存 | `POST /api/v1/biobank/commit` | `src/biobank_cryo_index/cryo_gen_committer/snapshot_committer.py` `src/biobank_cryo_index/cryo_gen_committer/contracts.py` `src/biobank_cryo_index/cryo_gen_committer/service.py` | `tests/test_cryo_gen_committer.py` |
| 样本位混合召回与概率校准 | 融合 BM25 与热稳定特征向量，执行 RRF/IPS 融合、LogSumExp 校准与安全指标评估 | `POST /api/v1/biobank/search` | `src/biobank_cryo_index/aliquot_slot_matcher/slot_retriever.py` `src/biobank_cryo_index/aliquot_slot_matcher/contracts.py` `src/biobank_cryo_index/aliquot_slot_matcher/service.py` | `tests/test_aliquot_slot_matcher.py` |
| 失温告警撤位回滚器 | 评估失温越限影响并乐观锁定回切至洁净父世代同时保留异常罐墓碑 | `POST /api/v1/biobank/revert` | `src/biobank_cryo_index/thermal_abort_reverter/abort_rollback.py` `src/biobank_cryo_index/thermal_abort_reverter/contracts.py` `src/biobank_cryo_index/thermal_abort_reverter/service.py` | `tests/test_thermal_abort_reverter.py` |
| 不可变世代账本与守恒核验 | 追加 SHA-256 哈希链审计条目、幂等去重并核验全库槽位守恒 | `GET /api/v1/biobank/ledger` | `src/biobank_cryo_index/biobank_index_ledger/cryo_ledger.py` `src/biobank_cryo_index/biobank_index_ledger/contracts.py` `src/biobank_cryo_index/biobank_index_ledger/service.py` | `tests/test_biobank_index_ledger.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一冻存盒同时命中多条增量规则；直觉处理易导致：按输入遍历顺序后写覆盖，结果随消息到达顺序变化 | 按 `(-rule_priority, -op_precedence, -seq_no, event_id)` 确定性裁决并输出 `ConflictRecord` | `src/biobank_cryo_index/cryo_rack_ingest/rack_stream.py:38` | `tests/test_cryo_rack_ingest.py::TestCryoRackIngest::test_rule_conflict_order_invariance` |
| 半开时间与数值区间边界 | 温区边界与相邻维护窗 `[08:00,10:00)`/`[10:00,12:00)` 边界归属；直觉处理易导致：使用闭区间 `<= end` 导致整点重复屏蔽或漏算 | 统一使用半开区间 `[start, end)` 与 `[min_c, max_c)` 判定 | `src/biobank_cryo_index/cryo_rack_ingest/rack_stream.py:33` | `tests/test_cryo_rack_ingest.py::TestCryoRackIngest::test_half_open_maintenance_window_boundary` |
| 版本生效时间窗重叠控制 | 同目标冷架维护政策窗时间段重叠；直觉处理易导致：后写入覆盖前写入，冲突无感知 | 检测 `max(start) < min(end)` 冲突并按 `version_id` 降序裁决且产出 `WindowOverlapConflict` | `src/biobank_cryo_index/dewar_tombstone_map/dewar_tombstone.py:24` | `tests/test_dewar_tombstone_map.py::TestDewarTombstoneMap::test_overlapping_windows_detected_and_resolved_by_version` |
| 并发更新乐观锁冲突拦截 | 并发提交或滞后回滚持旧世代号覆盖新世代；直觉处理易导致：无条件覆盖 active 指针导致状态回退丢失 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_generation == active_generation_id`，不符即拒绝 | `src/biobank_cryo_index/cryo_gen_committer/snapshot_committer.py:162` | `tests/test_cryo_gen_committer.py::TestCryoGenCommitter::test_stale_generation_commit_is_rejected` |
| 极端得分数值溢出稳定性 | 极端热失配或紧急度 Logits 达 `±800`；直觉处理易导致：直接调用 `exp(x)` 上溢 `OverflowError`/`inf` 或 `0/0` 得 `NaN` | 先减去局部最大值 `max(x)` 再执行 LogSumExp 与温度缩放 Softmax，与 `Decimal` 参考误差 `<1e-6` | `src/biobank_cryo_index/aliquot_slot_matcher/slot_retriever.py:20` | `tests/test_aliquot_slot_matcher.py::TestAliquotSlotMatcher::test_logsumexp_extreme_logits_matches_decimal_oracle` |
| 空集与零正样本安全评测 | 失温全屏蔽导致 BSL-3 查询无任何相关冻存盒；直觉处理易导致：计算 `NDCG@k` 或 `Recall@k` 时 `idcg=0`/`rel_count=0` 触发除零或返回虚假 `1.0` | 显式识别 `EMPTY_RELEVANT_SET`，返回 `0.0` 并独立统计 `empty_relevant_count` | `src/biobank_cryo_index/aliquot_slot_matcher/slot_retriever.py:128` | `tests/test_aliquot_slot_matcher.py::TestAliquotSlotMatcher::test_zero_relevant_slot_eval_safe_without_zero_division` |
| 多路异构分数融合与位置纠偏 | BM25 分数与余弦相似度尺度差异大且存在首屏曝光偏置；直觉处理易导致：直接线性相加导致稀疏分数垄断排序，尾部高质冷盒被埋没 | 采用 RRF 秩融合/Z-Score 校准与 IPS 逆倾向加权纠偏，单路常数倍缩放不改排序 | `src/biobank_cryo_index/aliquot_slot_matcher/slot_retriever.py:86` | `tests/test_aliquot_slot_matcher.py::TestAliquotSlotMatcher::test_rrf_fusion_invariant_to_lane_scale_multiplier` |
| 版本与参数变更缓存自动失效 | 发版、回滚或 BM25 参数变更后旧查询缓存未失效；直觉处理易导致：继续命中旧世代倒排结果或旧参数分值，导致撤位盒仍被召回 | 以 `(generation_id, config_hash, upstream_digest)` 绑定并级联失效双模索引、墓碑与匹配器缓存 | `src/biobank_cryo_index/biosafety_dual_index/dual_segment.py:160` | `tests/test_biosafety_dual_index.py::TestBiosafetyDualIndex::test_generation_and_config_hash_cache_invalidation` |

## 4. 核心不变式与一致性约束

- 槽位守恒不变量：任意冻存盒在入库仲裁、快照落盘与账本记账全链路严格满足 `free_slots + occupied_slots + reserved_slots + quarantined_slots == capacity`（9x9=81，10x10=100）。
- 数值对齐与秩不变性：稳定 LogSumExp 与温度缩放 Softmax 在 `±800` 极端输入下相对 Python `Decimal` 参考实现绝对误差 `< 1e-6`；RRF 融合在单路分值放大 `100x` 后排序保持逐位一致。
- 账本链与跨模块传播：每次 `commit` 与 `revert` 均在 SQLite WAL 事务后同步传播至 `biosafety_dual_index`、`dewar_tombstone_map`、`aliquot_slot_matcher` 并写入 SHA-256 哈希链 `biobank_index_ledger`，重放同一 `idempotency_key` 幂等不重复记账。

## 5. 运行边界与非目标范围

- 当前版本基于单机 SQLite WAL 与内存段索引实现确定性模拟与单机并发乐观锁，不包含跨机房分布式共识协议（如 Raft）或真实 PLC 低温传感器串口驱动。
