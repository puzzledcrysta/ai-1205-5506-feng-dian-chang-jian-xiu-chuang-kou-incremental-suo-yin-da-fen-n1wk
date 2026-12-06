# 系统设计文档 · 风电场检修窗口增量索引与大风撤单回滚（`wind_turbine_index`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：海上风电运维窗口增量经半开窗口边界与未来预报防穿越校验后，构建升压站集群、装机 MW 与作业能力倒排段；通过 SQLite WAL 乐观锁切换活跃快照世代并签发 `snapshot_hash`，驱动大风预警撤单回滚、下游在线 Softmax 匹配缓存失效与全链路对账。
- 使用者与场景：海上风电运维调度中心在海况气象突变与大风预警时维护零冲突可出海检修窗口索引。
- **业务对象与输出**：对象：海上风电场运维窗口增量流与机组机型倒排索引段；结果：零冲突可出海检修世代指针与大风预警撤单回滚清单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 机舱窗口流接入 (`nacelle_slot_feed`) | 解析出海窗口增量事件、半开时间窗校验、气象预报防穿越与 SQLite 持久化 | 模块门面 `service.py` | `src/wind_turbine_index/nacelle_slot_feed/contracts.py` `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py` `src/wind_turbine_index/nacelle_slot_feed/service.py` | `tests/test_nacelle_slot_feed.py` |
| 风机机型倒排段 (`blade_inverted_seg`) | 构建集群/MW分档/船型能力倒排段、吃水波高过滤与快照哈希缓存 | 模块门面 `service.py` | `src/wind_turbine_index/blade_inverted_seg/contracts.py` `src/wind_turbine_index/blade_inverted_seg/turbine_segment.py` `src/wind_turbine_index/blade_inverted_seg/service.py` | `tests/test_blade_inverted_seg.py` |
| 阵风墓碑驱逐 (`gust_tombstone_mgr`) | 识别超风速及撤单风机墓碑并执行倒排段清理压缩，维护兆瓦守恒 | 模块门面 `service.py` | `src/wind_turbine_index/gust_tombstone_mgr/contracts.py` `src/wind_turbine_index/gust_tombstone_mgr/eviction_compactor.py` `src/wind_turbine_index/gust_tombstone_mgr/service.py` | `tests/test_gust_tombstone_mgr.py` |
| 快照世代路由 (`wind_snapshot_router`) | 基于 SQLite WAL `BEGIN IMMEDIATE` 的乐观锁世代推进、生效区间防重叠与原子 JSON 清单 | 模块门面 `service.py` | `src/wind_turbine_index/wind_snapshot_router/contracts.py` `src/wind_turbine_index/wind_snapshot_router/epoch_router.py` `src/wind_turbine_index/wind_snapshot_router/service.py` | `tests/test_wind_snapshot_router.py` |
| 船组窗口匹配 (`crew_window_matcher`) | 船组效用打分、单趟在线重缩放 Softmax、空匹配安全指标、批不变推理与哈希缓存失效 | 模块门面 `service.py` | `src/wind_turbine_index/crew_window_matcher/contracts.py` `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py` `src/wind_turbine_index/crew_window_matcher/service.py` | `tests/test_crew_window_matcher.py` |
| 大风撤单引擎 (`storm_revoke_engine`) | 按预警集群裁定封海驱逐范围（预报越限 ∪ 晚到实测阵风/浪高越限）、登记驱逐墓碑并原子签发大风撤单回滚世代与含逐台依据的清单 | 模块门面 `service.py` | `src/wind_turbine_index/storm_revoke_engine/contracts.py` `src/wind_turbine_index/storm_revoke_engine/gale_revoker.py` `src/wind_turbine_index/storm_revoke_engine/service.py` | `tests/test_storm_revoke_engine.py` |
| 实测海况接入 (`sea_state_feed`) | 晚到海面实测阵风/浪高记录校验、`record_id` 幂等去重、按测量时刻折叠最新值并签发海况覆盖层指纹 | 模块门面 `service.py` | `src/wind_turbine_index/sea_state_feed/contracts.py` `src/wind_turbine_index/sea_state_feed/sea_state_watch.py` `src/wind_turbine_index/sea_state_feed/service.py` | `tests/test_sea_state_feed.py` |
| 海上对账台账 (`wind_parity_ledger`) | 校验驱逐风机零漏出、装机兆瓦守恒、路由与匹配器 `snapshot_hash` 一致性并落账 | 模块门面 `service.py` | `src/wind_turbine_index/wind_parity_ledger/contracts.py` `src/wind_turbine_index/wind_parity_ledger/ledger_reconciler.py` `src/wind_turbine_index/wind_parity_ledger/service.py` | `tests/test_wind_parity_ledger.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 (M1 / M2) | 恰好等于窗口结束时刻 `window_end` 的出海派单仍被视作有效窗口；常见误区：采用闭区间 `window_start <= ts <= window_end` 导致越界调度 | 统一使用半开区间 `[window_start, window_end)` 判定出海窗口归属 | `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py:13` | `tests/test_nacelle_slot_feed.py::TestNacelleSlotFeed::test_half_open_marine_window` |
| 版本生效时间窗重叠控制 (M4) | 回溯写入历史海上窗口世代与当前在线世代有效区间重叠；常见误区：直接追加新世代导致同一海域时段存在重叠活跃快照 | 在 `BEGIN IMMEDIATE` 中检测 `[valid_from, valid_until)` 冲突并抛出 `MarineWindowConflict` | `src/wind_turbine_index/wind_snapshot_router/epoch_router.py:35` | `tests/test_wind_snapshot_router.py::TestWindSnapshotRouter::test_overlapping_backdated_epoch_rejected` |
| 并发更新乐观锁冲突拦截 (M4 / M6) | 大风撤单与常规窗口更新并发提交时发生陈旧指针覆盖；常见误区：不校对版本号直接覆盖 `epoch_router_head` 导致撤单丢失 | 严格校对 `expected_lock_version` 乐观锁并在失配时拒绝 `EpochCasMismatch` | `src/wind_turbine_index/wind_snapshot_router/epoch_router.py:39` | `tests/test_wind_snapshot_router.py::TestWindSnapshotRouter::test_cas_lock_rejects_stale_promotion` |
| 极端得分数值溢出稳定性 (M5) | 极端效用分（±450）输入下 Softmax 溢出 `inf` 或全零除零；常见误区：直接调用 `exp` 而不动态缩放产生 `NaN` | 采用单趟在线重缩放 Softmax，与 Decimal 参考误差 `<1e-6` | `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py:16` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_online_softmax_stability_against_decimal` |
| 时序防穿越与折外隔离 (M1) | 未来气象预报报文（`forecast_issued_ts > bulletin_cutoff_ts`）泄露进当前索引；常见误区：忽略预报发布时间戳直接合入当前状态导致时间穿越 | 在 `inspect_slot_event` 隔离或拒收超前预报，输出 `FORECAST_HORIZON_LEAKAGE` | `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py:37` | `tests/test_nacelle_slot_feed.py::TestNacelleSlotFeed::test_future_forecast_leakage_isolated` |
| 空集与零正样本安全评测 (M5) | 无可用安全海域窗口时评估 Recall/NDCG/MRR 发生除零崩溃；常见误区：未区分空匹配与无标注集合，直接除以零 | 显式统计 `zero_hit_count` 并返回 `NO_SAFE_WINDOW` / `EMPTY_MATCH_OR_TRUTH` | `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py:82` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_empty_match_safe_metrics` |
| 单条与拼批推理结果一致性 (M5) | 多船组批量匹配与单船组逐条匹配因共享状态产生分数偏差；常见误区：在批处理内部跨请求做均值/方差缩放 | 每个船组请求独立打分与在线归一，保证 `batch=1` 与 `batch=N` 一致 | `src/wind_turbine_index/crew_window_matcher/service.py:88` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_single_vs_batch_matching_invariance` |
| 版本与参数变更缓存自动失效 (M2 / M5) | 大风撤单推进新世代后，下游船组匹配仍返回旧快照缓存风机；常见误区：缓存未绑定 `snapshot_hash` 导致返回已撤单风机 | 检测到 `snapshot_hash` 变更后自动清空 `_memo` 并重新匹配 | `src/wind_turbine_index/crew_window_matcher/service.py:35` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_snapshot_hash_change_clears_matcher_memo` |
| 晚到实测海况驱动匹配阻断 (M5 / M8) | 实测阵风/浪高记录晚于世代入库到达，入库预报尚未更新；常见误区：匹配只看入库预报，放行实测已越限的风机 | 匹配入口按实测覆盖层逐台硬阻断（阵风越 `max_safe_wind_ms`、浪高越全局底线或单机限值），海况指纹纳入缓存失效键 | `src/wind_turbine_index/crew_window_matcher/service.py:94` | `tests/test_sea_state_feed.py::TestMatchEntrySeaState::test_measured_gust_blocks_turbine_with_stale_forecast` |
| 全局浪高底线入口生效 (M2 / M5) | 单机 `wave_limit_m` 宽于全局底线 `max_safe_wave_m` 时底线被绕过；常见误区：只比对单机限值，全局底线形同虚设 | 检索与效用打分按 `min(wave_limit_m, max_safe_wave_m)` 钳制，`observed_wave_m` 越底线在匹配入口直接拒派并标注 `GLOBAL_WAVE_FLOOR_BREACH` | `src/wind_turbine_index/blade_inverted_seg/turbine_segment.py:126` `src/wind_turbine_index/crew_window_matcher/service.py:76` | `tests/test_sea_state_feed.py::TestMatchEntrySeaState::test_global_wave_floor_blocks_request_at_entry` |
| 封海驱逐范围系统裁定 (M6 / M8) | 整集群封停误停避风低浪区正常风机，仅按旧预报逐台撤单又漏掉实测突发险情；常见误区：驱逐范围在"全封"与"全不封"之间极端摇摆 | 预警集群内按预报越限 ∪ 实测阵风/浪高越限逐台裁定，避风正常风机保留；撤单清单 `revocation_basis` 逐台记录依据与证据记录号，实测证据优先 | `src/wind_turbine_index/storm_revoke_engine/gale_revoker.py:19` | `tests/test_sea_state_feed.py::TestStormAdjudication::test_scoped_eviction_spares_sheltered_turbine` |
| 撤单拒收零残存与重试幂等 (M4 / M6) | 撤单在 CAS 校验前先落墓碑，版本冲突拒收后残存驱逐；重试重复登记墓碑与清单；常见误区：副作用先于乐观锁校验落库 | CAS 推进成功前零持久化；墓碑 `INSERT OR REPLACE` 去重；按 `alert_id` 幂等回放已存清单，参数漂移报 `ALERT_ID_CONFLICT` | `src/wind_turbine_index/storm_revoke_engine/service.py:103` | `tests/test_sea_state_feed.py::TestStormAdjudication::test_cas_reject_leaves_no_residual_eviction` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
