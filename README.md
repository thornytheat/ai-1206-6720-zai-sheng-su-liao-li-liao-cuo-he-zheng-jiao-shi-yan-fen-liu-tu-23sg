> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 再生塑料粒料撮合正交实验分流与退货熔断系统 (`recycled_resin_ab`)

面向改性塑料采购商再生粒料推荐场景的正交 A-B 实验分流、互斥层优先级仲裁、SRM 流量偏差与熔指不符退货护栏及自动熔断回切后端服务。全部代码仅依赖 Python 3.11 标准库，无需外网权重或第三方依赖。

## 核心能力

1. **确定性盐值分桶与半开时间窗路由 (`pellet_req_route`)**：基于 `SHA-256(f"{layer_salt}:{buyer_id}")` 执行可复现千分桶分流，统一将 `Z` / `+08:00` 归一化为 UTC 并以 `[start_utc, end_utc)` 严格判定实验生效窗，拒判非再生塑料粒料 OOD 请求。
2. **正交层与互斥域优先级仲裁 (`resin_ortho_grid`)**：支持 `safety_holdback > exclusive_domain > orthogonal_layer > baseline` 四级优先级裁决，结果与规则注册顺序无关，并输出完整冲突记录。
3. **卡方 SRM 监测与 Welford 退货率漂移监控 (`resin_srm_stat`)**：针对熔指（MFI）不符退货率及分桶流量比执行零除安全卡方检验与单趟 Welford 方差归约，避免大常数偏移抵消。
4. **退货飙升自动熔断器 (`reject_breaker`)**：当 MFI 不符退货率、Z 分数或 SRM p 值越限时触发 `CLOSED -> HALF_OPEN -> OPEN -> ROLLED_BACK` 状态转换并签发回切凭证，自动将实验流量切换至安全对照组。
5. **LogSumExp 转化提升校准与 Helmholtz OOD 拒判 (`resin_uplift_cal`)**：平移稳定 LogSumExp / Softmax 应对极端 Logits，采用 `Decimal` 校验概率和为 `1` 与最大余额法分摊，基于 Helmholtz 自由能拒判非树脂分布外请求。
6. **WAL 乐观锁实验发布与配置哈希广播失效 (`resin_exp_vault`)**：基于 SQLite WAL + `BEGIN IMMEDIATE` 校验单调版本号，拒绝陈旧提交，并在发版或熔断回切后更新 `config_hash` 广播失效下游缓存。
7. **配置绑定裁决账本与原子导出 (`resin_ab_ledger`)**：归档关联 `config_hash` 的正交分流裁决单与熔断回切凭证，通过 `NamedTemporaryFile + os.replace` 原子导出 JSON 账本。
8. **实单回传增益评估与就绪门控 (`resin_order_feedback`)**：将实单回传按 `verdict_id` 钉扎到裁决单曝光时的 `config_hash`/变体/对照组标记（回滚后迟到回传仍归原曝光版本）；相同 `callback_id` 重试幂等只生效一次；成交撤回以墓碑状态剔除后续评估样本。内置**就绪门控**由系统判定何时可发布实验组/对照组增益：任一对比臂缺少已采纳样本配额、曝光基底或成交配额即返回 `NOT_READY` 且不输出增益结论，避免把回传快慢误算成排序提升；双组齐额后自动产出转化率差、相对提升、双比例 z 检验与 Wilson/ uplift 置信区间，并支持按裁决单查询全部采用/撤回样本。

## 快速运行

### 本地运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI

```bash
PYTHONPATH=src python3 -m recycled_resin_ab.cli demo
PYTHONPATH=src python3 -m recycled_resin_ab.cli degraded
PYTHONPATH=src python3 -m recycled_resin_ab.cli route --buyer-id BUYER-PP-8841 --polymer-grade rPP-INJ-20 --target-mfi 18.5
PYTHONPATH=src python3 -m recycled_resin_ab.cli guard --observed-counts 495,505 --expected-weights 0.5,0.5 --mfi-returns 0.012,0.014,0.011
PYTHONPATH=src python3 -m recycled_resin_ab.cli ledger --limit 20
PYTHONPATH=src python3 -m recycled_resin_ab.cli callback --verdict-id VRD-XXXX --order-id ORD-1 --callback-id CB-1 --amount 1280
PYTHONPATH=src python3 -m recycled_resin_ab.cli gain --experiment-id EXP-MFI-AUTO-002
PYTHONPATH=src python3 -m recycled_resin_ab.cli samples --verdict-id VRD-XXXX
PYTHONPATH=src python3 -m recycled_resin_ab.cli withdraw --order-id ORD-1
```

### 启动 HTTP 服务与 Docker Compose

```bash
PYTHONPATH=src RRA_PORT=19220 python3 -m recycled_resin_ab.server
# 或使用 Docker Compose
docker compose up --build -d
curl http://127.0.0.1:19220/healthz
curl http://127.0.0.1:19220/routes
```

## HTTP 接口一览

- `GET /healthz`：服务健康检查与数据库/配置指纹探针
- `GET /routes`：可用路由及参数契约清单
- `POST /api/resin/route`：执行正交分流裁决与 OOD 校验
- `POST /api/resin/guard/evaluate`：评估 SRM 与 MFI 退货护栏并在越限时触发熔断
- `POST /api/resin/exp/publish`：乐观锁发布实验分层配置并广播新 `config_hash`
- `POST /api/resin/exp/rollback`：执行实验回切并签发熔断回切凭证
- `GET /api/resin/ledger`：查询归档裁决单与回切凭证或触发原子导出
- `POST /api/resin/order/callback`：接收实单回传（`callback_id` 幂等；按 `verdict_id` 钉扎原曝光版本；兼容 `/api/resin/order/feedback`、`/api/resin/deal/callback` 等别名）
- `POST /api/resin/order/withdraw`：撤回成交记录（按 `order_id`/`callback_id`/`verdict_id`，撤回重试幂等；兼容 `/api/resin/deal/withdraw`）
- `POST /api/resin/order/evaluate`：运行就绪门控并返回实验组/对照组增益评估（未就绪时 `ready=false` 且 `comparison=null`；兼容 `/api/resin/gain/evaluate`，亦支持 `GET` 带查询参数）
- `GET /api/resin/order/samples?verdict_id=...`：按裁决单查询采用样本（或按 `experiment_id`/`status`/`order_id` 过滤）；另有 `GET /api/resin/order/verdicts/{verdict_id}/samples`
- `GET /api/resin/gain/report?experiment_id=...`：查询最近一次持久化的增益评估报告

## 环境变量

- `RRA_HOST`：监听地址（默认 `0.0.0.0`）
- `RRA_PORT`：监听端口（默认 `8000`，容器映射宿主机 `19220`）
- `RRA_DB_PATH`：SQLite WAL 存储路径（默认 `/app/data/recycled_resin_ab.sqlite3`）
- `RRA_POLICY_PATH`：正交实验策略配置路径（默认 `configs/ortho_policy.json`）
- `RRA_GUARD_PATH`：护栏阈值与校准配置路径（默认 `configs/guard_thresholds.json`）
- `RRA_FEEDBACK_POLICY_PATH`：实单回传增益就绪门控策略路径（默认 `configs/order_feedback_policy.json`，可按请求覆盖 `min_samples_per_arm` 等阈值）
