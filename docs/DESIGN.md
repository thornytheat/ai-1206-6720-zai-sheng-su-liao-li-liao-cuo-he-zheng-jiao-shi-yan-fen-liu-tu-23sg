# 再生塑料粒料撮合正交实验分流与退货熔断系统 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：面向再生塑料粒料撮合推荐场景的正交实验分流、互斥域优先级仲裁、SRM 流量偏差与熔指（MFI）不符退货护栏及自动熔断回切后端服务，全部基于 Python 3.11 标准库与 SQLite WAL 持久化构建。
- 目标场景：搜推实验平台工程师与风控策略工程师在改性再生粒料撮合排序实验上线期间，执行确定性盐值分桶、防止流量污染并监控熔指不符引起的退货率异常，在指标越限时自动签发回切凭证并切回对照组。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `pellet_req_route` | 改性塑料请求校验、OOD 材质初筛、UTC 半开时间窗 `[start, end)` 归一化与 SHA-256 盐值分桶 | `CLI route` / `POST /api/resin/route` | `src/recycled_resin_ab/pellet_req_route/salt_bucketer.py` | `tests/test_pellet_req_route.py` |
| `resin_ortho_grid` | 正交实验矩阵编译、Hamilton 最大余额法槽位切分、四级优先级仲裁与冲突报告 | `POST /api/resin/route` | `src/recycled_resin_ab/resin_ortho_grid/slot_arbitrator.py` | `tests/test_resin_ortho_grid.py` |
| `resin_srm_stat` | 卡方 SRM 比例检验（含空桶/零流量护栏）与单趟 Welford 退货率方差监测 | `CLI guard` / `POST /api/resin/guard/evaluate` | `src/recycled_resin_ab/resin_srm_stat/srm_welford.py` | `tests/test_resin_srm_stat.py` |
| `reject_breaker` | 退货飙升与 SRM 失衡状态机（CLOSED/HALF_OPEN/OPEN/ROLLED_BACK）及回切凭证签发 | `POST /api/resin/guard/evaluate` | `src/recycled_resin_ab/reject_breaker/breaker_fsm.py` | `tests/test_reject_breaker.py` |
| `resin_uplift_cal` | 平移稳定 LogSumExp/Softmax 校准、Decimal 概率守恒、ECE 评估与 Helmholtz 自由能 OOD 拒判 | `POST /api/resin/route` | `src/recycled_resin_ab/resin_uplift_cal/energy_calibrator.py` | `tests/test_resin_uplift_cal.py` |
| `resin_exp_vault` | SQLite WAL `BEGIN IMMEDIATE` 乐观锁发版、版本时间窗重叠核验与 `config_hash` 广播失效 | `CLI publish` / `POST /api/resin/exp/publish` | `src/recycled_resin_ab/resin_exp_vault/vault_manager.py` | `tests/test_resin_exp_vault.py` |
| `resin_ab_ledger` | 配置指纹绑定的分流裁决单与熔断凭证归档及原子化 JSON 导出 | `CLI ledger` / `GET /api/resin/ledger` | `src/recycled_resin_ab/resin_ab_ledger/voucher_archive.py` | `tests/test_resin_ab_ledger.py` |
| `resin_order_feedback` | 实单回传幂等入库、裁决单版本钉扎、撤回墓碑、就绪门控与实验组/对照组增益评估 | `CLI callback/withdraw/gain/samples` / `POST /api/resin/order/callback|withdraw|evaluate` / `GET /api/resin/order/samples` | `src/recycled_resin_ab/resin_order_feedback/{service,readiness,gain_evaluator,contracts}.py` | `tests/test_resin_order_feedback.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 多条实验规则同时命中同一采购商 | 按代码遍历顺序覆盖导致分流结果随注册顺序漂移 | 强制按 `safety_holdback > exclusive_domain > orthogonal_layer > baseline` 及字典序排序裁决并输出冲突清单 | `src/recycled_resin_ab/resin_ortho_grid/slot_arbitrator.py` | `tests/test_resin_ortho_grid.py::TestResinOrthoGrid::test_priority_arbitration_order_invariant` |
| 跨时区时间戳与版本生效窗口重叠 | `Z` 与 `+08:00` 落入不同桶、边界端点重复命中或新旧版本重叠 | 统一归一化至 UTC 后按严格半开区间 `[start, end)` 判定并显式标记重叠区间 | `src/recycled_resin_ab/pellet_req_route/salt_bucketer.py` | `tests/test_pellet_req_route.py::TestPelletReqRoute::test_utc_half_open_window_boundary_and_timezone` |
| 并发发版与陈旧版本提交覆盖 | 后发起的旧版本请求覆盖最新生效实验与回切状态 | 在 SQLite `BEGIN IMMEDIATE` 事务中校验 `expected_version` 并在不匹配时抛出 `STALE_VERSION_CONFLICT` | `src/recycled_resin_ab/core/resin_wal_store.py` | `tests/test_resin_exp_vault.py::TestResinExpVault::test_optimistic_lock_rejects_stale_version` |
| 极端 Logits 数值溢出与 OOD 误放行 | `exp(±500)` 溢出为 `inf/nan`，或扁平分布外输入获高置信放行 | 减去局部最大值计算平移 LogSumExp/Softmax，以 Decimal 守恒校验和 Helmholtz 自由能门限拒判 | `src/recycled_resin_ab/resin_uplift_cal/energy_calibrator.py` | `tests/test_resin_uplift_cal.py::TestResinUpliftCal::test_extreme_logits_logsumexp_softmax_decimal_oracle` |
| 大常数偏移退货序列与空桶零除 | `E[x^2]-E[x]^2` 相消出现负方差或零方差/空流量除零异常 | 采用单趟 Welford 递推并将 `eps` 置于 `sqrt(var + eps)` 内，对空桶与零流量返回显式状态码 | `src/recycled_resin_ab/resin_srm_stat/srm_welford.py` | `tests/test_resin_srm_stat.py::TestResinSrmStat::test_welford_large_offset_and_zero_variance_safe` |
| 配置变更后下游缓存陈旧复用 | 发版或熔断回切后分桶网格、阈值或账本摘要仍使用旧配置 | 通过非递归 DAG 环检测校验缓存拓扑，更新 `config_hash` 并广播失效三大下游服务缓存 | `src/recycled_resin_ab/core/resin_wal_store.py` | `tests/test_resin_exp_vault.py::TestResinExpVault::test_config_hash_propagation_invalidates_downstream_caches` |
| 实验组回传先到即出增益 | 回传链路快慢被误算成排序提升，或死等两组全量回传耽误评估 | 纯函数就绪门控要求对照/实验臂均达到采纳样本、曝光基底与成交配额并输出逐条判据；未就绪只返回 `NOT_READY` 不释放对比，齐额即出结果；主指标以裁决曝光数为分母 | `src/recycled_resin_ab/resin_order_feedback/readiness.py` | `tests/test_resin_order_feedback.py::TestReadinessGate` |
| 相同回传重试与回滚后迟到回传 | 重试导致样本重复计数；配置回滚后迟到成交被错误归到新版本 | `callback_id` 唯一约束 + `BEGIN IMMEDIATE` 查重，重试返回 `duplicate` 且不复活已撤回样本；入库时按裁决单 `config_hash` 反查修订版本并钉扎 `(experiment,variant,is_control,version)`，评估只读钉扎归属 | `src/recycled_resin_ab/resin_order_feedback/service.py` | `tests/test_resin_order_feedback.py::TestOrderFeedbackService::test_duplicate_retry_acts_once`、`TestRollbackVersionPinning` |
| 成交记录撤回后仍被计入 | 撤单/退款样本残留于增益统计 | 撤回将样本置 `WITHDRAWN` 并幂等记录撤回事件；每次评估实时重算，仅统计 `ACTIVE` 样本，按裁决单查询可见 `adopted/withdrawn` 标记 | `src/recycled_resin_ab/resin_order_feedback/gain_evaluator.py` | `tests/test_resin_order_feedback.py::TestOrderFeedbackService::test_gain_evaluation_uplift_and_withdrawal_exclusion` |

## 4. 核心一致性与工程不变式
- **版本单调与传播一致性**：命名空间版本号严格单调递增（`version = expected_version + 1`），每次发布或熔断回切均重新计算规范化 SHA-256 `config_hash` 并同步清理 `resin_ortho_grid`、`reject_breaker` 与 `resin_ab_ledger` 缓存，使后续分流裁决单精确绑定最新 `config_hash`。
- **概率与配额守恒**：校准概率在 `Decimal` 量子刻度上通过最大余额法严格满足求和等于 `1.000000`，千分位槽位与基点配额严格守恒。
- **确定性重放与只读降级**：相同 `(layer_salt, buyer_id)` 与相同 `config_hash` 跨进程重放得出完全一致的分流裁决单；当存储或导出路径不可写时，系统安全降级并输出结构化诊断字段而不静默丢数。
- **回传归属不可变与评估可撤回**：回传样本在入库瞬间绑定裁决单的曝光版本钉扎字段，配置广播失效不清理也不改写这些样本；撤回是显式墓碑而非物理删除，后续评估基于当前 `ACTIVE` 集合实时重算，保证“回滚不改变历史归属、撤回立即影响后续结论、重试永远只计一次”。

## 5. 当前范围与运行边界
- 纯 Python 3.11 标准库离线自足运行，不依赖任何第三方数值库、外网权重或远程配置中心。
- 已知非目标范围：不包含高并发分布式 KV 缓存集群同步及实时流式 Kafka 消费适配器，单机通过 SQLite WAL 与线程锁保障并发一致性。
