# `recycled_resin_ab` 数据契约与算法规格说明

## 1. 请求与实验调度契约
### 1.1 改性塑料采购商推荐请求 (`BuyerPelletRequest`)
- `request_id` (`str`, 非空): 请求唯一标识。
- `buyer_id` (`str`, 非空): 改性塑料采购商标识，作为盐值分桶主键。
- `polymer_family` (`str`, 非空): 再生树脂品类，仅支持 `configs/ortho_policy.json` 中定义的 `rPP` / `rABS` / `rPA6` / `rHDPE` / `rPC` / `rPET`；其余材质（如 `CERAMIC_POWDER`）触发 `OOD_POLYMER_UNSUPPORTED`。
- `target_mfi` (`float`, 有限实数): 目标熔融指数（g/10min），须落在对应树脂物理包络 `[mfi_min, mfi_max]` 内，越界触发 `OOD_MFI_RANGE_EXCEEDED`。
- `mfi_tolerance` (`float`, `> 0`): 允许熔指公差带。
- `max_ash_pct` (`float`, `>= 0`): 最大灰分上限百分比。
- `request_ts` (`str`, ISO-8601 带时区偏移 `Z` 或 `±HH:MM`): 统一转换为 UTC 并以严格半开区间 `[start_utc, end_utc)` 判定实验是否生效；无时区偏移时间戳返回 `NAIVE_TIMESTAMP_FORBIDDEN`。
- `raw_logits` (`list[float]`, 可选): 排序模型原始输出，所有元素须为有限实数。

### 1.2 盐值分桶公式
```text
bucket_id = int.from_bytes(sha256(f"{layer_salt}:{buyer_id}".encode("utf-8"))[:8], "big") % total_buckets
```
默认 `total_buckets = 1000`，每个实验分桶槽位为半开区间 `[slot_start, slot_end)`。

## 2. 正交优先级仲裁与槽位守恒
- **优先级序**：`safety_holdback (400) > exclusive_domain (300) > orthogonal_layer (200) > baseline (100)`，同级按 `(layer_id, experiment_id, variant_id)` 字典序打破平局，仲裁输出与输入规则列表排列顺序无关。
- **冲突记录 (`ArbitrationConflict`)**：当 `safety_holdback` 或 `exclusive_domain` 抢占生效时，所有被抑制规则均写入 `conflicts`；同一 `orthogonal_layer` 内若多个实验同时命中，保留排序首项并记录 `SAME_LAYER_SLOT_COLLISION`。
- **变体槽位切分**：使用 Hamilton 最大余额法将 `[slot_start, slot_end)` 精确划分为互不重叠的变体子区间，保证各变体槽位宽度之和严格等于 `slot_end - slot_start`。

## 3. SRM 卡方检验与 Welford 退货率监测
### 3.1 卡方 SRM 检验 (`compute_srm_diagnostic`)
- 设观察流量为 $O_1, \dots, O_k$，总流量 $N = \sum_i O_i$，归一化期望权重为 $w_i$，期望流量 $E_i = N \cdot w_i$。
- 若 $N = 0$，返回状态 `EMPTY_TRAFFIC` 且 `p_value = 1.0`；若某桶 $E_i = 0$ 且 $O_i > 0$，直接标记 `ZERO_EXPECTED_BUCKET_TRAFFIC` 且 `srm_detected = True`。
- 统计量 $\chi^2 = \sum_{E_i > 0} \frac{(O_i - E_i)^2}{E_i}$，自由度 $df = \max(1, k_{\text{active}} - 1)$，右尾 $p$ 值通过正则化上不完全伽马函数 $Q(df/2, \chi^2/2)$ 计算（误差容限 `< 1e-8`）。当 $N \ge \text{min\_total\_traffic}$ 且 $p < \alpha$（默认 `0.001`）时触发 `SRM_DETECTED`。

### 3.2 单趟 Welford 退货率方差监测 (`WelfordMonitor`)
- 递推公式：$\delta = x_n - \mu_{n-1}$，$\mu_n = \mu_{n-1} + \delta / n$，$M_{2,n} = M_{2,n-1} + \delta (x_n - \mu_n)$。
- 样本方差 $s^2 = \max(0, M_2 / (n - 1))$，安全标准差 $\sigma_{\text{safe}} = \sqrt{s^2 + \varepsilon}$（默认 $\varepsilon = 10^{-9}$）。当历史序列为常数（零方差）或样本不足时，不发生除零并输出有限 `z_score` 与明确状态码。

## 4. 熔断状态机与校准 / OOD 门限
- **熔断状态机**：`CLOSED -> HALF_OPEN -> OPEN -> ROLLED_BACK`。满足 `srm_detected` 或 `current_return_rate >= mfi_return_rate_max` 时立即跳变至 `OPEN` 并签发 `RollbackVoucher`（包含 `voucher_id`、前后版本号、`config_hash` 与指标快照），流量回切至 `control` 组。
- **平移稳定 LogSumExp 与 Softmax**：
  $$\text{LogSumExp}(z) = m + \ln \sum_i \exp(z_i - m), \quad m = \max_i z_i$$
  校准温度 $T = 1.65$，以 `Decimal` 最大余额法量化概率使其严格满足 $\sum_i p_i = 1.000000$，千分比基点配额求和等于 `10000`；相对高精度 `Decimal` 参考实现绝对误差 `< 1e-6`。
- **Helmholtz 自由能 OOD 拒判**：$E(z) = -T \cdot \text{LogSumExp}(z / T)$；当 $E(z) > E_{\text{threshold}}$（默认 `-2.15`）时标记 `ood_rejected = True` 并返回 `OOD_ENERGY_REJECTED`。
- **Batch 评估空正样本保护**：在全负样本（`positive_count == 0`）或空批（`sample_count == 0`）情况下返回 `EMPTY_POSITIVE_CLASS` / `EMPTY_EVAL_BATCH` 及 `None` 精确率/召回率，避免 `0/0` 异常。

## 5. WAL 乐观锁、配置传播与错误码表
- **SQLite WAL 与乐观锁**：连接启用 `PRAGMA journal_mode=WAL`，发版与回切在 `BEGIN IMMEDIATE` 中核对 `current_version == expected_version`；失败返回 `STALE_VERSION_CONFLICT`。
- **配置哈希传播**：每次发版或回切重新计算规范化 SHA-256 `config_hash`，在校验阶段依赖图无环后，经 `ConfigHashRegistry` 同步失效 `resin_ortho_grid`、`reject_breaker` 与 `resin_ab_ledger` 缓存。
- **原子导出与只读回退**：账本导出使用 `tempfile.mkstemp + os.fsync + os.replace`；当数据库或导出目录不可写时记录 `fallback_used = True` 与具体 `OSError` 诊断信息，保证接口不崩溃。

| 错误码 | 触发场景 | HTTP 状态 |
|---|---|---:|
| `MALFORMED_JSON` / `MALFORMED_PAYLOAD` | 请求体非合法 JSON 对象或缺少 `Content-Length` | 400 |
| `NAIVE_TIMESTAMP_FORBIDDEN` / `INVALID_TIMESTAMP` | 请求或实验窗口时间缺少时区偏移或格式错误 | 400 |
| `STALE_VERSION_CONFLICT` | 发版或回切携带过期 `expected_version` | 400 |
| `EFFECTIVE_WINDOW_OVERLAP` | 启用严格排他时版本生效时间窗存在重叠 | 400 |
| `STAGE_DEPENDENCY_CYCLE` | 缓存阶段拓扑图存在循环依赖 | 400 |
| `ROUTE_NOT_FOUND` | 访问未注册的 HTTP 路由 | 404 |
| `VERDICT_NOT_FOUND` | 回传/样本查询引用的裁决单不存在 | 400 |
| `VERDICT_NOT_ASSIGNED` | 回传绑定的裁决单没有获胜实验变体（OOD/拒判） | 400 |
| `MISSING_VERDICT_ID` / `MISSING_ORDER_ID` | 实单回传缺少裁决单或实单标识 | 400 |
| `MISSING_WITHDRAW_TARGET` | 撤回请求未提供 `order_id`/`callback_id`/`verdict_id` | 400 |
| `WITHDRAW_TARGET_NOT_FOUND` | 撤回目标没有任何匹配的回传样本 | 400 |
| `INVALID_DEAL_AMOUNT` / `INVALID_TIMESTAMP` | 回传金额非负有限数或时间戳非法 | 400 |
| `GAIN_REPORT_NOT_FOUND` | 查询最近评估报告时尚未计算过评估 | 404 |

## 6. 实单回传、版本钉扎与就绪门控 (`resin_order_feedback`)
### 6.1 裁决单 → 实单回传 → 采用样本
- 撮合分流产生的 `OrthogonalRoutingVerdict` 是不可变曝光凭证；每条实单回传 (`OrderCallback`) 必须携带 `verdict_id` 与 `order_id`，并以 `callback_id`（缺省时由 `SHA-256(verdict_id, order_id, converted, amount, event_utc)` 派生）作为幂等键，落库于 `order_callbacks` 表并对 `callback_id` 建唯一约束。
- **重试幂等**：相同 `callback_id` 的重复回传在 `BEGIN IMMEDIATE` 事务中命中既有行，返回 `duplicate=true, applied=false` 与首次回执，不新增样本、不重复计数；若原样本已被撤回，重试不会使其复活。
- **版本钉扎**：回传入库时从裁决单及其 `config_hash` 对应的 `experiment_revisions` 精确解析 `(experiment_id, variant_id, is_control, config_hash, pinned_namespace_version, action)` 并冗余写入样本。评估与样本查询只使用该钉扎归属，绝不读取当前注册表哈希；因此配置发布/熔断回滚后到达的迟到成交仍归原曝光版本。
- **撤回墓碑**：`POST /api/resin/order/withdraw` 按 `order_id`（优先）/`callback_id`/`verdict_id` 将匹配的 `ACTIVE` 样本置为 `WITHDRAWN` 并记录 `order_withdrawals`；撤回本身以 `withdrawal_id`（缺省由目标三元组派生）幂等。撤回后的所有重新评估只统计 `ACTIVE` 样本，撤回样本计入 `withdrawn_count` 但不进入分子/分母。
- **按裁决单查样本**：`GET /api/resin/order/samples?verdict_id=...`（或 `/api/resin/order/verdicts/{verdict_id}/samples`）返回该裁决单的全部回传记录、钉扎归属、`adopted`/`included_in_evaluation` 标记与计数。

### 6.2 就绪门控（系统决定何时出评估结果）
- 评估按 `(experiment_id, namespace?, config_hash?)` 圈定范围，臂（arm）由钉扎的 `is_control` 区分对照组（`arm_role=control`）与实验组（`treatment`）；同一变体跨 `config_hash` 的样本池化汇总，同时输出 `version_breakdown` 按原版本拆分。
- 门控是纯函数 `evaluate_readiness(arm_stats, policy)`，下列判据全部满足才 `ready=true` 并释放 `comparison`：
  1. `BOTH_ARMS_PRESENT`：对照与实验臂均有钉扎曝光；
  2. `ARM_SAMPLE_QUORUM_NOT_MET`：每臂已采纳（去重且未撤回）回传样本数 ≥ `min_samples_per_arm`（默认 2）；
  3. `TOTAL_SAMPLE_QUORUM_NOT_MET`：合计采纳样本 ≥ `min_total_samples`（默认 4）；
  4. `ARM_EXPOSURE_BASE_NOT_MET`：每臂裁决单曝光数 ≥ `min_exposures_per_arm`（默认 1）；
  5. `ARM_DEAL_QUORUM_NOT_MET`：每臂成交（`converted=true`）数 ≥ `min_deals_per_arm`（默认 1）；
  6. 可选 `ARM_SAMPLE_COUNT_IMBALANCE`（`max_arm_sample_ratio`）与 `CALLBACK_MATURITY_NOT_REACHED`（`maturity_seconds` 成熟窗口 + `min_mature_exposure_ratio`）。
- 未就绪时 HTTP 仍返回 200 与结构化 `readiness`（`status=NOT_READY/NO_DATA`、`reason_codes`、每条判据的 required/observed/satisfied、`progress`），但 `comparison=null`，从机制上杜绝“实验组回传先到即出提升”的回传速度偏差；双组达到法定人数即释放，无需等齐全部回传。阈值可由 `configs/order_feedback_policy.json` 配置并被单次请求覆盖。

### 6.3 增益计算
- 主指标 `deal_conversion_rate = 采纳成交数 / 该臂裁决单曝光数`（默认；曝光分母来自裁决账本，回传快慢不能改变分母）；同时给出 `labeled_positive_rate = 成交样本 / 采纳回传样本`、`deal_amount_sum`、`avg_deal_amount`、`amount_per_exposure` 与回传延迟中位数。
- 对照 vs 实验输出 `absolute_uplift = r_t - r_c`、`relative_uplift = (r_t - r_c)/r_c`、双侧两比例 z 检验 p 值（`math.erf` 正态尾）、`alpha` 下 `significant` 与 `POSITIVE/NEGATIVE/INCONCLUSIVE` 方向，以及 Wilson 95% 率区间和 uplift Wald 区间；当成交数超过率分母（一单多回传的强度场景）时跳过二项推断但保留原始差值。
- 每次评估追加持久化 `gain_evaluation_reports`（`report_id`、范围键、`ready/status`、完整快照 JSON），`GET /api/resin/gain/report` 可取最近一次报告；评估始终基于当前样本实时重算，因此撤回后下一次评估立即剔除该样本。
