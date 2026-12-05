# 系统契约与接口规范 (`SPEC.md`)

## 1. 架构与模块依赖拓扑（严格 DAG）

系统采用 7 个物理隔离的领域子包与 1 个共享 WAL 基础设施模块（`core/wal_registry.py`），跨模块导入严格限制在公开门面（`__init__.py`、`contracts.py`、`service.py`），无任何循环依赖或私有引擎穿透：

```text
M1 part_tokenizer ──▶ M2 package_normalizer ──┐
                                              ├──▶ M3 bom_synonym_graph ──▶ M4 eol_compliance_gate ──▶ M5 temp_grade_ranker ──┐
M6 lexicon_release_ctrl ──────────────────────┴──────────────┴───────────────────────┘                                        ├──▶ M7 rewrite_audit_log
```

## 2. 跨模块状态与词典世代传播链路

1. **发布提交（M6 `lexicon_release_ctrl`）**：在 SQLite WAL 事务（`BEGIN IMMEDIATE`）内校对 `expected_version`，通过乐观锁后写入新世代记录与规范化 `config_hash`（覆盖排序后的同义边、EOL 规则、温标与拒识策略及世代号）。
2. **下游绑定与缓存失效（M3 `bom_synonym_graph` & M4 `eol_compliance_gate`）**：执行改写与合规检查时比对当前 `EditionSnapshot` 的 `(edition_id, config_hash)`；一旦发生漂移立即清空陈旧缓存、重编译内存图/规则表，并累加 `invalidations` 计数。
3. **台账落盘与回放核验（M7 `rewrite_audit_log`）**：将 `edition_id`、`edition_version`、`config_hash`、`input_hash`、`output_hash`、拦截单列表与改写树写入 WAL 审计表，支持同版本确定性回放校验与跨版本拦截差异对比。
4. **改写入口推荐料单跳回灌（`BomRewritePipeline.rewrite` 编排阶段）**：首轮 M3→M4 后，仅从**首轮 `blocked_tickets`** 的 `recommended_replacement` 收集显式推荐料；已在改写树中的料号只做溯源关联，缺失料号以 `INTERCEPT_RECOMMENDATION` 关系构造带 lineage 的 `RewriteCandidate/RewriteNode` 补回改写树。补回前按规则 `replacement_temp_grade/replacement_voltage_v` 与同义图边属性解析评级，温区等级或耐压低于 `NormalizedPartQuery` 诉求的推荐料被硬护栏抑制并记入 `backfill_report`。补回候选随后**送同一 M4 闸门复检**：仍命中阻断规则的推荐料追加拦截单且不进终排；二轮拦截单的推荐料不再追踪、也不重新跑 M3 图扩展，因此反馈严格只有一跳，多跳链无法把禁料带回终排。首轮原拦截单原样保留，复检结果与首轮结果合并后交给**同一 M5 ranker** 按既有 logit 公式统一排序，不设独立放行口径。每条补回的评级来源、护栏结论、闸门处置、最终名次与 `raw_logit` 写入 `RewriteTreeResult.backfill_report`，排序分项见 `RankedCandidate.score_detail`。

## 3. 核心数据契约

### 3.1 `PartToken`（M1 输出）

| 字段 | 类型 | 约束与不变量 |
| --- | --- | --- |
| `raw_surface` | `str` | 必须满足 `raw_query[char_start:char_end] == raw_surface` |
| `normalized_text` | `str` | 全角/连字归一化后的标准串 |
| `char_start`, `char_end` | `int` | 原文 Unicode 码点区间，单调不重叠 |
| `byte_start`, `byte_end` | `int` | 原文 UTF-8 字节区间，解码后等于 `raw_surface` |
| `kind` | `TokenKind` | `MPN_CORE` / `CAPACITANCE` / `RESISTANCE` / `INDUCTANCE` / `VOLTAGE` / `PACKAGE` / `DIELECTRIC` / `TEMP_RANGE` 等 |

### 3.2 `NormalizedPartQuery`（M2 输出）

- 统一封装代码：`2012M -> 0805`、`1608M -> 0603`、`SOP8/SO-8 -> SOIC-8`、`LQFP48 -> LQFP-48`。
- 统一电学值：`0.1uF` / `100nF` / `104K` 归一至 `100nF`（SI `1e-7 F`）；`4K7` / `4.7kΩ` 归一至 `4.7kOHM`；`2R2`（电感语境）归一至 `2.2uH`。
- 统一温区等级：`COMMERCIAL (0..70C) < INDUSTRIAL (-40..85C) < AUTOMOTIVE_G1 (-40..125C) < MILITARY (-55..125C)`。

### 3.3 `ComplianceInterceptTicket`（M4 停产禁用拦截单）

- 时间窗采用 UTC 半开区间 `[effective_from_utc, effective_until_utc)`；带偏移时间戳（如 `+08:00`）先换算至 UTC 再比较。
- 多规则重叠按严重度排序：`PROHIBITED > EOL > ROHS_RESTRICTED > NRND > ACTIVE`。

### 3.4 `RankingResult`（M5 校准与拒识决策）

- `ACCEPT`：满足非 OOD 条件且 `top_probability >= min_accept_probability`，多候选时满足 `top_margin >= min_margin_for_accept`。
- `ABSTAIN_LOW_CONFIDENCE`：域内有效查询但候选分差过小或置信度不足。
- `REJECT_OOD`：候选为空、词元覆盖率低于 `min_token_coverage`、最高原始 Logit 低于 `min_raw_logit` 或自由能高于 `max_free_energy`。
- `RankedCandidate.score_detail.terms` 给出该候选 `path_weight / hop_depth / direct_seed_prior / package_adjustment / temp_grade_adjustment / nrnd_warning_adjustment` 分项，补回料与原候选共用同一打分公式，排序依据可逐项复核。

### 3.5 `RewriteTreeResult.backfill_report`（拦截单推荐料单跳回灌溯源）

`backfill_report` 是由现改写入口 `pipeline.rewrite`（CLI `rewrite` 与 `POST /api/v1/rewrite` 同源）填充的确定性 JSON 溯源数组，每个唯一推荐料一条：

| 字段 | 含义 |
| --- | --- |
| `recommendation` | 拦截单 `recommended_replacement` 归一化大写后的料号 |
| `sources` | 触发该推荐的首轮拦截单溯源（`source_part/ticket_id/rule_id`，同一推荐被多单引用时聚合） |
| `state` | `ALREADY_IN_TREE`（已在 M3 树中，不重复注入）/ `INJECTED_PENDING`（已补回待复检）/ `INJECTED_RANKED`（复检放行并进终排）/ `INJECTED_WARNED`（NRND 告警但仍排序）/ `INJECTED_BLOCKED`（复检仍被拦截，追加拦截单、不进终排）/ `SUPPRESSED_SPEC_FLOOR`（温区/耐压低于查询诉求）/ `SUPPRESSED_BUDGET`（超出 `max_backfill_candidates`） |
| `injected` | 是否作为新候选补入改写树 |
| `temp_grade` / `voltage_v` / `rating_source` | 补回料评级与来源（`RULE` 规则标注优先、`GRAPH` 同义图边属性、`UNKNOWN` 未声明） |
| `assigned_weight` / `depth` | 补回候选在 M3 权重尺度上的确定性赋值（策略 `replacement_backfill.recommendation_weight`，默认 `0.9`；`depth=1`） |
| `spec_check` | `OK` / `UNVERIFIED`（查询有诉求但推荐料评级未声明，按 M3/M5 既有约定不臆测）/ `FAILED` |
| `reasons` | 护栏失败码（如 `TEMP_GRADE_COMMERCIAL_BELOW_QUERY_AUTOMOTIVE_G1`、`VOLTAGE_25V_BELOW_QUERY_50V`）或复检拦截码（如 `BACKFILL_RE_BLOCKED:R2:PROHIBITED`） |
| `final_rank` / `raw_logit` / `calibrated_probability` | 终排中的名次与分数回写，构成“谁先出”的可复核依据 |

不变量：

- 回灌只消费首轮 `ComplianceEvaluationResult.blocked_tickets`；二轮补回拦截单的推荐料与 M3 图的推荐料邻接边均不被遍历，反馈深度恒为一跳。
- 首轮拦截单对象原样保留在最终 `compliance.blocked_tickets` 与 M7 台账 `blocked_parts` 中；补回复检新产生的拦截单仅追加。
- 补回候选与图候选进入同一个 `TempGradeRankerService.rank`，概率为合并候选集上的同一温度缩放 Softmax；不存在独立放行/排序口径。
- 策略段 `replacement_backfill`（`configs/bom_lexicon_policy.json`）支持 `enabled` 开关、权重/深度、护栏开关、未知评级策略与数量上限；关闭时行为与旧版单遍链路完全一致。

## 4. HTTP 诊断与业务 API 路由

服务基于 `http.server.ThreadingHTTPServer`，支持 `--host`、`--port`（支持 `0` 动态端口）、`--db`、`--policy`、`--seed` 参数：

| 方法 | 路径 | 所属模块 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 系统 | 返回 WAL 模式、当前活跃词典世代及 `config_hash` |
| `GET` | `/routes` | 系统 | 返回全部可用端点清单 |
| `POST` | `/api/v1/tokenize` | M1 | 切分查询并返回字符/字节 Offset 不变量核验 |
| `POST` | `/api/v1/normalize` | M2 | 返回规范化规格键与等价签名 |
| `POST` | `/api/v1/expand` | M3 | 返回受控束搜索改写树、环报告与缓存遥测 |
| `POST` | `/api/v1/compliance/check` | M4 | 返回放行候选与停产/RoHS 拦截单 |
| `POST` | `/api/v1/rank` | M5 | 返回温度校准概率分布与 OOD 判定 |
| `POST` | `/api/v1/rewrite` | 全链路 | 执行 M1→M7 完整改写；含拦截单推荐料单跳回灌与同口径复检排序，返回改写树（含 `backfill_report`）、拦截单与终排并落盘审计台账 |
| `GET` | `/api/v1/editions` | M6 | 查询词典世代历史与灰度切流指针 |
| `POST` | `/api/v1/editions/release` | M6 | 乐观锁提交新词典世代（版本冲突返回 HTTP 409） |
| `POST` | `/api/v1/editions/canary` | M6 | 调整灰度切流比例与目标世代 |
| `GET` | `/api/v1/audit/records` | M7 | 按世代/请求号/决策检索改写台账 |
| `POST` | `/api/v1/audit/replay` | M7 | 触发跨版本回放核验并返回差异摘要 |

## 5. CLI 子命令

- `demo`：运行 `sample_data/bom_queries_normal.json` 并核验同版本确定性回放。
- `degraded`：运行 `sample_data/bom_queries_degraded.json` 验证异常降级、全角映射、跨时区拦截与 OOD 拒识。
- `rewrite`：单条查询改写。
- `release-edition`：读取 JSON 词典文件并按 `--expected-version` 乐观锁发布（冲突退出码 `2`）。
- `replay`：跨世代回放并支持 `--export` 原子 JSON 导出。
- `serve`：启动 HTTP 服务。
