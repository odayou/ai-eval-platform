# 平台内化式提示词自优化闭环设计（实现对齐版）

> 文档状态：**已实施，按当前代码对齐**  
> 基线版本：v3（设计定稿）→ v4（实现对齐）  
> 适用范围：AI 评测平台已上线的提示词优化闭环  
> 核心结论：**提示词自优化闭环内化为本平台能力。模型调用走外部服务，但“想、记、跑、判”的主控权留在平台内；发布与回滚永远留人工，token 预算耗尽立即停机。**

> v4 实现对齐摘要（覆盖 v3 中已被实现演进替代的条目）：
> - 被测接口**不再要求**手工写 `{{__prompt__}}`；平台自动抽取提示词正文，生成 campaign 内部注入版配置快照，接口存档不改。
> - Thinker 默认走 `LLMConfig`，仅非 OpenAI 协议才用 `EndpointTarget`；输出协议仍为 `diagnosis` / `hypothesis` / `annotation_candidates` / `prompt_patch`。
> - dev / validation / holdout 按样本量切分；**validation 已接入门禁**（dev 通过后才跑，失败早停，不跑 holdout）。
> - 自动多轮已落地为后台编排线程；**门禁通过后停机等人工发布，不会自动发布**。
> - 新增 token 硬预算、调用次数上限、轮次上限三重成本闸；预算耗尽置 `BUDGET_EXHAUSTED` 并停机。
> - 反思 `reflection_json` 自动生成并进入下一轮 Thinker 上下文，零额外模型调用。
> - Thinker 失败样本采样不再每轮固定同一批：明细按轮次轮转（多轮覆盖全部失败样本），上一轮候选评测引入的回归行优先，另附全量失败分布摘要；反思同时记录回归行 ID。
> - 小样本（dev < 20）禁止自动发布，为平台硬约束，不受 `GatePolicy` 调低 `min_sample_size` 影响。

> 使用方式见 [prompt-optimization-usage-guide.md](prompt-optimization-usage-guide.md)。本文件描述设计与实现口径，以当前代码为准。

---

## 一、背景与目标

### 1.1 业务场景

基于数据集和提示词运行 AI 应用后，需要持续迭代提示词：

1. 对运行结果进行标注：正确答案、判断依据、失败原因。
2. 根据失败样本和标注信息优化提示词。
3. 更新被测接口的提示词引用。
4. 基于冻结配置自动执行评测。
5. 按门禁判断是否满足要求。
6. 不满足则继续下一轮，满足则等待人工发布。

这本质上是一个 **评测驱动的提示词自优化闭环**。

### 1.2 最终决策

| 问题 | 结论 |
| --- | --- |
| 闭环主控放在哪里 | 平台内部，一等产品能力 |
| 是否需要外部 Agent 编排 | 不需要；外部系统不负责流程主控 |
| 大模型是否自研 | 不自研；推理调用外部模型服务 |
| 外部模型怎么接 | 默认复用 `LLMConfig`；非 OpenAI 协议服务才用 `EndpointTarget` |
| 提示词是什么 | `PromptVersion.content` 是正文；请求模板通过 `{{__prompt__}}` 引用它，二者分离 |
| 提示词从哪里来 | **平台从被测接口模板自动抽取**，或复用 baseline 已注入版本；不要求用户手工搬运 |
| 谁负责发布/回滚 | **只由人工触发**；自动循环和门禁都不能自行发布 |
| 如何防止成本爆炸 | `max_iterations` + Thinker 调用次数上限 + `thinker_token_budget` 三重硬闸 |
| 平台承担什么 | 想、记、跑、判、审计、版本化；发与回滚由人确认后平台执行 |

一句话：

> **平台自己完成闭环；模型推理走外部配置；发布和回滚由人拍板；钱花完就停。**

### 1.3 关键前置条件（实现口径）

1. **提示词可注入**：campaign 内部必须存在带 `{{__prompt__}}` 的注入版配置快照。该快照由平台从被测接口模板自动抽取生成，被测接口本身无需改造。识别不出字段时由用户指定 `prompt_field_path` 或填写正文。
2. **同口径评测**：候选评测与 baseline 必须共用冻结的场景快照、Judge 模型和 `row_ids`，强制 `result_save_mode=task_only`。手动模式若 baseline 与初始提示词口径不一致，创建 campaign 直接 422 拒绝。
3. **baseline 就绪**：dev / validation / holdout baseline 必须 `completed` 才能作为判定口径；未跑完时等待而非误判。
4. **holdout 隔离**：失败分析、假设生成、标注建议、反思只能读 dev；holdout 只用于最终验收。
5. **成本可控**：Thinker 每轮调用次数、样本数、上下文大小、 campaign 总 token 预算均设硬上限；超限不重试、不发起付费请求。
6. **发布可回滚**：发布只切换 `EndpointTarget.current_prompt_version_id`，旧版本保留供回滚；历史评测与报告不受影响。

### 1.4 四项前提定稿（v4 实现口径）

#### 1.4.1 提示词注入协议

campaign 内部使用的注入版模板（由平台自动生成，接口存档不变）：

```json
{
  "messages": [
    {"role": "system", "content": "{{__prompt__}}"},
    {"role": "user", "content": "{{user_input}}"}
  ]
}
```

评测任务的注入指向：

```json
{
  "prompt_injection": {
    "field": "__prompt__",
    "prompt_version_id": 123
  }
}
```

实现要点：

- `PromptVersion.content` 只存正文；执行时写入运行时变量 `__prompt__`；`input_snapshot` 不保存注入后的提示词。
- `backend/app/core/prompt_extraction.py` 负责抽取与生成注入版配置：
  - 优先 `messages[].role=system.content`，其次顶层 `system_prompt` / `system` / `prompt` / `instruction`；
  - 识别到正文后把该字段替换为 `{{__prompt__}}`，生成注入版 `target_config`；
  - 字段里若混入其他业务变量占位符则拒绝抽取，避免把带变量的文本固化成版本正文。
- 解析优先级：显式版本 > 显式正文 > baseline 已注入版本 > 从模板抽取。
- `POST /api/optimization/prompt-preview` 不写库预览识别结果（正文、字段路径、注入后模板、是否已注入）。
- 自动切分的 baseline 与后续所有候选评测都复用同一份 `subject_config_snapshot`，被测接口存档一行不改。

#### 1.4.2 Thinker 输出协议

```json
{
  "diagnosis": {
    "failure_pattern": "...",
    "root_cause": "...",
    "evidence_row_ids": [12, 19, 23],
    "summary": "..."
  },
  "hypothesis": {
    "statement": "...",
    "expected_effect": "...",
    "risk": "..."
  },
  "annotation_candidates": [
    {"row_id": 12, "expected_answer": "...", "rationale": "..."}
  ],
  "prompt_patch": {
    "type": "replace_text",
    "old_text": "...",
    "new_text": "..."
  },
  "confidence": 0.82,
  "rationale": "..."
}
```

- `prompt_patch.type` 只允许 `replace_text` / `full_rewrite`；`old_text` 必须在当前正文唯一存在。
- 证据行与标注行必须属于 dev；holdout 不得进入上下文。
- 解析失败最多重试 2 次；每次调用前预留 token，超限直接抛 `ThinkerBudgetExceeded`，不重试。
- Thinker 不能发布、删除或修改生产资源。

#### 1.4.3 dev / validation / holdout 切分

| 样本量 | 切分 | 自动发布 |
| --- | --- | --- |
| >= 50 | dev 60% / validation 20% / holdout 20% | 可以，默认仍人工确认发布 |
| 20 ~ 49 | dev 70% / holdout 30%，不做 validation | 不建议自动发布 |
| < 20 | 只做 dev，不做 holdout | 禁止自动发布（硬约束） |

规则：

- 按 `dataset_row_id + split_seed` 哈希切分并分层，结果冻结到 `split_snapshot`。
- **validation 已接入门禁**：dev 通过后跑 validation 复核，不过就早停，不跑更贵的 holdout。
- holdout 失败明细和正确答案不进入 Thinker。
- validation 每轮最多重建 3 次；holdout 每 campaign 最多 3 次验收；均写审计。

#### 1.4.4 默认门禁参数

```json
{
  "min_sample_size": 50,
  "min_pass_rate": 0.85,
  "min_pass_rate_delta": 0.03,
  "max_error_rate": 0.02,
  "max_core_metric_regression": 0.02,
  "slice_field": "demandType",
  "min_slice_sample_size": 10,
  "max_slice_regression": 0.05,
  "validation_pass_rate_tolerance": 0.01,
  "holdout_pass_rate_tolerance": 0.01,
  "max_latency_ratio": 1.2,
  "require_holdout_pass": false,
  "max_iterations": 5,
  "max_thinker_calls_per_iteration": 3,
  "max_thinker_rows": 30,
  "max_context_chars": 60000,
  "auto_publish": false
}
```

- `auto_publish=false`：完成分析、改写、验证，但发布必须人工确认。
- 样本 < 20 时 `auto_publish_allowed` 恒为 false，不受 `min_sample_size` 调整影响。
- `require_holdout_pass` 默认 false；配了 holdout baseline 就强制验收，不配则跳过。

---

## 二、平台基础与已落地能力

### 2.1 复用的平台基础

- 数据集 CRUD、克隆、导入导出、行级编辑、指定行执行。
- 被测接口 CRUD、克隆、测试。
- 评测任务创建、草稿编辑、手动启动、取消、日志。
- 场景快照，历史任务不因场景变更而漂移。
- 报告总览、逐条明细、失败筛选、基线对比、导出。
- `EvalRowResult.input_snapshot`：记录执行时原始数据行，避免回写污染报告口径。

### 2.2 已落地的闭环能力

1. 提示词版本化与自动抽取（`PromptVersion`、`prompt_extraction.py`）。
2. campaign 内部注入版配置快照（`subject_config_snapshot`），接口存档不改。
3. 优化任务与迭代记录（`OptimizationCampaign`、`OptimizationIteration`）。
4. Thinker 失败分析、假设、标注建议、提示词补丁生成。
5. 三层门禁评测编排（dev → validation → holdout），强制 `task_only`。
6. 自动多轮后台编排（`optimization_orchestrator.py`）。
7. token 预算硬闸与停机审计。
8. 反思记忆（`reflection_json`）进入下一轮上下文。
9. 独立标注表、标注版本与审计日志。
10. 前端任务列表、详情、标注工作台、自动循环开关。

---

## 三、核心设计原则

### 3.1 平台拥有闭环主控权

闭环状态、判断标准、版本血缘和发布决策都在平台内，平台不退化为“数据集存储 + 评测执行器”。

### 3.2 外部只提供推理能力

失败分析、假设生成、标注建议、提示词改写都由外部模型完成，但默认走 `LLMConfig`（OpenAI 兼容），必要时走 `EndpointTarget`。模型输出必须解析为结构化工件，不直接落库为自由文本。

### 3.3 Endpoint Target 的两种角色

| 角色 | 说明 |
| --- | --- |
| `subject_endpoint` | 被测对象，即提示词优化目标；接口存档保持不动 |
| `thinker_endpoint` | 可选，非 OpenAI 协议的外部模型 / Agent 服务 |

两者都用 `endpoint_url` / `authorization` / `extra_headers` / `request_body_template` / `response_mapping` / `verify_ssl` 描述调用方式。

### 3.4 所有“想法”都要工件化

`diagnosis_json`、`hypothesis_json`、`annotation_candidates_json`、`prompt_patch_json`、`reflection_json` 都落在迭代记录上，关联数据来源、证据样本、候选版本、评测任务与最终决策。当前以 JSON 字段承载，需要跨迭代检索时再拆表。

### 3.5 原始数据不可被覆盖

标注作为独立版本化叠加层，不覆盖数据集行。提示词草稿不直接改生产接口，先生成候选版本，通过门禁后由人工发布。

### 3.6 成本与不可逆操作的分界线

- **可自动**：分析、改写、复测、门禁、失败后进入下一轮、反思记录。
- **必须人工**：发布、回滚。
- **硬闸**：轮次上限、调用次数上限、token 预算；任一命中立即停机并审计，不依赖模型自觉。
- **执行前可见**：`GET .../cost-estimate` 只读预估剩余轮次下的最坏调用量、token 上界与耗时，用户开始执行前即可判断成本是否可接受。
- **如实边界**：`thinker_token_budget` 硬闸只覆盖 Thinker 推理，不覆盖被测接口与 Judge 的评测调用；后者靠 `max_iterations` 间接约束，且通常是成本大头。评测引擎已采集接口 `usage` 写入 `endpoint_trace`，使预估可按真实 token 计算，但预算闸未纳入这部分消耗。

---

## 四、实际架构

```text
平台内 Optimization Engine
        |
        |-- Campaign Orchestrator      (optimization_orchestrator.py，后台线程)
        |-- Prompt Extractor           (prompt_extraction.py)
        |-- Thinker Client + BudgetGuard (thinker.py)
        |-- Annotation Suggester / Patch Generator (通过 Thinker 结构化输出)
        |-- Eval Task Controller        (optimization.py)
        |-- Gate Evaluator              (optimization_gate.py，dev→validation→holdout)
        |-- Reflection Memory           (reflection_json)
        |-- Publisher / Rollback        (optimization.py，仅人工触发)
        |
        |-- 调用 thinker（LLMConfig 或 EndpointTarget）
        |-- 调用 subject_endpoint（被测应用接口）
        v
Dataset / Endpoint / Eval / Report / Version / Audit
```

### 4.1 主要模块职责

| 模块 | 职责 |
| --- | --- |
| `Campaign Orchestrator` | 后台驱动自动多轮：迭代→评测→门禁→下一轮；门禁通过停机 |
| `Prompt Extractor` | 从接口模板抽取正文，生成注入版配置快照 |
| `Thinker Client + BudgetGuard` | 结构化输出解析、重试、token 预留与累计、超限拒绝 |
| `Eval Task Controller` | 复制 baseline 口径、创建候选/validation/holdout 评测、等待状态推进 |
| `Gate Evaluator` | 三层门禁判定、样本下限、自动发布许可 |
| `Reflection Memory` | 失败轮次生成反思，下一轮 Thinker 读取 |
| `Cost Estimator` | 只读预估剩余成本：样本数、最坏调用量、token 上界、耗时、已发生消耗；优先用真实 usage |
| `Usage Collector` | 评测引擎从被测接口响应提取 token usage 写入 `endpoint_trace` |
| `Publisher / Rollback` | 人工发布或回滚，切换接口指针并写发布历史 |

---

## 五、核心数据模型

> 标注为“已落地”的即当前代码中的表；标注为“目标态”的仍未建表，当前用 JSON 字段或冻结快照承载。

### 5.1 `PromptVersion`（已落地）

- `id` / `name` / `version` / `content` / `parent_version_id`
- `status`：`draft` / `candidate` / `published` / `archived`
- `change_summary` / `source_iteration_id` / `created_at`

`content` 是提示词正文，不含请求模板结构。

### 5.2 `OptimizationCampaign`（已落地）

- 标识：`id` / `name` / `description` / `status`
- 资源：`subject_endpoint_id` / `thinker_llm_config_id` / `thinker_endpoint_id`
- baseline：`dev_baseline_eval_id`（必填）/ `holdout_baseline_eval_id`（可选）
- 提示词：`initial_prompt_version_id` / `current_prompt_version_id` / `published_prompt_version_id`
- 配置：`gate_policy_id` / `max_iterations` / `current_iteration`
- 冻结快照：`split_snapshot` / `subject_config_snapshot` / `publish_history`
- 自动循环与预算：`auto_loop_enabled` / `thinker_call_count` / `thinker_token_count` / `thinker_token_budget`（默认 200000）
- 审计：`created_by` / `created_at` / `updated_at`

`dev_dataset_version_id` / `holdout_dataset_version_id` 字段保留，当前未使用。

### 5.3 `OptimizationIteration`（已落地）

- 标识：`id` / `campaign_id` / `iteration_no` / `status`
- 工件（JSON）：`diagnosis_json` / `hypothesis_json` / `annotation_candidates_json` / `confirmed_annotations_json` / `prompt_patch_json` / `reflection_json`
- 版本：`base_prompt_version_id` / `candidate_prompt_version_id`
- 评测：`eval_task_id` / `validation_eval_task_id` / `validation_attempts` / `holdout_eval_task_id` / `holdout_attempts`
- 结果：`report_summary_snapshot` / `gate_result_json`
- 决策：`decision`（`accept` / `reject` / `publish`）/ `decision_reason`

唯一约束：`(campaign_id, iteration_no)`。

### 5.4 `GatePolicy`（已落地）

- 通过率/错误率：`min_pass_rate` / `min_pass_rate_delta` / `max_error_rate`
- 样本：`min_sample_size` / `min_slice_sample_size`
- 指标：`core_metric_names` / `max_core_metric_regression` / `slice_field` / `max_slice_regression`
- 门禁链：`validation_pass_rate_tolerance` / `holdout_pass_rate_tolerance` / `require_holdout_pass`
- 资源约束：`max_latency_ratio` / `max_latency_ms` / `max_cost` / `max_iterations` / `max_thinker_calls_per_iteration` / `max_thinker_rows` / `max_context_chars`
- 发布：`auto_publish`（默认 false，且受样本 < 20 硬下限约束）

### 5.5 `DatasetRowAnnotation` / `AnnotationVersion` / `AuditLog`（已落地）

- `DatasetRowAnnotation`：逐行标注的权威记录，不覆盖原始数据集；`status` 为 `candidate` / `confirmed` / `rejected`。
- `AnnotationVersion`：一批已确认标注形成的版本快照。
- `AuditLog`：关键动作审计，带 `idempotency_key`，覆盖创建、迭代、标注、判定、发布、回滚、自动循环停机、validation 启动等。

### 5.6 目标态（未建表）

以下实体当前以 JSON 字段或冻结快照承载，需要跨迭代检索/统计时再拆表：

- `DatasetVersion`：当前用 `split_snapshot` 的 `row_ids` 与 `EvalRowResult.input_snapshot` 代替。
- `EndpointTargetVersion`：当前用 `campaign.subject_config_snapshot` 代替。
- `Hypothesis` / `PromptPatch` / `DiagnosisReport`：当前内嵌于迭代 JSON 字段。
- `ReflectionNote`：当前为 `OptimizationIteration.reflection_json`。

---

## 六、状态机（实现口径）

### 6.1 Campaign 状态

```text
CREATED
  -> ACCEPTED        (判定 accept，只推进 campaign.current)
  -> PUBLISHED       (人工发布，同步推进 endpoint.current)
  -> ROLLED_BACK     (人工回滚)

CREATED / ACCEPTED
  -> REJECTED        (判定 reject 或评测失败)
  -> BUDGET_EXHAUSTED (token 预算耗尽，后台强制停机)
```

### 6.2 Iteration 状态

```text
PENDING
  -> EVAL_RUNNING    (dev 评测；validation / holdout 期间保持该状态)
  -> GATE_PASSED / GATE_FAILED
  -> DISCARDED       (评测 failed / cancelled)
```

判定通过 `decision` 字段（`accept` / `reject` / `publish`）记录，与 `status` 分离。自动循环在迭代失败后新建下一轮迭代，不复用旧迭代对象。

### 6.3 并发与异步处理

- 一个 campaign 同时只允许一个 `EVAL_RUNNING` 的迭代；启动新一轮前会检查。
- 评测后台执行；`refresh` 按 dev → validation → holdout 顺序推进，运行中刷新只等待，不误判失败。
- 存在“已 accept 但未发布”的迭代时阻塞新一轮，避免 `campaign.current` 与 `endpoint.current` 指针分叉。
- 自动循环后台线程用 `_RUNNING` 集合防重复启动；每轮重新读取数据库状态，人工停止或发布后下次循环即退出。
- `decide` 按 iteration id 幂等；`publish` 对已发布版本幂等。

---

## 七、闭环执行流程

### 步骤 1：创建优化任务

用户选择：

- baseline 来源：手动选择已完成的 dev /（可选）holdout 评测报告，或自动切分数据集由平台创建 baseline；
- 被测接口（无需手工改模板）；
- Thinker：`thinker_llm_config_id` 默认，`thinker_endpoint_id` 可选覆盖；
- 数据集 / 场景 / Judge LLM（自动切分模式必填）；
- 初始提示词（可留空，平台自动解析）；
- 门禁策略、最大迭代次数、token 预算。

平台创建时：解析初始提示词 → 建 PromptVersion → 生成注入版 `subject_config_snapshot` → 设置接口指针 → 写审计。手动模式校验 baseline 口径一致，不一致 422 拒绝。

### 步骤 2：失败分析

只读 dev baseline 的失败样本、已确认标注和历史反思，生成 `diagnosis`。绝不读 holdout 明细。失败样本明细按轮次轮转并优先纳入上一轮回归行，同时提供全量失败分布摘要（见 8.3），防止多轮只盯同一批样本而看不见整体失败结构与新增回归。

### 步骤 3：生成假设

生成结构化假设（失败模式、根因、证据行、预期效果、风险），必须关联证据。

### 步骤 4：生成标注建议

针对 dev 失败样本生成 `expected_answer` / `rationale` / 置信度；人工确认后成为正式标注，进入下一轮上下文。holdout 样本不得进入。

### 步骤 5：生成提示词补丁

v1 只支持 `replace_text` / `full_rewrite`；`old_text` 必须在 base prompt 中唯一存在。生成候选 `PromptVersion`。

### 步骤 6：编译候选配置

平台使用 **campaign 冻结的 `subject_config_snapshot`** 创建候选评测任务并注入候选版本。不再要求被测接口模板含占位符，也不克隆接口存档。

### 步骤 7：执行评测（三层）

1. dev 候选评测：复制 dev baseline 的 `scenario_snapshot` / `llm_config_id` / `row_ids`，强制 `task_only`。
2. dev 通过后自动创建 validation 候选评测，与 validation baseline 对比；不过早停，不跑 holdout。
3. validation 通过后自动创建 holdout 候选评测（若配置），与 holdout baseline 对比不回归。
4. baseline 未跑完时等待；validation/holdout 最多各 3 次重建。

### 步骤 8：报告比较与门禁

平台按 `GatePolicy` 比较通过率、提升幅度、错误率、核心指标、关键切片、耗时等；三层全部通过才 `GATE_PASSED`。失败时写 `reflection_json`，自动循环进入下一轮。

### 步骤 9：判定、发布或回滚

- `decide`：按门禁结果 `accept` / `reject`；`accept` 只推进 `campaign.current`。
- `publish`：人工触发；门禁必须通过、holdout 验收完成（若配置）、迭代已接受；发布时同步推进 `endpoint.current` 并写发布历史。
- `rollback`：人工触发；只切换当前指针，历史评测不变；同时关闭自动循环。
- 自动循环在门禁通过后停机，永不自行发布或回滚。

---

## 八、Endpoint Target 与模型选择

### 8.1 不需要外部编排系统

| 方式 | 适用场景 | 说明 |
| --- | --- | --- |
| `thinker_llm_config_id`（默认） | OpenAI 兼容模型 API | 复用现有鉴权、模型名、调用封装 |
| `thinker_endpoint_id`（可选） | 自建 Agent、非 OpenAI 协议 | 复用 Endpoint Target 的请求模板和响应映射 |

### 8.2 Campaign 中的角色字段

```text
subject_endpoint_id     # 被测接口，提示词优化对象
thinker_llm_config_id   # Thinker 默认模型（OpenAI 兼容）
thinker_endpoint_id     # 可选：非 OpenAI 协议的 Thinker Agent 端点
baseline_llm_config_id  # 自动切分模式下 baseline 评测使用的 Judge LLM
```

三类模型可以相同，但建议分开配置，避免“生成者”和“裁判”相互干扰。

### 8.3 Thinker 上下文

```json
{
  "task": "analyze_failures | propose_prompt_patch | suggest_annotation | reflect",
  "campaign_id": 1,
  "iteration_id": 2,
  "context": {
    "dev_baseline_report_summary": {},
    "failure_overview": {
      "total_rows": 600,
      "total_failed": 117,
      "by_slice": {"按 slice_field 的通过率": {}},
      "failed_metric_means": {},
      "error_top": [],
      "shown_row_ids": [],
      "shown_count": 30,
      "regression_row_ids": [],
      "rotation": {"iteration_no": 2, "window_offset_rows": 30, "total_failed": 117}
    },
    "failed_rows": [],
    "current_prompt": "",
    "metric_definitions": [],
    "historical_attempts": [],
    "confirmed_annotations": [],
    "reflection_notes": [],
    "budget": {"max_rows": 30, "max_context_chars": 60000}
  }
}
```

`failed_rows` 是失败样本明细子集，受 `max_thinker_rows` / `max_context_chars` 截断。为避免每轮盯同一批样本：明细窗口按轮次轮转（`(iteration_no - 1) × max_rows mod total_failed`），多轮逐步覆盖全部失败样本；上一轮候选评测引入的回归行（baseline 通过、候选失败，最多占明细预算一半）优先排在最前。`failure_overview` 基于全量失败行聚合，只占几百 token 且不受截断影响 —— 明细被裁时 `shown_row_ids` 动态同步，Thinker 始终知道整体失败结构与本次明细的覆盖范围。

不得包含 holdout baseline 的失败明细或答案。返回体必须解析为结构化工件。

### 8.4 安全与成本要求

- Endpoint URL 白名单 / SSRF 防护；Authorization 响应脱敏。
- Thinker 返回内容结构校验；不允许任意代码执行；解析器白名单。
- 每次 Thinker 调用前预留输入 + 输出 token，超限抛 `ThinkerBudgetExceeded`，不重试、不发付费请求。
- 调用次数上限 = `max_iterations × max_thinker_calls_per_iteration`；预算耗尽置 `BUDGET_EXHAUSTED` 并写审计。

---

## 九、门禁设计

### 9.1 判定指标

- `pass_rate >= threshold`
- `error_rate <= threshold`
- `sample_count >= min_sample_size`
- `pass_rate - baseline_pass_rate >= min_pass_rate_delta`
- `core_metric_names` 各指标下降不超过 `max_core_metric_regression`
- `slice_field` 各关键分片下降不超过 `max_slice_regression`
- validation 不回归（下降不超过 `validation_pass_rate_tolerance`）
- holdout 不回归（下降不超过 `holdout_pass_rate_tolerance`，配置了才生效）
- 延迟阈值；`max_cost` 字段保留但评测侧不采集 token/费用，不参与判定（Thinker token 单独计入预算硬闸）

### 9.2 数据切分规则

同 1.4.3。切分结果冻结在 `split_snapshot`，holdout 对 Thinker 不可见。

### 9.3 Baseline 隔离规则

- dev baseline：失败分析、假设、标注建议、反思。
- validation baseline：dev 通过后的独立复核关卡，不过早停，不跑 holdout。
- holdout baseline：只在最终验收读取汇总结果，不进入 Thinker 上下文。
- 三轮评测结果分别记录，不混用报告。
- baseline 未完成不作为失败判定，而是等待；`failed` / `cancelled` 且预算耗尽才判失败。

### 9.4 自动发布许可

`auto_publish_allowed = 门禁通过 && policy.auto_publish && 样本数 >= min_sample_size && 样本数 >= 20`。最后一项是平台硬约束，调低 `min_sample_size` 不能绕过。默认 `auto_publish=false`。

---

## 十、对外接口（已实现）

### 10.1 REST API

```text
POST /api/optimization/prompt-preview
POST /api/optimization/campaigns
GET  /api/optimization/campaigns
GET  /api/optimization/campaigns/{id}
GET  /api/optimization/campaigns/{id}/cost-estimate

POST /api/optimization/campaigns/{id}/iterate
POST /api/optimization/campaigns/{id}/prompt-patches/accept
GET  /api/optimization/campaigns/{id}/iterations/{iteration_id}
POST /api/optimization/campaigns/{id}/iterations/{iteration_id}/refresh
POST /api/optimization/campaigns/{id}/iterations/{iteration_id}/decide

POST /api/optimization/campaigns/{id}/auto-loop/start
POST /api/optimization/campaigns/{id}/auto-loop/stop

POST /api/optimization/campaigns/{id}/annotations
POST /api/optimization/campaigns/{id}/annotations/confirm

POST /api/optimization/campaigns/{id}/publish
POST /api/optimization/campaigns/{id}/rollback

GET  /api/optimization/gate-policies
POST /api/optimization/gate-policies
GET  /api/optimization/prompt-versions
POST /api/optimization/prompt-versions
```

### 10.2 边界

- 没有 MCP 主控；MCP 仅可作为未来可选接入层。
- 未来若提供 MCP 高层工具，也只暴露上下文读取与工件提交，不暴露发布/回滚，不暴露裸 CRUD。

---

## 十一、前端产品形态（已实现）

- **优化任务列表**：任务名、状态、当前轮次、最佳提示词、最近门禁结果。
- **创建表单**：baseline 来源切换、自动识别提示词预览、字段路径兜底、token 预算、轮次上限。
- **详情页**：诊断/假设/标注建议/反思、dev / validation / holdout 阶段状态、token 消耗、**预计消耗面板**（样本数、最坏调用量、token 上界、预计耗时、已发生消耗与口径说明）、自动循环启动/停止、发布/回滚记录、审计记录。
- **标注工作台**：dev baseline 失败明细、Thinker 建议、逐条编辑、批量确认/驳回。
- **提示词版本管理**：版本列表、diff、发布状态、回滚入口。

---

## 十二、实施状态

> v3 的“阶段 0~4”已按依赖顺序实施完毕；下表是实际落地状态，而非未来计划。

| v3 阶段 | 状态 | 实现要点 |
| --- | --- | --- |
| 阶段 0：最小版本化底座 | 已落地 | `PromptVersion` / `OptimizationCampaign` / `OptimizationIteration` / `GatePolicy`，JSON 字段承载工件；未建 `DatasetVersion` 独立表 |
| 阶段 1：单轮闭环 | 已落地 | 手动迭代、手工补丁、同口径候选评测、幂等判定、发布/回滚 |
| 阶段 2：内置 Thinker | 已落地 | `thinker.py` 结构化输出、校验与重试、默认 `LLMConfig`；反思自动生成 |
| 阶段 3：自动多轮 | 已落地 | `optimization_orchestrator.py` 后台线程、dev→validation→holdout 推进、失败自动进下一轮、门禁通过停机等人工发布、token 预算停机 |
| 阶段 4：完整工件化 | 部分落地 | `DatasetRowAnnotation` / `AnnotationVersion` / `AuditLog` 已建；`ReflectionNote`、`Hypothesis`、`DatasetVersion` 独立表未建，仍用 JSON 字段/冻结快照 |

后续增强方向（非当前缺口）：跨迭代检索与策略效果统计、独立 `ReflectionNote` 表、validation 评测 token 精确计入预算（需改评测引擎统计）、把 Judge 也抽象到 Endpoint Target。

---

## 十三、验收标准

1. campaign 内部存在注入版配置快照；提示词字段识别不出时明确报错，不静默跑空。
2. 任意一次提示词变更都能追溯到假设和证据样本。
3. 任意一次评测都能追溯到提示词版本、冻结的配置快照和场景快照。
4. 候选评测与 baseline 同口径，强制 `task_only`；手动模式口径不一致直接拒绝。
5. baseline 未完成时等待而非误判失败。
6. 三层门禁按 dev → validation → holdout 顺序推进，validation 失败不跑 holdout。
7. 标注不写回原始数据集；holdout 信息不进入 Thinker。
8. 发布必须通过门禁且由人触发；自动循环和模型都不能自行发布；回滚不影响历史评测。
9. 自动循环受轮次、调用次数、token 预算三重约束；耗尽立即停机并写审计。
10. 运行中刷新不会把进行中的评测判死；重试同一迭代不产生重复评测或重复发布。
11. 前端能看到完整优化链路与各阶段状态，而不是只看到评测结果。
12. 执行前可读取成本预估；口径明确区分"Thinker 只读失败样本（多轮轮转覆盖、回归行优先、附全量失败分布摘要）"与"候选评测跑全量 dev"，并按真实 usage 或字符粗估标注 token 来源，不把粗估伪装成账单级数值。
13. Thinker 失败样本明细不重复：第 N 轮窗口相对第 N-1 轮前移 `max_thinker_rows`，多轮可覆盖全部失败样本；回归行始终优先进入明细并记录在 `reflection_json.regression_row_ids`。

---

## 十四、与行业方案的对应关系

- LangSmith / Langfuse：dataset、prompt registry、experiment tracking、observability。
- Braintrust：eval-driven development。
- MLflow / W&B：实验记录和版本血缘。
- DSPy / GEPA / TextGrad / OPRO：自动提示词优化策略。
- OpenTelemetry GenAI：trace 和调用链标准化。

差异在于：

> 本平台把优化闭环作为内置工作流，外部模型只负责推理；流程、工件、评测、门禁由平台负责，发布与回滚由人确认。

---

## 十五、最终原则

1. **闭环主控在平台内。**
2. **模型推理可外部化，默认走 `LLMConfig`，必要时走 `EndpointTarget`。**
3. **提示词与请求模板分离；平台自动抽取并生成注入版快照，被测接口存档不改。**
4. **候选评测必须与 baseline 同口径，且强制 `task_only`；口径不一致直接拒绝。**
5. **baseline 未就绪就等待，运行中刷新不判死。**
6. **dev 用于分析，validation 用于复核早停，holdout 只用于最终验收。**
7. **“想”的结果必须工件化，反思自动生成并进入下一轮。**
8. **平台负责判定，模型不能宣布成功；发布和回滚只能由人工触发。**
9. **成本必须有硬闸：轮次、调用次数、token 预算；耗尽即停，不靠模型自觉。**
10. **MCP 不是中心，只是未来可选接入层。**

最终目标不是“调用外部 Agent 的脚本”，而是：

> **数据集驱动、评测驱动、版本化、可审计、成本可控的提示词自优化平台。**
