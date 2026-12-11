# 提示词自优化闭环使用指南

> 适用范围：平台内闭环版本，无 MCP 层。  
> 对应设计：[prompt-optimization-loop-design.md](prompt-optimization-loop-design.md) v3；实现已扩展自动多轮、三层门禁与预算硬闸，本指南以当前实现为准。  
> 核心原则：**外部模型只负责推理，平台负责想、记、跑、判、发、回滚；发布和回滚永远留人工。**

---

## 一、这套闭环解决什么问题

用户现在的工作方式是：

```text
数据集 + 提示词 → 跑评测 → 看失败明细 → 人工/AI 标注正确答案和判断依据
→ 改提示词 → 再跑评测 → 确认是否达标 → 发布或继续迭代
```

平台内闭环把这件事产品化：

1. 用 baseline 报告记录“旧提示词”的效果。
2. 从 dev baseline 的失败明细中提取标注建议。
3. 由 Thinker 生成结构化的失败分析、假设和提示词补丁，并给出标注建议供人工确认。
4. 平台自动创建候选提示词版本。
5. 平台复制 baseline 的评测口径，自动跑新评测。
6. 平台按三层门禁判断新版本是否达标：`dev → validation → holdout`。
7. 开启自动循环后，分析、改写、复测、判定、失败后进下一轮全部自动；门禁通过立即停下，**等待人工发布**。
8. 发布后仍可回滚到旧版本，回滚也只由人工触发。

一句话：

> 不是把平台接到外部 Agent 上让它自己改，而是平台自己驱动闭环，外部模型只作为 Thinker 提供推理结果；预算耗尽或轮次用尽会自动停机，不会无限烧 token。

---

## 二、概念对照表

| 概念 | 大白话 | 类比 | 在平台里的对象 |
|---|---|---|---|
| 数据集 | 一批测试题 | 题库 | `Dataset` / `DatasetRow` |
| 提示词 | 告诉模型怎么回答的说明 | 答题说明书 | `PromptVersion.content` |
| 请求模板 | 调被测接口的固定 JSON 结构 | 信封格式 | `EndpointTarget.request_body_template` |
| `{{__prompt__}}` | 请求模板里留给提示词的插槽 | 信封里的说明书夹层 | 运行时变量 `__prompt__` |
| baseline | 旧提示词跑出来的结果 | 旧学生成绩单 | `EvalTask` / `EvalRowResult` |
| dev | 用来分析失败、改提示词的题 | 练习卷 | dev baseline 的 `row_ids` |
| validation | 候选复核用的题，决定是否值得继续 | 模拟考 | validation baseline 的 `row_ids` |
| holdout | 最后验收用的密封题 | 期末考卷 | holdout baseline 的 `row_ids` |
| 标注 | 告诉系统这题正确答案是什么、为什么 | 批卷备注 | `annotation_candidates_json` / `confirmed_annotations_json` |
| Thinker | 帮你分析错题、改说明书的助教 | 助教 | `LLMConfig` 或 `EndpointTarget` |
| 候选提示词 | 新版说明书草稿，还没上线 | 草稿 | `PromptVersion.status=candidate` |
| 候选评测 | 用新提示词按同一口径重考 | 模拟考 | 新 `EvalTask` |
| 门禁 | 平台判断新版是否达标的规则 | 分数线 | `GatePolicy` |
| 反思 | 失败轮次留的经验，下一轮 Thinker 直接读 | 错题本摘要 | `OptimizationIteration.reflection_json` |
| 自动循环 | 平台自己一轮轮跑，直到达标或停机 | 自动刷题机 | `POST .../auto-loop/start` |
| token 预算 | Thinker 调用的总额度，用完即停 | 电费充值卡 | `thinker_token_budget` |
| 发布 | 正式把新版说明书换上去 | 换正式说明书 | `EndpointTarget.current_prompt_version_id` |
| 回滚 | 发现新版不好，换回旧说明书 | 撤销上线 | `POST .../rollback` |
| `task_only` | 只记录评测结果，不改题库 | 只批改，不改卷子 | `EvalTask.result_save_mode` |

---

## 三、前置条件

开始之前需要准备：

### 3.1 被测接口：平台自动适配，不用你改模板

**不再要求**请求模板手工写好 `{{__prompt__}}`，也不要求你把提示词从模板里搬出来。创建优化任务时平台会自动识别：

- 优先看 `messages[].role=system` 的 `content`；
- 其次看顶层 `system_prompt` / `system` / `prompt` / `instruction` 字段；
- 如果模板已经有 `{{__prompt__}}`，直接复用，不重复抽取。

识别成功后，平台把抽出来的正文存成 `PromptVersion`，并在 **campaign 内部的配置快照**里把该字段替换成 `{{__prompt__}}`。后续 baseline 和所有候选评测都用这份快照，`subject_config_snapshot` 与原接口无关。

重要性质：

- **被测接口存档一行不改**，你原有的普通评测流程零影响；
- 历史评测任务冻结了旧 `target_config`，也不受影响；
- `PromptVersion.content` 只存提示词正文，`input_snapshot` 不保存注入后的提示词，保证原始数据行保真；
- 如果你想继续使用旧接口跑普通评测，什么都不用动。

识别不出来时（例如模板只有 `{{user_input}}`，或识别字段里混了别的业务变量占位符），平台会明确报错，不会瞎猜。这时二选一：

1. 在表单里填 `prompt_field_path` 指定字段路径，例如 `messages.0.content`；
2. 直接填写初始提示词正文，不走自动抽取。

可以先调用预览接口确认识别结果，不写库：

```text
POST /api/optimization/prompt-preview
{ "subject_endpoint_id": 12, "dev_baseline_eval_id": 34, "prompt_field_path": null }
```

返回 `prompt_text`、`field_path`、`source`、`injected_request_body_template`、`already_injected`。前端创建表单选完接口和 baseline 后会自动请求这个接口并展示识别结果。

### 3.2 至少准备一个 dev baseline

手动模式要求：

- 评测类型是“接口实时评测”；
- 状态是 `completed`；
- 有 `scenario_snapshot`；
- 有逐条失败明细；
- **提示词口径必须与 campaign 初始提示词一致**：baseline 要么带 `prompt_injection` 并指向同一版本，要么能从冻结的 `target_config` 里抽取出同样的正文。不一致直接 422 拒绝，提示“口径错配”，不会拿苹果比橘子。

dev baseline 用于：

- 失败分析；
- Thinker 上下文；
- 标注建议；
- 候选评测对比。

也可以不手动准备：创建任务时选择“自动切分数据集并创建 baseline”，平台会按 `dataset_row_id + split_seed` 哈希切分，并自动创建 dev / validation / holdout baseline 评测任务。自动切分模式下不需要选历史评测任务。

切分规则：

| 样本量 | 切分 |
|---|---|
| >= 50 | dev 60% / validation 20% / holdout 20% |
| 20 ~ 49 | dev 70% / holdout 30%，不做 validation |
| < 20 | 只做 dev，不做 holdout |

切分结果会冻结到 campaign 的 `split_snapshot`。自动切分产生的 validation / holdout baseline 也会异步启动评测；自动循环启动前会等待 baseline 跑完，避免空口径判定。

### 3.3 建议准备一个 holdout baseline

要求：

- 与 dev baseline 使用不同数据行；
- 同样是已完成的接口实时评测；
- 提示词口径同样要与初始提示词对齐。

holdout 只用于最终验收，不进入 Thinker 上下文。平台不会把 holdout 的失败明细、正确答案或判断依据交给 Thinker。

注意 `GatePolicy.require_holdout_pass` 默认是 `false`：配了 holdout baseline 就会强制验收，不配则跳过这一关。想要最终验收务必配置。

### 3.4 配置 Thinker 与预算

Thinker 默认走平台配置的外部 `LLMConfig`。只有非 OpenAI 协议的外部 Agent 服务，才选择 `thinker_endpoint_id`。两类至少填一个；同时填写时以 `thinker_endpoint_id` 为准。

预算相关：

- `thinker_token_budget`：Thinker 调用总 token 上限，默认 200000，范围 1000 ~ 5000000；
- 调用次数上限 = `max_iterations × max_thinker_calls_per_iteration`（默认 5 × 3 = 15 次）；
- 每次调用前先预留输入 + 输出 token，超预算立即拒绝并停机，**不重试、不发起付费请求**；实际 usage 累计到 campaign；
- 预算耗尽时 campaign 置为 `BUDGET_EXHAUSTED`，写审计日志，后台循环停机。

### 3.5 执行前成本预估

任务详情页「任务概览」有**预计消耗**面板，创建完任务就能看到，不需要先跑起来。也可以直接调：

```text
GET /api/optimization/campaigns/{id}/cost-estimate
```

只读，不启动任何评测或模型调用。返回的是**剩余轮次下的最坏上界**：

| 维度 | 口径 |
|---|---|
| 样本数 | dev / validation / holdout 各多少条，从冻结的 `split_snapshot` 取 |
| 每轮接口调用 | dev 全量 + validation 全量 + holdout 全量（正常路径）；最坏值含各阶段最多 3 次重建 |
| 剩余轮次 | `max_iterations - 已用轮次` |
| 最坏总调用 | 每轮最坏调用 × 剩余轮次 |
| token 上界 | 接口侧调用量 × 单次 token + Thinker 剩余预算 |
| 预计耗时 | 最坏总调用 × baseline 实测平均延迟（串行逐条） |
| 已发生 | 已跑轮数、已落库评测行数、Thinker 实际 token/调用数 |

**两个容易混淆的口径，务必看清：**

1. **Thinker 只读失败样本**（`is_pass=0` 或出错的行）。明细最多 `max_thinker_rows` 条（默认 30），但不是固定同一批：明细按轮次轮转（每轮窗口前移，多轮逐步覆盖全部失败样本），上一轮候选评测引入的回归行（baseline 通过、候选失败）优先排在最前；同时始终附带一份基于全量失败行的分布摘要（失败总数、分片通过率、失败行指标均值、错误类型 top），Thinker 即使只见明细子集也知道整体失败结构。这是"调优依据"。
2. **候选评测跑全量 dev 行**，不是失败子集。因为门禁要算整体通过率 delta，并检测"修好失败行、弄坏原本通过行"的回归。这是"效果验证"，也是成本大头。

所以别按"只跑失败样本"估算成本。以 600 条 dev、5 轮为例：Thinker 每轮最多看 30 条失败明细（轮转覆盖），但候选评测最坏要跑 3,000 次接口调用。

**token 数字怎么来的**：平台会从已完成 baseline 的 `endpoint_trace` 采样。被测接口若返回 `usage`（OpenAI / Anthropic 字段均兼容），按真实值算，面板标「接口实际 usage」；没返回就按请求体/响应字符数 ÷ 4 粗估，标「按字符粗估」，并明确提示非账单级数值。平台没有模型单价表，**不能换算金额**，调用次数和 token 量只作为成本上界。

另外注意：**被测接口调用不受 `thinker_token_budget` 约束**，那个硬闸只管 Thinker。接口侧消耗靠剩余轮次上限间接约束，通常远大于 Thinker 的 20 万 token。

---

## 四、完整玩法流程

### 4.1 创建优化任务

进入左侧菜单：

```text
实验流程 → 提示词优化 → 创建优化任务
```

填写：

| 字段 | 说明 |
|---|---|
| 任务名称 | 例如“客服回答提示词优化” |
| 被测接口 | 不必改模板，平台自动识别提示词；识别失败时用字段路径兜底 |
| Baseline 来源 | 手动选择已有报告，或自动切分数据集并创建 baseline |
| Dev baseline 报告 | 手动模式必填，用于失败分析和标注建议，需通过口径校验 |
| Holdout baseline 报告 | 手动模式可选，建议配置 |
| 数据集 / 场景 / Baseline Judge LLM | 自动切分模式必填 |
| 分层字段 / 切分种子 / 自动启动 baseline | 自动切分模式可选 |
| Thinker LLM 配置 | 默认模型 |
| Thinker Endpoint | 可选，覆盖 LLM 配置 |
| 门禁策略 | 可不选，使用默认策略 |
| 最大迭代次数 | 默认 5，与 token 预算共同限制总轮数 |
| Thinker token 预算 | 默认 200000，耗尽自动停机 |
| 提示词字段路径 | 可选，自动识别失败时指定，如 `messages.0.content` |
| 初始提示词名称 | 可选，留空自动生成 |
| 初始提示词正文 | 可选；留空则由平台从接口模板或 baseline 抽取，也可手动覆盖识别结果 |

创建时平台会做四件事：

1. 解析初始提示词：显式版本 > 显式正文 > baseline 已注入版本 > 从模板抽取；
2. 存成 `PromptVersion` 并置为 `published`，作为回滚起点；
3. 生成注入版配置写入 `campaign.subject_config_snapshot`，被测接口存档不改；
4. 让被测接口当前指向这个版本，并写入审计日志（含抽取来源）。

### 4.2 执行 Thinker 迭代（手动单轮）

在任务详情页点：

```text
执行 Thinker 迭代
```

平台自动执行：

1. 只读 dev baseline 的失败样本：明细按轮次轮转（每轮窗口前移，多轮覆盖全部失败样本），上一轮候选评测引入的回归行（baseline 通过、候选失败）优先排在最前，另附全量失败分布摘要（总数、分片通过率、指标均值、错误类型）；
2. 读取历史迭代的 `confirmed_annotations_json` 和 `reflection_json`（反思含失败门禁项与回归行 ID，零额外模型调用）；
3. 生成结构化输出：`diagnosis`、`hypothesis`、`annotation_candidates`、`prompt_patch`；
4. 校验输出：证据行必须属于 dev；`prompt_patch.type` 只能是 `replace_text` 或 `full_rewrite`；`replace_text.old_text` 必须在当前提示词中唯一存在；
5. 生成候选 `PromptVersion`；
6. 复制 baseline 的 `scenario_snapshot`、`llm_config_id`、`row_ids`；
7. 使用 campaign 冻结的注入版配置快照创建候选 `EvalTask`，强制 `task_only`；
8. 启动评测。

注意：

- `accept` 只推进 `campaign.current_prompt_version_id`，被测接口的 `current_prompt_version_id` **只在发布时推进**；
- 存在“已 accept 但未发布”的迭代时，新一轮迭代会被阻塞，前端会禁用迭代按钮并提示先发布或回滚，避免口径分叉。

### 4.3 手工提交补丁

如果不想让 Thinker 自动改，可以点：

```text
手工提交补丁
```

补丁格式：

```json
{
  "type": "replace_text",
  "old_text": "旧提示词片段",
  "new_text": "新提示词片段"
}
```

或者：

```json
{
  "type": "full_rewrite",
  "new_text": "完整的新提示词正文"
}
```

平台仍然会执行同样的校验和候选评测流程。

### 4.4 刷新判定（三层门禁）

评测完成后点：

```text
刷新判定
```

门禁链是分阶段的，每次刷新只推进到下一阶段：

```text
dev 评测通过 → 自动创建 validation 候选评测
→ validation 通过 → 自动创建 holdout 候选评测
→ holdout 通过 → GATE_PASSED（停下等人工发布）
```

规则：

- **validation** 只在 dev 通过后跑，对比 validation baseline，通过率下降超过 `validation_pass_rate_tolerance`（默认 0.01）即不通过；不通过直接 `GATE_FAILED` 早停，不跑更贵的 holdout；最多重建 3 次，写 `iteration.validation_launch` 审计。
- **holdout** 验收主要看“是否不回归”，允许比 holdout baseline 低不超过 `holdout_pass_rate_tolerance`（默认 0.01）；失败或取消时最多 3 次预算内自动重建。
- dev / validation / holdout baseline 还在运行时刷新，会保持 `EVAL_RUNNING` 等待，**不会误判失败**。

结果状态：

- `GATE_PASSED`：三层门禁全部通过；
- `GATE_FAILED`：门禁未通过；
- `DISCARDED`：评测失败或取消。

### 4.5 判定与反思

门禁通过后点：

```text
执行判定
```

默认 `auto_publish=false`，所以这一步只是确认，不会自动上线。即使把 `auto_publish` 打开，**dev 样本 < 20 时仍然禁止自动发布**（平台硬约束，改 `min_sample_size` 也绕不过）。

每次判定都会自动生成 `reflection_json`：失败门禁项、本轮假设、候选版本 ID、回归行 ID（baseline 通过但候选失败的数据行，下一轮 Thinker 优先处理）。零额外模型调用，下一轮 Thinker 直接读取，详情页可查看。

### 4.6 自动多轮（可选）

详情页点：

```text
自动多轮
```

平台在后台线程自动执行：

```text
Thinker 迭代 → dev 评测 → validation → holdout → 门禁判定
→ 通过：停机，等人工发布
→ 失败：写反思，自动进入下一轮
```

停止条件（任一命中即停并写审计）：

- 门禁通过；
- 达到 `max_iterations`；
- token 预算耗尽（`BUDGET_EXHAUSTED`）；
- 人工点“停止”；
- 执行发布或回滚（会强制关闭自动循环，避免后台改已上线提示词）。

启动前会校验 dev / holdout baseline 已 `completed`。运行中同一任务不会重复启动。前端会轮询展示 dev / validation / holdout 状态和 token 消耗。

**自动循环永远不会自己发布、不会自己回滚**——这两步只留人工。

### 4.7 发布

判定为 `accept` 后点：

```text
发布该版本
```

前置条件：门禁通过、holdout 验收已完成（若配置了 holdout）、迭代已被接受。

发布动作只切换：

```text
EndpointTarget.current_prompt_version_id
```

不会修改：

- 请求模板结构；
- 历史评测任务；
- 历史报告；
- 原始数据集。

重复点击“发布”是幂等的：如果目标版本已经是当前生产版本，不会重复追加发布历史和审计记录。

### 4.8 回滚

如果新版效果不好，点：

```text
回滚版本
```

选择旧版本即可。回滚同样只切换当前提示词指针，历史评测不受影响，且会关闭自动循环。

---

## 五、关于标注：现在直接标测试报告明细吗

### 5.1 结论

**可以，而且报告明细是最合适的标注入口。**

但要加一条限制：

> 应该从“优化任务 → dev baseline 报告明细”进入标注，而不是从任意报告页随便进入。

原因是：

- dev baseline 的明细可以进入 Thinker；
- holdout baseline 的明细不能进入 Thinker；
- 如果从任意报告页直接标注，容易把 holdout 信息泄漏给提示词改写过程。

### 5.2 当前实现状态

当前系统已经具备：

- 报告明细查看；
- 报告明细人工复核字段：
  - `manual_status`
  - `manual_score`
  - `manual_tags`
  - `manual_note`
- Thinker 生成的标注建议：
  - `annotation_candidates_json`
- 人工确认结果：
  - `confirmed_annotations_json`
- 批量确认接口：
  - `POST /api/optimization/campaigns/{id}/annotations/confirm`
- 下一轮 Thinker 上下文：
  - 从历史迭代读取 `confirmed_annotations_json`
  - 只保留 dev baseline 范围内的行
  - 作为 `context.confirmed_annotations` 发给 Thinker

当前标注主入口：

1. 优化任务详情页 → **标注工作台** Tab。
2. dev baseline 报告明细页 → **打开标注工作台** 按钮。

报告明细页自带的 `manual_status` / `manual_score` / `manual_note` 仍然保留，用于通用人工复核；提示词优化相关的正式标注以“标注工作台”为准。

> 标注工作台已经支持逐条编辑、采纳 Thinker 建议、批量确认和批量驳回，不需要再手工填写 `annotation_candidates_json`。

---

## 六、推荐的标注工作台设计

### 6.1 入口

推荐在两个地方提供入口：

#### 入口 A：优化任务详情页

新增 Tab：

```text
标注工作台
```

只展示当前 campaign 的 dev baseline 失败明细。

#### 入口 B：报告明细页

在 dev baseline 报告明细里，对失败/错误行增加按钮：

```text
标注并用于优化
```

点击后跳转到对应 campaign 的标注工作台，并定位到该行。

不建议从 holdout 报告明细提供这个按钮。

### 6.2 工作台每行展示什么

| 区块 | 内容 | 来源 |
|---|---|---|
| 输入 | 原始用户问题/对话 | `input_snapshot` |
| 模型输出 | 被测接口返回的答案 | `endpoint_trace.extracted_fields.response` |
| 参考字段 | 数据集里的 `reference` 等 | `input_snapshot` |
| 指标结果 | 分数、通过/失败原因 | `metric_scores` |
| 错误信息 | 接口错误或字段缺失 | `error` |
| Thinker 建议 | 建议正确答案、判断依据、置信度 | `annotation_candidates_json` |
| 人工标注 | 正确答案、判断依据、标签、状态 | 用户填写 |

### 6.3 用户怎么操作

推荐交互：

```text
1. 默认只列 dev baseline 的失败/错误行
2. 每行展示 Thinker 的建议
3. 用户可以选择：
   - 采纳建议
   - 修改建议
   - 自己填写
   - 忽略
4. 状态分为：
   - 待确认
   - 已确认
   - 已忽略
5. 批量操作：
   - 全部采纳高置信度建议
   - 仅确认当前筛选结果
   - 取消确认
```

### 6.4 标注字段

建议每个标注项包含：

```text
dataset_row_id
expected_answer
rationale
status: candidate / confirmed / rejected
source: model / human
confidence
created_at
```

v1 可以先继续存在：

```text
OptimizationIteration.annotation_candidates_json
OptimizationIteration.confirmed_annotations_json
```

后续如果标注量变大，再拆成独立表：

```text
DatasetRowAnnotation
AnnotationVersion
```

### 6.5 标注到下一轮提示词的流转

标注不是最终目的，它要进入下一轮提示词改写：

```text
dev baseline 失败明细
→ Thinker 生成 annotation candidates
→ 人工确认
→ confirmed annotations
→ 下一轮 Thinker 上下文
→ 生成 hypothesis / prompt_patch
→ 候选 PromptVersion
→ 候选评测
```

当前实现已经把历史迭代的 `confirmed_annotations_json` 放进 Thinker payload 的 `context.confirmed_annotations`，并且只保留 dev baseline 范围内的行。

平台内置 Thinker 指令也会随 payload 顶层 `instruction` 一起下发，因此即使 Thinker 走 `EndpointTarget`，也会收到同样的输出协议和 holdout 隔离要求。

需要注意：

- 标注不直接覆盖原始数据集行；
- 确认后的标注可以进入下一轮上下文；
- holdout 的正确答案和失败明细不能进入 Thinker；
- 人工确认后形成的是“标注层”，不是“原始题库被改写”。

---

## 七、当前版本与推荐增强

### 7.1 当前版本已经能用

当前用户已经可以：

1. 创建优化任务（接口模板不用改，平台自动抽取提示词）；
2. 手动执行 Thinker 迭代，或开启自动多轮；
3. 查看 Thinker 给出的诊断、假设、标注建议和反思；
4. 在“标注工作台”逐条编辑、采纳、确认、驳回标注；
5. 从 dev baseline 报告明细一键进入标注工作台；
6. 手工提交提示词补丁；
7. 刷新三层门禁判定（dev → validation → holdout）；
8. 发布和回滚（仅人工）；
9. 查看 token 预算消耗、审计记录与各阶段评测状态；
10. 执行前查看「预计消耗」面板，知道会对多少数据做推算、最坏多少次接口调用、多少 token 和耗时。

### 7.2 已完成的标注增强

当前已经完成：

1. **报告明细增加“打开标注工作台”入口**
   - 仅当该报告是某 campaign 的 dev baseline 时出现；
   - holdout 报告不显示。

2. **优化任务详情新增“标注工作台”Tab**
   - 默认展示 dev baseline 明细；
   - 展示输入、模型输出、参考字段、评测结果、Thinker 建议；
   - 支持逐条编辑、采纳建议、批量确认、批量驳回。

3. **新增标注保存接口**
   - `POST /api/optimization/campaigns/{id}/annotations`
   - 接受完整标注项，而不只是 `annotation_ids`。

### 7.3 独立标注表与审计记录

当前已经落地：

```text
DatasetRowAnnotation
AnnotationVersion
AuditLog
```

含义：

- `DatasetRowAnnotation`：逐行标注的权威记录，不覆盖原始数据集；
- `AnnotationVersion`：一批已确认标注形成的版本快照；
- `AuditLog`：创建任务、迭代、标注保存/确认、判定、发布、回滚、自动循环停机等关键动作审计。

当前行为：

- 标注工作台保存时同时写入 JSON 兼容字段和独立标注表；
- 已确认标注会形成 `AnnotationVersion`；
- Thinker 下一轮优先读取独立标注表中的已确认标注；
- 优化任务详情页新增“审计记录”Tab；
- 标注工作台展示当前 campaign 的标注版本。

### 7.4 已知边界

- validation 参与门禁会增加评测调用成本；这部分与被测接口调用一样，都不计入 Thinker 专用 token 预算，而是通过 `max_iterations` 间接约束。现在评测引擎已采集接口 `usage` 写入 `endpoint_trace`，成本预估能按真实 token 计算；但**预算闸本身仍未覆盖接口侧消耗**，这是当前最需要留意的成本敞口。
- 成本预估按"全量 dev 候选评测"计算最坏上界，实际因门禁早停通常远低于此；面板不换算金额（系统无单价表）。
- `require_holdout_pass` 默认 `false`，不配 holdout 的 campaign 跑的是“半闭环”，没有最终验收。
- 提示词字段实在识别不出来时仍需人工指定路径或填正文，这是必要兜底。

---

## 八、常见误区

| 误区 | 正确理解 |
|---|---|
| “AI 改提示词就是直接改被测接口模板” | 不是。平台只改 `PromptVersion` 和 campaign 配置快照，接口存档不动 |
| “必须先手工把接口模板改成 `{{__prompt__}}`” | 不用。平台自动抽取并生成注入版快照；识别失败才需指定字段路径或填正文 |
| “旧评测任务会因为我建了优化任务而改口径” | 不会。历史任务冻结了 `target_config`，版本正文也不可变 |
| “标注就是改数据集” | 不是。标注是叠加层，不覆盖原始数据 |
| “holdout 失败明细也可以给 Thinker 看” | 不行。holdout 只用于最终验收 |
| “门禁通过后自动发布” | 不会。发布永远留人工；即使开 `auto_publish`，样本 < 20 也被硬拦 |
| “自动循环会无限烧 token” | 不会。受 `max_iterations`、调用次数上限、`thinker_token_budget` 三重约束，耗尽立即停机 |
| “validation 不过还会跑 holdout” | 不会。validation 失败立即早停，省掉更贵的 holdout |
| “回滚会影响历史报告” | 不会。历史评测任务已有冻结配置 |
| “候选评测可以写回数据集” | 不行。候选评测强制 `task_only` |
| “所有报告都能直接标注用于优化” | 不行。只有 campaign 的 dev baseline 可以 |
| "只对失败样本调优，所以只重跑失败样本" | 错。Thinker 只读失败样本（多轮轮转覆盖），但候选评测跑全量 dev，因为门禁要算整体通过率和回归 |
| “成本预估给的是准确账单金额” | 不是。是调用量/token 的最坏上界，无单价表，接口无 usage 时按字符粗估 |
| “token 预算闸管住了所有花钱的调用” | 没有。硬闸只管 Thinker；被测接口调用靠轮次上限间接约束，通常才是大头 |

---

## 九、推荐操作口诀

```text
选接口、建任务，模板不用先改造；
平台自动抽提示词，口径对齐才开跑；
dev 用来学，validation 用来筛，holdout 用来考；
Thinker 出建议，人工来确认；
自动循环跑到门禁过，发布回滚人来做；
创建先看预计消耗，别把失败样本当全量；
原始数据不改，预算耗尽就停，提示词版本化。
```
