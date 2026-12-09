# 平台内化式提示词自优化闭环设计规划

> 文档状态：设计定稿，待实施  
> 修订版本：v3（前提定稿版）  
> 适用范围：AI 评测平台的后续产品演进  
> 核心结论：**提示词自优化闭环应内化为本平台能力，而不是交给外部系统编排。大模型调用可以全部走外部模型服务，但“想、记、跑、判、发”的主控权必须留在平台内。**

> v3 修订摘要（覆盖 v2 冲突项）：
> - 提示词不再等同于完整 `request_body_template`；`PromptVersion.content` 是提示词正文，通过保留变量 `{{__prompt__}}` 注入请求模板。
> - Thinker 默认走现有 `LLMConfig`，只有非 OpenAI 协议服务才选 `EndpointTarget`。
> - 明确 Thinker 结构化输出协议：`diagnosis` / `hypothesis` / `annotation_candidates` / `prompt_patch`。
> - dev / validation / holdout 按样本量自动切分，holdout 对 Thinker 不可见。
> - 默认门禁参数定稿；自动发布默认关闭，需显式开启。
> - 产品目标是一次性交付完整能力，但内部实现仍按依赖顺序验证。

---

## 一、背景与目标

### 1.1 业务场景

外部系统（或平台用户）基于数据集和提示词运行 AI 应用后，需要持续迭代提示词：

1. 对运行结果进行标注：正确答案、判断依据、失败原因。
2. 根据失败样本和标注信息优化提示词。
3. 把新提示词更新到“被测接口”。
4. 基于克隆配置自动执行评测。
5. 拿到新结果后自动判断是否满足要求。
6. 不满足则继续下一轮，满足则发布。

这本质上是一个 **评测驱动的提示词自优化闭环**。

### 1.2 最终决策

经过讨论，最终设计取舍如下：

| 问题 | 结论 |
| --- | --- |
| 闭环主控放在哪里 | 放在本平台内部，作为一等产品能力 |
| 是否需要外部 Agent 编排 | 不需要；外部系统不再负责流程主控 |
| 大模型是否自研 | 不自研；所有模型推理都调用外部模型服务 |
| 外部模型怎么接 | 默认复用已有 `LLMConfig`；只有非 OpenAI 协议的外部 Agent 服务才选 `EndpointTarget` |
| 提示词是什么 | `PromptVersion.content` 是提示词正文；请求模板通过 `{{__prompt__}}` 引用它，二者分离 |
| 外部 Agent 是否完全排除 | 不作为必备角色；未来如需可作为一种可插拔 `Thinker` 策略 |
| MCP 是否是核心 | 不是；MCP 只可作为后续可选的外部接入层，不是 v1 设计中心 |
| 平台承担什么 | 想、记、跑、判、发、回滚、审计、版本化 |

一句话概括：

> **平台自己完成闭环；需要大模型时，选择平台内配置的外部模型服务（默认 `LLMConfig`，必要时 `EndpointTarget`）去调用。**

### 1.3 关键前置条件

以下任一条件不满足时，不要开始实现闭环：

1. **提示词可注入**：被测接口的请求模板必须包含保留变量 `{{__prompt__}}`，评测执行时由 `PromptVersion` 注入正文。提示词写死在被测服务内部时，平台无法真正优化它。
2. **同口径评测**：候选评测必须与 baseline 使用同一场景快照、同一 Judge 模型、同一 `row_ids`，且强制 `result_save_mode=task_only`。
3. **holdout 隔离**：失败分析和提示词改写只能读 dev baseline；holdout 只用于最终验收。
4. **预算可控**：Thinker 每轮的调用次数、样本数和上下文大小必须有上限。
5. **发布可回滚**：被测接口当前配置必须指向某个已发布的 `PromptVersion`，否则无法回滚。

### 1.4 四项前提定稿（v3）

#### 1.4.1 提示词注入协议

```json
{
  "system_prompt": "{{__prompt__}}",
  "question": "{{user_input}}"
}
```

- `PromptVersion.content` 保存提示词正文。
- 评测任务的 `prompt_injection` 指定要注入的 prompt version：

```json
{
  "prompt_injection": {
    "field": "__prompt__",
    "prompt_version_id": 123
  }
}
```

- 执行时把提示词正文写入运行时变量 `__prompt__`。
- `input_snapshot` 仍只保存数据集原始行，不包含注入后的提示词。
- 请求模板结构和变量定义不由 Thinker 改写。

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
    {
      "row_id": 12,
      "expected_answer": "...",
      "rationale": "..."
    }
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

- `prompt_patch.type` 只允许 `replace_text` / `full_rewrite`。
- `replace_text` 的 `old_text` 必须在当前 prompt 正文中唯一存在。
- `evidence_row_ids` 和 `annotation_candidates.row_id` 必须属于 dev 数据集。
- Thinker 不能直接发布、删除或修改生产资源。
- 解析失败最多重试 2 次，再失败则本轮终止。

#### 1.4.3 dev / validation / holdout 切分

| 样本量 | 切分 | 自动发布 |
| --- | --- | --- |
| >= 50 | dev 60% / validation 20% / holdout 20% | 可以，但默认仍人工确认发布 |
| 20 ~ 49 | dev 70% / holdout 30%，不做 validation | 不建议自动发布 |
| < 20 | 只做 dev，不做 holdout | 禁止自动发布 |

规则：

- 按 `dataset_row_id + campaign_id` 哈希切分，结果冻结。
- 有分片字段时优先分层切分。
- holdout 的失败明细和正确答案不进入 Thinker 上下文。
- 一个 campaign 最多运行 3 次 holdout 验收。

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
  "holdout_pass_rate_tolerance": 0.01,
  "max_latency_ratio": 1.2,
  "max_iterations": 5,
  "max_thinker_calls_per_iteration": 3,
  "max_thinker_rows": 30,
  "auto_publish": false
}
```

- 样本量低于 `min_sample_size` 时不允许自动发布。
- holdout 主要验证不回归，允许比 holdout baseline 低不超过 `holdout_pass_rate_tolerance`。
- `auto_publish=false` 表示自动完成分析、改写和验证，但发布默认需要人工确认。

---

## 二、当前平台基础与缺口

### 2.1 已具备能力

当前平台已经有实现闭环所需的一组基础能力：

- 数据集 CRUD、克隆、导入导出、行级编辑、指定行执行。
- 被测接口 CRUD、克隆、测试。
- 评测任务创建、草稿编辑、手动启动、取消、日志。
- 场景快照，历史任务不因场景变更而漂移。
- 报告总览、逐条明细、失败筛选、基线对比。
- 报告明细导出，且导出时优先使用执行时输入快照。
- `EvalRowResult.input_snapshot`：记录执行时的原始数据行，避免 `write_back` 或后续编辑污染报告口径。

### 2.2 主要缺口

要形成平台内自优化闭环，还缺：

1. 数据集和标注的版本化。
2. 提示词与被测接口配置的版本化。
3. 优化任务和迭代记录。
4. 平台内的失败分析、假设生成、提示词补丁生成能力。
5. 自动克隆接口草稿、自动创建评测、自动比较报告的编排引擎。
6. 明确的发布门禁和回滚机制。
7. 血缘、审计、幂等和权限控制。

---

## 三、核心设计原则

### 3.1 平台拥有闭环主控权

不要把平台退化成“数据集存储 + 评测执行器”。闭环状态、判断标准、版本血缘和发布决策都必须在平台内。

### 3.2 外部只提供推理能力

“大模型肯定是调外部的”，但外部模型服务只是工具。

平台内部可以这样使用模型：

- 失败分析模型
- 标注建议模型
- 提示词改写模型
- 反思总结模型
- 可选的外部优化 Agent

这些模型都通过平台内配置的 `Endpoint Target` 调用。

### 3.3 Endpoint Target 是统一外部端点抽象

复用当前“被测接口”的概念，但明确它的两种角色：

| 角色 | 说明 |
| --- | --- |
| `subject_endpoint` | 被测对象，即要优化提示词的目标应用接口 |
| `thinker_endpoint` | 优化过程中需要模型思考时调用的外部模型 / Agent 接口 |

两者都可以是外部 HTTP 服务，都通过：

- `endpoint_url`
- `authorization`
- `extra_headers`
- `request_body_template`
- `response_mapping`
- `verify_ssl`

来描述调用方式。

优化任务中只需要选择：

- 哪个 `subject_endpoint` 作为被测对象
- 哪个 `thinker_endpoint` 用于分析和生成

这样不需要再引入“外部编排系统”。

### 3.4 所有“想法”都要工件化

平台内部的“思考结果”不能只存在于模型对话里，必须沉淀为结构化工件：

- `DiagnosisReport`
- `Hypothesis`
- `AnnotationCandidate`
- `PromptPatch`
- `ReflectionNote`

这些工件都要能关联到：

- 数据来源
- 证据样本
- 生成的提示词版本
- 评测任务
- 报告
- 最终决策

### 3.5 原始数据不可被覆盖

标注不直接覆盖原始数据集行，而是作为独立版本化叠加层。

提示词草稿也不能直接改生产接口，必须先生成候选版本，通过门禁后再发布。

---

## 四、目标架构

```text
平台内 Optimization Engine
        |
        |-- Campaign Orchestrator
        |-- Failure Analyzer
        |-- Hypothesis Generator
        |-- Annotation Suggester
        |-- Prompt Patch Generator
        |-- Experiment Planner
        |-- Candidate Compiler
        |-- Run Controller
        |-- Gate Evaluator
        |-- Reflection Memory
        |-- Publisher / Rollback
        |
        |-- 调用 thinker_endpoint（外部大模型）
        |-- 调用 subject_endpoint（被测应用接口）
        |
        v
Dataset / Endpoint / Eval / Report / Version / Audit
```

### 4.1 主要模块职责

| 模块 | 职责 |
| --- | --- |
| `Campaign Orchestrator` | 驱动一次优化任务的状态机 |
| `Failure Analyzer` | 汇总失败样本、聚类失败模式、定位关键切片 |
| `Hypothesis Generator` | 基于失败模式生成结构化假设 |
| `Annotation Suggester` | 生成正确答案、判断依据、标注建议 |
| `Prompt Patch Generator` | 生成提示词局部修改，而不是整段自由重写 |
| `Experiment Planner` | 决定本轮使用哪些 `row_ids`、是否跑 holdout |
| `Candidate Compiler` | 把提示词补丁编译成 endpoint target draft |
| `Run Controller` | 克隆配置、创建草稿任务、启动评测、轮询状态 |
| `Gate Evaluator` | 根据报告判断是否达标 |
| `Reflection Memory` | 沉淀成功/失败经验，供下一轮使用 |
| `Publisher / Rollback` | 发布通过版本或回滚到旧版本 |

---

## 五、核心数据模型

> 本章描述目标态。阶段 0/1 只落地 `PromptVersion`、`OptimizationCampaign`、`OptimizationIteration`、`GatePolicy`；其他实体按第十二章的路线逐步补齐。

### 5.1 `DatasetVersion`

数据集版本快照。

建议字段：

- `id`
- `dataset_id`
- `version`
- `fingerprint`
- `row_count`
- `row_ids_snapshot`：参与该版本的数据行 ID 集合
- `created_by`
- `created_at`

作用：

- 保证评测可复现。
- 优化任务明确引用哪个数据集版本。
- 与已有的 `EvalRowResult.input_snapshot` 配合：版本表负责数据集级校验，行级快照负责执行时原值保真。

v1 不复制全量 `rows_snapshot`，避免数据库膨胀；只在运行前校验 `fingerprint` 和行 ID 集合。全量快照留到需要跨数据集迁移或长期归档时再做。

### 5.2 `DatasetRowAnnotation`

标注建议和正式标注。

建议字段：

- `id`
- `dataset_row_id`
- `dataset_version_id`
- `annotation_version`
- `expected_answer`
- `rationale`
- `status`：`candidate` / `confirmed` / `rejected`
- `source`：`human` / `model` / `import`
- `source_endpoint_id`
- `confidence`
- `created_by`
- `created_at`

原则：

- 不直接覆盖原始数据集行。
- 模型生成的是 `candidate`。
- 人工确认或门禁通过后成为 `confirmed`。

### 5.2.1 `AnnotationVersion`

当一批标注被确认后形成一个版本：

- `id`
- `dataset_version_id`
- `version`
- `annotation_ids`
- `note`
- `created_by`
- `created_at`

`OptimizationIteration` 引用的是 `annotation_version`，而不是单条标注。

> 当前平台没有登录和用户体系，所有 `created_by` 字段在 v1 可为空；待权限体系完成后再接入。

### 5.3 `PromptVersion`

提示词版本。

**v3 定义**：`content` 是提示词正文，不包含请求模板结构。被测接口的 `request_body_template` 通过保留变量 `{{__prompt__}}` 引用它。

建议字段：

- `id`
- `name`
- `version`
- `content`
- `parent_version_id`
- `status`：`draft` / `candidate` / `published` / `archived`
- `change_summary`
- `source_iteration_id`
- `created_by`
- `created_at`

> 结构化提示词段落不纳入 v3 范围。提示词仍然是整段正文，但通过 `{{__prompt__}}` 与请求模板解耦，避免 Thinker 改坏 JSON 结构或接口变量。

### 5.4 `EndpointTargetVersion`

被测接口配置版本。

建议字段：

- `id`
- `endpoint_target_id`
- `config_snapshot`
- `prompt_version_id`
- `status`
- `change_summary`
- `created_by`
- `created_at`

当前 `EndpointTarget` 可以继续作为“当前配置”的主记录；版本表负责保存历史快照。

### 5.5 `OptimizationCampaign`

一次完整优化任务。

建议字段：

- `id`
- `name`
- `description`
- `status`
- `subject_endpoint_id`
- `thinker_llm_config_id`：Thinker 默认使用的外部 LLM 配置
- `thinker_endpoint_id`：可选；Thinker 是非 OpenAI 协议的外部 Agent 服务时使用
- `dev_baseline_eval_id`：dev 数据集 baseline，用于失败分析
- `holdout_baseline_eval_id`：holdout 数据集 baseline，仅用于最终验收
- `dev_dataset_version_id`
- `holdout_dataset_version_id`
- `initial_prompt_version_id`
- `gate_policy_id`
- `max_iterations`
- `current_iteration`
- `created_by`
- `created_at`

### 5.6 `OptimizationIteration`

每一轮迭代。

建议字段：

- `id`
- `campaign_id`
- `iteration_no`
- `diagnosis_report_id`
- `hypothesis_id`
- `annotation_version`
- `prompt_patch_id`
- `candidate_prompt_version_id`
- `eval_task_id`
- `report_summary_snapshot`
- `decision`：`accept` / `reject` / `rollback` / `publish`
- `decision_reason`
- `created_at`

### 5.7 `Hypothesis`

结构化假设。

建议字段：

- `id`
- `campaign_id`
- `iteration_id`
- `failure_pattern`
- `root_cause`
- `evidence_row_ids`
- `expected_effect`
- `risk`
- `status`

### 5.8 `PromptPatch`

提示词补丁。

建议字段：

- `id`
- `hypothesis_id`
- `base_prompt_version_id`
- `patch_type`：`replace_text` / `full_rewrite`
- `old_text`：`replace_text` 时必填
- `new_text`：`replace_text` 时必填
- `full_candidate_prompt`：两种补丁都必填，便于生成候选版本
- `rationale`
- `status`

v1 不做 `target_section`：当前提示词没有可可靠解析的语义段落。补丁生成后必须校验 `old_text` 在 base prompt 中唯一存在，或者明确选择 `full_rewrite`。

### 5.9 `GatePolicy`

发布门禁。

建议字段：

- `id`
- `name`
- `min_pass_rate`
- `max_error_rate`
- `min_sample_size`：样本太少时不做发布判断
- `min_pass_rate_delta`：相对 baseline 的最小提升幅度，避免 LLM Judge 随机波动
- `core_metric_names`：核心指标名列表，自定义指标按实际名称填写
- `max_core_metric_regression`
- `slice_field`：分片字段名，如 `demandType`
- `max_slice_regression`
- `require_holdout_pass`
- `max_latency_ms`
- `max_cost`：v1 不采集 token 成本，字段保留但可为空

### 5.9.1 `DiagnosisReport` / `ReflectionNote`

v1 先作为 `OptimizationIteration` 内的 JSON 字段保存（如 `diagnosis_json`、`reflection_json`），不单独建表。等需要跨迭代检索和统计时再拆表。

### 5.10 `AuditLog`

审计日志。

建议字段：

- `id`
- `actor_type`：`user` / `system` / `model`
- `actor_id`
- `action`
- `resource_type`
- `resource_id`
- `input_digest`
- `result_ref`
- `idempotency_key`
- `created_at`

---

## 六、状态机设计

### 6.1 Campaign 状态

```text
CREATED
  -> ANALYZING
  -> PROPOSING
  -> COMPILING
  -> EVALUATING
  -> GATE_CHECKING
  -> ACCEPTED
  -> PUBLISHED
```

失败或拒绝分支：

```text
ANALYZING / PROPOSING / EVALUATING / GATE_CHECKING
  -> REJECTED
  -> NEXT_ITERATION
```

发布后发现问题：

```text
PUBLISHED -> ROLLED_BACK
```

### 6.2 Iteration 状态

```text
PENDING
  -> ANALYZED
  -> PATCH_READY
  -> EVAL_RUNNING
  -> EVAL_COMPLETED
  -> GATE_PASSED / GATE_FAILED
  -> APPLIED / DISCARDED
```

### 6.3 并发与异步处理

- 一个 campaign 同一时间只允许一个 `EVAL_RUNNING` 的 iteration。
- 评测是后台任务，v1 不做事件回调：页面查询或用户点击“刷新判定”时读取 `eval_task.status` 并推进到 `GATE_CHECKING`。
- 评测 `failed` / `cancelled` 直接进入 `DISCARDED`，并记录原因。
- `POST .../iterations/{id}/decide` 按 iteration id 幂等：已判定的迭代重复调用返回原结果，不重复发布或创建任务。

---

## 七、闭环执行流程

### 步骤 1：创建优化任务

用户选择：

- dev baseline 与 holdout baseline 评测报告
- 被测接口 `subject_endpoint`，且必须支持提示词注入
- Thinker：默认选择 `thinker_llm_config_id`；必要时选择 `thinker_endpoint_id`
- dev 数据集版本
- holdout 数据集版本
- 初始提示词版本
- 门禁策略
- 最大迭代次数

### 步骤 2：失败分析

平台执行：

1. 只读取 `dev_baseline_eval_id` 对应的报告总览和逐条明细。
2. 找出失败样本和异常样本。
3. 按指标、字段、场景切片聚类。
4. 生成 `DiagnosisReport`。

**绝不读取 holdout baseline 的失败明细**，避免 holdout 信息进入提示词改写。

如需大模型辅助分析，优先调用 `thinker_llm_config_id`；只有明确配置了 `thinker_endpoint_id` 时才走 Endpoint Target。

### 步骤 3：生成假设

平台生成 `Hypothesis`：

- 失败模式
- 可能根因
- 证据样本 ID
- 预期改善
- 风险说明

假设必须关联证据，不允许只有自然语言结论。

### 步骤 4：生成标注建议

针对失败样本生成：

- `expected_answer`
- `rationale`
- 是否纳入 dev 标注集
- 置信度

模型生成的是 `AnnotationCandidate`，人工确认后才成为正式标注。holdout 样本不得进入生成标注的上下文；holdout 的正确答案必须事先固化。

### 步骤 5：生成提示词补丁

平台生成 `PromptPatch`，v1 只支持两种补丁：

- `replace_text`：在 base prompt 中定位唯一 `old_text`，替换为 `new_text`
- `full_rewrite`：生成完整候选 prompt，用于规则变动较大或文本定位失败时

`target_section` 语义补丁留到提示词结构化槽位完成后再做。生成后必须校验：
- `old_text` 在 base prompt 中唯一存在；或
- 明确声明 `full_rewrite`。

### 步骤 6：编译候选被测接口

平台自动：

1. 克隆 `subject_endpoint`。
2. 校验请求模板包含 `{{__prompt__}}`；没有注入点则终止本轮，不创建评测。
3. 候选 `PromptVersion.content` 由评测任务的 `prompt_injection` 引用，不改写请求模板结构。
4. 生成 `EndpointTargetVersion`。
5. 校验请求模板、变量、响应映射是否完整。

### 步骤 7：执行评测

平台自动：

1. 复制 dev baseline 评测配置中的 `scenario_snapshot`、`llm_config_id`、`row_ids`。
2. 替换数据集版本、被测接口版本和 `prompt_injection`。
3. 强制 `result_save_mode=task_only`，禁止候选评测回写数据集。
4. 创建 `pending` 评测任务。
5. 启动任务。
6. 页面查询或手动刷新时读取状态；完成后再进入门禁。

holdout 评测只在最终验收阶段使用，不参与迭代中的失败分析。

同口径要求：如果 baseline 的 `scenario_snapshot` 为空，必须先补齐或重跑 baseline，否则不允许创建候选评测。

### 步骤 8：报告比较与门禁

平台自动比较：

- 样本通过率
- 失败数
- 错误率
- 指标均分
- 指标通过率
- 关键分片
- 耗时
- 成本（如果能采集）

按 `GatePolicy` 判断：

- 通过：进入发布流程
- 不通过：写入反思记忆，进入下一轮

### 步骤 9：发布或回滚

通过后：

- 候选提示词版本变为 `published`
- `EndpointTargetVersion` 变为生产引用
- 被测接口当前 `prompt_version_id` 指向该版本
- 请求模板不变，仍通过 `{{__prompt__}}` 取当前提示词正文
- 旧版本保留为 `published` 历史版本，供回滚
- 记录发布原因和关联报告

失败后：

- 候选版本保留为 `candidate` / `rejected`
- 不自动发布
- 继续下一轮或人工介入

回滚：

- 不改变历史评测任务（它们已有冻结的 `target_config` 和 prompt 内容）
- 只切换被测接口当前指向的 `PromptVersion`

---

## 八、Endpoint Target 与模型选择

### 8.1 不需要外部编排系统

平台自己驱动闭环，外部只提供推理能力。支持两种 Thinker 接入方式：

| 方式 | 适用场景 | 优点 |
| --- | --- | --- |
| `thinker_llm_config_id`（默认） | OpenAI 兼容模型 API | 复用现有鉴权、模型名、重试和调用封装，接入成本最低 |
| `thinker_endpoint_id`（可选） | 自建 Agent 服务、非 OpenAI 协议服务 | 复用 Endpoint Target 的请求模板和响应映射能力 |

> 用户口径“需要大模型就在被测接口中选择”仍然成立：在平台配置里选择对应模型/端点即可；区别是默认走已有的 `LLMConfig`，而不是强迫所有模型调用都伪装成被测接口。

### 8.2 Campaign 中的角色字段

`OptimizationCampaign` 至少保存：

```text
subject_endpoint_id     # 被测接口，提示词优化对象
thinker_llm_config_id   # Thinker 默认模型（OpenAI 兼容）
thinker_endpoint_id     # 可选：非 OpenAI 协议的 Thinker Agent 端点
eval_llm_config_id      # 评测 Judge LLM，可继续沿用
```

说明：

- `subject_endpoint` 是被优化对象，必须支持提示词注入。
- `thinker_llm_config_id` 与 `thinker_endpoint_id` 至少填一个；同时填写时以 `thinker_endpoint_id` 为准。
- `eval_llm_config_id` 是评测裁判模型，继续沿用现有 LLM Config。
- 三类模型可以相同，但建议分开配置，避免“生成者”和“裁判”相互干扰。

未来如需统一，也可以把 Judge 也迁移到 Endpoint Target 抽象上，但这不是 v1 必需。

### 8.3 Thinker 调用建议

Thinker 的请求上下文建议包含：

```json
{
  "task": "analyze_failures | propose_prompt_patch | suggest_annotation | reflect",
  "campaign_id": 1,
  "iteration_id": 2,
  "context": {
    "dev_baseline_report_summary": {},
    "failed_rows": [],
    "current_prompt": "",
    "metric_definitions": [],
    "historical_attempts": [],
    "budget": {
      "max_rows": 30,
      "max_context_chars": 60000
    }
  }
}
```

不得包含 holdout baseline 的失败明细。

返回体应被平台解析为结构化工件，而不是直接落库为自由文本。

### 8.4 安全要求

- Endpoint URL 需要白名单或 SSRF 防护。
- Authorization 在响应中脱敏。
- Thinker 返回内容必须做结构校验。
- 不允许 Thinker 返回任意代码执行。
- 自定义解析器仅允许白名单使用，且不能由 Thinker 输出动态选择解析器。
- 每轮 Thinker 调用次数和样本数必须受预算上限约束。

---

## 九、门禁设计

发布门禁不能由模型自己判断，必须由平台按规则执行。

### 9.1 建议指标

- `pass_rate >= threshold`
- `error_rate <= threshold`
- `sample_count >= min_sample_size`
- `pass_rate - baseline_pass_rate >= min_pass_rate_delta`
- `core_metric_names` 中每个指标均分下降不超过 `max_core_metric_regression`
- `slice_field` 指定的每个关键分片下降不超过 `max_slice_regression`
- holdout 集必须通过
- 延迟不得高于阈值
- 成本字段保留，但 v1 不采集 token/费用，不参与判定

### 9.2 数据切分规则

| 样本量 | 切分 | 自动发布 |
| --- | --- | --- |
| >= 50 | dev 60% / validation 20% / holdout 20% | 可以，但默认仍人工确认发布 |
| 20 ~ 49 | dev 70% / holdout 30%，不做 validation | 不建议自动发布 |
| < 20 | 只做 dev，不做 holdout | 禁止自动发布 |

规则：

- 按 `dataset_row_id + campaign_id` 哈希切分，结果冻结在 campaign 中。
- 有分片字段时优先分层切分。
- holdout 的失败明细和正确答案不进入 Thinker 上下文。
- 一个 campaign 最多运行 3 次 holdout 验收。

### 9.3 Baseline 隔离规则

- dev baseline：用于失败分析、假设生成、标注建议。
- validation baseline：用于候选排序和早停。
- holdout baseline：只在最终验收时读取汇总结果，不进入 Thinker 上下文。
- 标注建议不得把 holdout 样本标记为“可纳入”。
- 候选评测的 dev、validation、holdout 三轮必须分别记录，不能混用报告。

### 9.4 默认门禁配置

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
  "holdout_pass_rate_tolerance": 0.01,
  "max_latency_ratio": 1.2,
  "max_iterations": 5,
  "max_thinker_calls_per_iteration": 3,
  "max_thinker_rows": 30,
  "auto_publish": false
}
```

- 样本量低于 `min_sample_size` 时不允许自动发布。
- holdout 主要验证不回归，允许比 holdout baseline 低不超过 `holdout_pass_rate_tolerance`。
- `auto_publish=false` 表示自动完成分析、改写和验证，但发布默认需要人工确认。

---

## 十、对外接口定位

### 10.1 v1 不做 MCP 主控

本阶段不把 MCP 作为核心设计。

平台优先提供内部 REST API，服务于前端页面和内部编排引擎。

建议接口：

```text
POST /api/optimization/campaigns
GET  /api/optimization/campaigns
GET  /api/optimization/campaigns/{id}

POST /api/optimization/campaigns/{id}/iterate
GET  /api/optimization/campaigns/{id}/iterations/{iteration_id}
POST /api/optimization/campaigns/{id}/iterations/{iteration_id}/refresh
POST /api/optimization/campaigns/{id}/iterations/{iteration_id}/decide

POST /api/optimization/campaigns/{id}/annotations/confirm
POST /api/optimization/campaigns/{id}/prompt-patches/accept
POST /api/optimization/campaigns/{id}/publish
POST /api/optimization/campaigns/{id}/rollback
```

### 10.2 后续可选 MCP

如果未来需要外部工具接入，再提供高层 MCP 工具：

- `get_optimization_context`
- `submit_diagnosis`
- `submit_prompt_patch`
- `submit_annotation_candidate`
- `get_iteration_result`

但不暴露裸 CRUD，更不允许外部工具直接发布生产提示词。

---

## 十一、前端产品形态

建议新增模块：

### 11.1 优化任务列表

展示：

- 任务名称
- baseline 报告
- 当前轮次
- 状态
- 最佳提示词版本
- 最近一次门禁结果

### 11.2 优化任务详情

展示：

- 原始提示词
- 当前候选提示词
- diff 对比
- 失败分析
- 假设列表
- 标注建议
- 每轮评测结果
- 门禁判定
- 发布/回滚记录

### 11.3 标注工作台

展示：

- 输入
- 模型输出
- 期望答案
- 判断依据
- Agent 建议
- 人工确认状态

### 11.4 提示词版本管理

展示：

- 版本列表
- 版本 diff
- 发布状态
- 关联报告
- 回滚入口

---

## 十二、实施路线

产品目标是一次性交付完整闭环能力；以下问题已按 v3 定稿，不再作为实施前提阻塞：

- 提示词注入协议：`{{__prompt__}}`
- Thinker 结构化输出协议
- dev / validation / holdout 切分规则
- 默认门禁参数

下面的“阶段”仅表示内部实现依赖和验证顺序，不代表分多次产品交付。

### 阶段 0：最小版本化底座

目标：让一次提示词变更和一次评测可追溯。

内容：

- `PromptVersion`：提示词正文版本，通过 `{{__prompt__}}` 注入请求模板
- `OptimizationCampaign`
- `OptimizationIteration`：把 `diagnosis_json`、`hypothesis_json`、`prompt_patch_json` 先内嵌为 JSON 字段
- `GatePolicy`
- 复用现有 `input_snapshot` 和 `scenario_snapshot`，不重复造全量快照
- 暂不建 `DatasetVersion`、`AnnotationVersion`、`AuditLog`、`ReflectionMemory` 独立表

### 阶段 1：单轮闭环跑通

目标：人工提交候选提示词，平台完成克隆、评测、比较、判定。

内容：

- 创建优化任务，选择 dev baseline / holdout baseline、被测接口、初始提示词、门禁
- 手工填写假设和 `PromptPatch` JSON（先 `replace_text` / `full_rewrite`）
- 平台克隆被测接口并生成候选版本
- 同口径复制 baseline 配置创建评测，强制 `task_only`
- 手动刷新状态并对 iteration 做幂等判定
- 前端优化任务列表和详情页

### 阶段 2：内置 Thinker v1

目标：平台自己完成“想”的第一步。

内容：

- `FailureAnalyzer`
- `HypothesisGenerator`
- `AnnotationSuggester`
- `PromptPatchGenerator`
- 默认通过 `thinker_llm_config_id` 调用外部模型，可选 `thinker_endpoint_id`
- 输出结构化工件，沿用阶段 1 的 `*_json` 字段

### 阶段 3：自动多轮闭环

目标：平台自动跑多轮。

内容：

- 自动克隆被测接口草稿
- 自动创建评测任务
- 自动刷新状态并进入门禁
- 自动比较 dev baseline
- holdout 最终验收
- 自动进入下一轮或发布
- 自动发布时仍保留人工确认开关

### 阶段 4：完整工件化与策略选择

目标：从 JSON 字段升级为独立实体，并积累优化经验。

内容：

- `DatasetVersion`、`AnnotationVersion`、`AuditLog`
- `DiagnosisReport`、`ReflectionNote` 独立表
- 策略效果统计
- 不同失败模式匹配不同提示词改写策略
- 成本与收益分析

---

## 十三、验收标准

一个完整闭环能力至少应满足：

1. 被测接口显式支持提示词注入；没有注入点时平台终止本轮而不是静默跑空。
2. 任意一次提示词变更都能追溯到 hypothesis 和证据样本。
3. 任意一次评测都能追溯到接口版本、提示词版本和冻结的场景快照。
4. 候选评测与 baseline 同口径：`scenario_snapshot`、`llm_config_id`、`row_ids` 一致，且强制 `task_only`。
5. 标注不会被直接写进原始数据集。
6. 发布必须通过门禁，且门禁不可被 Thinker 绕过。
7. 已发布版本可以回滚，历史评测不受回滚影响。
8. dev baseline 用于分析，holdout baseline 只在最终验收读取。
9. 所有模型调用都来自平台配置的外部 `LLMConfig` 或 `EndpointTarget`。
10. 所有 Thinker 调用受样本数和上下文长度预算约束。
11. 重试同一轮迭代不会产生重复评测或重复发布。
12. 前端能看到完整优化链路，而不是只看到评测结果。

---

## 十四、与行业方案的对应关系

该设计对齐业界常见做法：

- LangSmith / Langfuse：dataset、prompt registry、experiment tracking、observability。
- Braintrust：eval-driven development。
- MLflow / W&B：实验记录和版本血缘。
- DSPy / GEPA / TextGrad / OPRO：自动提示词优化策略。
- OpenTelemetry GenAI：trace 和调用链标准化。

差异在于：

> 本设计把优化闭环作为平台内置工作流，而不是让外部框架成为主控。外部模型只负责推理，平台负责流程、工件、评测、门禁和发布。

---

## 十五、最终原则

1. **闭环主控在平台内。**
2. **模型推理可以全部外部化，默认走 `LLMConfig`，必要时走 `EndpointTarget`。**
3. **提示词必须通过 `{{__prompt__}}` 注入；不可注入的接口不进入优化闭环。**
4. **提示词正文与请求模板分离，补丁只作用在提示词正文上。**
5. **候选评测必须与 baseline 同口径，且强制 `task_only`。**
6. **dev baseline 用于分析，holdout baseline 只用于最终验收。**
7. **“想”的结果必须工件化，哪怕 v1 先以 JSON 字段承载。**
8. **平台负责判定，模型不能自己宣布成功。**
9. **发布和回滚是平台能力，不是 Agent 自由操作。**
10. **MCP 不是中心，只是未来可选接入层。**

最终目标不是做一个“调用外部 Agent 的脚本”，而是把本平台演进为：

> **数据集驱动、评测驱动、版本化、可审计的提示词自优化平台。**
