> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 风电场检修窗口增量索引与大风撤单回滚 (`wind_turbine_index`)

面向海上风电场运维出海窗口调度与机组检索的纯 Python 3.11 标准库后端引擎，覆盖海洋检修窗口增量接入、机组机型与吃水波高倒排段构建、阵风预警墓碑驱逐、SQLite WAL 快照世代原子指针切换、大风预警撤单回滚以及跨模块对账稽核。

## 运行环境

- Python 3.11+（零第三方依赖，纯标准库）
- 默认 HTTP 服务端口：`18506`（容器内 `8000`）

## 常用指令

```bash
# 运行海上窗口增量、船组匹配、大风撤单回滚与对账演示
PYTHONPATH=src python3 -m wind_turbine_index.cli demo

# 运行脏数据退化演示（未来气象预报穿越拦截、陈旧锁冲突、空匹配安全指标）
PYTHONPATH=src python3 -m wind_turbine_index.cli degraded

# 启动 HTTP JSON 服务
PYTHONPATH=src python3 -m wind_turbine_index.server --bind 127.0.0.1 --port 18506

# 执行单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

## HTTP 接口列表

- `GET /healthz`：存活探针与当前活跃世代指针
- `GET /routes`：导出全部 HTTP 路由
- `POST /wind/slots/ingest`：接入检修窗口增量流并检查未来预报穿越
- `POST /wind/sea-state/ingest`：接入晚到的海面实测阵风/浪高记录（按 `record_id` 幂等去重）
- `POST /wind/epoch/promote`：构建倒排段并原子推进活跃世代快照
- `POST /wind/gale/revoke`：触发大风预警撤单回滚并签发含逐台依据的撤单清单
- `POST /wind/crews/match`：按升压站集群、装机兆瓦、船舶吃水与实测浪高匹配风机窗口（强制全局浪高底线与实测海况阻断）
- `POST /wind/tombstones/purge`：清理超风速与撤单风机墓碑
- `GET /wind/parity/report`：生成跨模块对账报告与世代历史
