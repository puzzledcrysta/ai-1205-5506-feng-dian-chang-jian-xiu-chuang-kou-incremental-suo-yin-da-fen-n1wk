# 技术规格契约 (`wind_turbine_index`)

## 1. 海洋检修窗口与防穿越契约

- **窗口增量事件 (`MarineSlotEvent`)**：主键 `turbine_id`，序号 `event_seq`，预报发布时间 `forecast_issued_ts`，单机装机容量 `mw_rating > 0`，所需作业船吃水 `required_vessel_draft_m > 0`，安全波高上限 `wave_limit_m > 0`。
- **半开出海窗口**：出海窗口严格定义为半开区间 `[window_start, window_end)`，仅当 `window_start <= dispatch_ts < window_end` 且 `observed_wave_m <= wave_limit_m`、`required_vessel_draft_m <= vessel_max_draft_m` 时允许匹配。
- **气象预报防穿越**：`forecast_issued_ts > bulletin_cutoff_ts` 的未来气象预报增量在接入期被拦截（`FORECAST_HORIZON_LEAKAGE`），确保历史时刻索引不引用未来风速信息。

## 2. 倒排索引段与快照指针契约

- **多维倒排段**：按 `substation_cluster`、MW 分档 `[4.0, 6.0, 8.0, 11.0, 15.0]` 与作业能力标签 `capabilities` 建倒排，自动剔除风速高于 `max_safe_wind_ms` 或处于 `REVOKE / GALE_HOLD` 的风机。
- **WAL 乐观锁切换**：在 SQLite WAL `BEGIN IMMEDIATE` 中比对 `expected_lock_version == actual_lock_version`，同时拒绝生效区间 `[valid_from, valid_until)` 冲突的回溯写入，输出 SHA-256 `snapshot_hash`。
- **下游缓存同步**：`blade_inverted_seg` 与 `crew_window_matcher` 缓存均以 `snapshot_hash` 为失效键，大风撤单生成新哈希后自动清空旧匹配缓存。

## 3. 在线重缩放 Softmax 与评估契约

- **效用公式**：`utility = 8.0 * (c_wave * wave_margin + c_span * span_norm + c_mw * mw_norm)`，单请求独立算分，严格保持 `batch=1` 与 `batch=N` 一致。
- **单趟在线 Softmax**：维护递推局部最大值 `running_max` 与缩放分母 `running_sum`，极端输入（±450）相对 `Decimal` 参考值最大误差 `< 1e-6`。
- **空结果指标保护**：零命中或无预期风机标注请求计入 `zero_hit_count`，输出 `NO_SAFE_WINDOW` / `EMPTY_MATCH_OR_TRUTH` 而不触发除零异常。
