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

## 4. 晚到实测海况与封海驱逐契约

- **实测记录 (`SeaStateMeasurement`)**：主键 `record_id`，`gust_ms >= 0`、`wave_m >= 0`、`received_ts >= measured_ts`；按 `record_id` 幂等去重（重复接入输出 `duplicate_record_ids` 不报错），同一风机按 `(measured_ts, record_seq)` 折叠取最新实测，与到达顺序无关。
- **匹配入口硬阻断**：`observed_wave_m > max_safe_wave_m` 的请求在匹配入口直接 `NO_SAFE_WINDOW` 并标注 `GLOBAL_WAVE_FLOOR_BREACH`；候选风机最新实测阵风 `> max_safe_wind_ms`、实测浪高超全局底线或超单机 `wave_limit_m` 时逐台剔除并标注 `SEA_STATE_BLOCKED`；检索与打分的波高裕度统一按 `min(wave_limit_m, max_safe_wave_m)` 钳制。匹配缓存以 `(snapshot_hash, 海况指纹)` 为失效键。
- **封海驱逐裁定**：撤单引擎在预警集群内逐台裁定——入库预报风速 `>= gust_threshold_ms`（`FORECAST_WIND_EXCEEDED`）或最新实测阵风 `>= gust_threshold_ms`（`MEASURED_GUST_EXCEEDED`）或实测浪高越全局底线/单机限值（`MEASURED_WAVE_FLOOR_BREACH` / `MEASURED_WAVE_LIMIT_BREACH`）者驱逐；集群内实测安全的避风低浪风机保留。撤单清单 `revocation_basis` 逐台记录依据代码、数值明细与证据记录号，实测证据优先于滞后预报。
- **撤单幂等与零残存**：CAS 乐观锁推进成功前不落任何墓碑/清单，版本冲突拒收后 `gust_evictions` 零残留；同一 `alert_id` 的重试直接回放已提交清单（不新增世代/墓碑/清单），同 `alert_id` 不同参数报 `ALERT_ID_CONFLICT`。
