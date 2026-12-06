# 架构与核心设计 · 风电场检修窗口增量索引与大风撤单回滚 (`wind_turbine_index`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：海上风电运维窗口增量经半开窗口边界与未来预报防穿越校验后，构建升压站集群、装机 MW 与作业能力倒排段；通过 SQLite WAL 乐观锁切换活跃快照世代并签发 `snapshot_hash`，驱动大风预警撤单回滚、下游在线 Softmax 匹配缓存失效与全链路对账。
- **业务场景**：海上风电运维调度中心在海况气象突变与大风预警时维护零冲突可出海检修窗口索引。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 机舱窗口流接入 (`nacelle_slot_feed`) | 解析出海窗口增量事件、半开时间窗校验、气象预报防穿越与 SQLite 持久化 | `src/wind_turbine_index/nacelle_slot_feed/contracts.py` `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py` `src/wind_turbine_index/nacelle_slot_feed/service.py` | `tests/test_nacelle_slot_feed.py` |
| 风机机型倒排段 (`blade_inverted_seg`) | 构建集群/MW分档/船型能力倒排段、吃水波高过滤与快照哈希缓存 | `src/wind_turbine_index/blade_inverted_seg/contracts.py` `src/wind_turbine_index/blade_inverted_seg/turbine_segment.py` `src/wind_turbine_index/blade_inverted_seg/service.py` | `tests/test_blade_inverted_seg.py` |
| 阵风墓碑驱逐 (`gust_tombstone_mgr`) | 识别超风速及撤单风机墓碑并执行倒排段清理压缩，维护兆瓦守恒 | `src/wind_turbine_index/gust_tombstone_mgr/contracts.py` `src/wind_turbine_index/gust_tombstone_mgr/eviction_compactor.py` `src/wind_turbine_index/gust_tombstone_mgr/service.py` | `tests/test_gust_tombstone_mgr.py` |
| 快照世代路由 (`wind_snapshot_router`) | 基于 SQLite WAL `BEGIN IMMEDIATE` 的乐观锁世代推进、生效区间防重叠与原子 JSON 清单 | `src/wind_turbine_index/wind_snapshot_router/contracts.py` `src/wind_turbine_index/wind_snapshot_router/epoch_router.py` `src/wind_turbine_index/wind_snapshot_router/service.py` | `tests/test_wind_snapshot_router.py` |
| 船组窗口匹配 (`crew_window_matcher`) | 船组效用打分、单趟在线重缩放 Softmax、空匹配安全指标、批不变推理与哈希缓存失效 | `src/wind_turbine_index/crew_window_matcher/contracts.py` `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py` `src/wind_turbine_index/crew_window_matcher/service.py` | `tests/test_crew_window_matcher.py` |
| 大风撤单引擎 (`storm_revoke_engine`) | 按预警集群裁定封海驱逐范围（预报越限 ∪ 晚到实测阵风/浪高越限）、登记驱逐墓碑并原子签发大风撤单回滚世代与含逐台依据的清单 | `src/wind_turbine_index/storm_revoke_engine/contracts.py` `src/wind_turbine_index/storm_revoke_engine/gale_revoker.py` `src/wind_turbine_index/storm_revoke_engine/service.py` | `tests/test_storm_revoke_engine.py` |
| 实测海况接入 (`sea_state_feed`) | 晚到海面实测阵风/浪高记录校验、`record_id` 幂等去重、按测量时刻折叠最新值并签发海况覆盖层指纹 | `src/wind_turbine_index/sea_state_feed/contracts.py` `src/wind_turbine_index/sea_state_feed/sea_state_watch.py` `src/wind_turbine_index/sea_state_feed/service.py` | `tests/test_sea_state_feed.py` |
| 海上对账台账 (`wind_parity_ledger`) | 校验驱逐风机零漏出、装机兆瓦守恒、路由与匹配器 `snapshot_hash` 一致性并落账 | `src/wind_turbine_index/wind_parity_ledger/contracts.py` `src/wind_turbine_index/wind_parity_ledger/ledger_reconciler.py` `src/wind_turbine_index/wind_parity_ledger/service.py` | `tests/test_wind_parity_ledger.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M1 / M2：恰好等于窗口结束时刻 `window_end` 的出海派单仍被视作有效窗口：统一使用半开区间 `[window_start, window_end)` 判定出海窗口归属 | `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py:13` | `tests/test_nacelle_slot_feed.py::TestNacelleSlotFeed::test_half_open_marine_window` |
| INV-02 | M4：回溯写入历史海上窗口世代与当前在线世代有效区间重叠：在 `BEGIN IMMEDIATE` 中检测 `[valid_from, valid_until)` 冲突并抛出 `MarineWindowConflict` | `src/wind_turbine_index/wind_snapshot_router/epoch_router.py:35` | `tests/test_wind_snapshot_router.py::TestWindSnapshotRouter::test_overlapping_backdated_epoch_rejected` |
| INV-03 | M4 / M6：大风撤单与常规窗口更新并发提交时发生陈旧指针覆盖：严格校对 `expected_lock_version` 乐观锁并在失配时拒绝 `EpochCasMismatch` | `src/wind_turbine_index/wind_snapshot_router/epoch_router.py:39` | `tests/test_wind_snapshot_router.py::TestWindSnapshotRouter::test_cas_lock_rejects_stale_promotion` |
| INV-04 | M5：极端效用分（±450）输入下 Softmax 溢出 `inf` 或全零除零：采用单趟在线重缩放 Softmax，与 Decimal 参考误差 `<1e-6` | `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py:16` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_online_softmax_stability_against_decimal` |
| INV-05 | M1：未来气象预报报文（`forecast_issued_ts > bulletin_cutoff_ts`）泄露进当前索引：在 `inspect_slot_event` 隔离或拒收超前预报，输出 `FORECAST_HORIZON_LEAKAGE` | `src/wind_turbine_index/nacelle_slot_feed/marine_window_parser.py:37` | `tests/test_nacelle_slot_feed.py::TestNacelleSlotFeed::test_future_forecast_leakage_isolated` |
| INV-06 | M5：无可用安全海域窗口时评估 Recall/NDCG/MRR 发生除零崩溃：显式统计 `zero_hit_count` 并返回 `NO_SAFE_WINDOW` / `EMPTY_MATCH_OR_TRUTH` | `src/wind_turbine_index/crew_window_matcher/vessel_matcher.py:82` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_empty_match_safe_metrics` |
| INV-07 | M5：多船组批量匹配与单船组逐条匹配因共享状态产生分数偏差：每个船组请求独立打分与在线归一，保证 `batch=1` 与 `batch=N` 一致 | `src/wind_turbine_index/crew_window_matcher/service.py:88` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_single_vs_batch_matching_invariance` |
| INV-08 | M2 / M5：大风撤单推进新世代后，下游船组匹配仍返回旧快照缓存风机：检测到 `snapshot_hash` 变更后自动清空 `_memo` 并重新匹配 | `src/wind_turbine_index/crew_window_matcher/service.py:35` | `tests/test_crew_window_matcher.py::TestCrewWindowMatcher::test_snapshot_hash_change_clears_matcher_memo` |
| INV-09 | M5 / M8：晚到实测阵风越限而入库预报未更新时，匹配入口仍按旧预报放行：匹配入口按实测覆盖层逐台阻断，并以海况指纹联动失效匹配缓存 | `src/wind_turbine_index/crew_window_matcher/service.py:94` | `tests/test_sea_state_feed.py::TestMatchEntrySeaState::test_measured_gust_blocks_turbine_with_stale_forecast` |
| INV-10 | M2 / M5：单机 `wave_limit_m` 宽于全局浪高底线 `max_safe_wave_m` 时底线形同虚设：检索与打分统一按 `min(wave_limit_m, max_safe_wave_m)` 钳制，且 `observed_wave_m` 越底线在匹配入口直接拒派 | `src/wind_turbine_index/blade_inverted_seg/turbine_segment.py:126` `src/wind_turbine_index/crew_window_matcher/service.py:76` | `tests/test_sea_state_feed.py::TestMatchEntrySeaState::test_global_wave_floor_blocks_request_at_entry` |
| INV-11 | M6 / M8：封海驱逐范围在"整集群封停"与"仅按旧预报逐台撤单"之间极端摇摆：由系统按预报越限 ∪ 实测阵风/浪高越限逐台裁定，避风低浪区正常风机保留，依据写入撤单清单 | `src/wind_turbine_index/storm_revoke_engine/gale_revoker.py:19` | `tests/test_sea_state_feed.py::TestStormAdjudication::test_scoped_eviction_spares_sheltered_turbine` |
| INV-12 | M4 / M6：撤单遇 CAS 版本冲突拒收后墓碑已落库形成残存驱逐，且重试重复登记：CAS 推进成功前零持久化，按 `alert_id` 幂等回放已存清单，参数漂移报 `ALERT_ID_CONFLICT` | `src/wind_turbine_index/storm_revoke_engine/service.py:103` | `tests/test_sea_state_feed.py::TestStormAdjudication::test_cas_reject_leaves_no_residual_eviction` |
