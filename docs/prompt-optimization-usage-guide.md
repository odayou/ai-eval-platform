# 提示词自优化闭环使用指南

> 适用范围：平台内闭环版本，无 MCP 层。  
> 对应设计：[prompt-optimization-loop-design.md](prompt-optimization-loop-design.md) v3。  
> 核心原则：**外部模型只负责推理，平台负责想、记、跑、判、发、回滚。**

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
3. 由 Thinker 生成结构化的失败分析、假设和提示词补丁。
4. 平台自动创建候选提示词版本。
5. 平台复制 baseline 的评测口径，自动跑新评测。
6. 平台按门禁判断新版本是否达标。
7. 通过后人工确认发布；失败则进入下一轮。
8. 发布后仍可回滚到旧版本。

一句话：

> 不是把平台接到外部 Agent 上让它自己改，而是平台自己驱动闭环，外部模型只作为 Thinker 提供推理结果。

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
| holdout | 最后验收用的密封题 | 期末考卷 | holdout baseline 的 `row_ids` |
| 标注 | 告诉系统这题正确答案是什么、为什么 | 批卷备注 | `annotation_candidates_json` / `confirmed_annotations_json` |
| Thinker | 帮你分析错题、改说明书的助教 | 助教 | `LLMConfig` 或 `EndpointTarget` |
| 候选提示词 | 新版说明书草稿，还没上线 | 草稿 | `PromptVersion.status=candidate` |
| 候选评测 | 用新提示词按同一口径重考 | 模拟考 | 新 `EvalTask` |
| 门禁 | 平台判断新版是否达标的规则 | 分数线 | `GatePolicy` |
| 发布 | 正式把新版说明书换上去 | 换正式说明书 | `EndpointTarget.current_prompt_version_id` |
| 回滚 | 发现新版不好，换回旧说明书 | 撤销上线 | `POST .../rollback` |
| `task_only` | 只记录评测结果，不改题库 | 只批改，不改卷子 | `EvalTask.result_save_mode` |

---

## 三、前置条件

开始之前需要准备：

### 3.1 被测接口必须支持提示词注入

请求模板必须包含：

```json
{
  "system": "{{__prompt__}}",
  "question": "{{user_input}}"
}
```

不能把提示词写死在请求模板里。

当前实现中：

- `PromptVersion.content` 只保存提示词正文；
- `request_body_template` 只保存请求结构；
- 执行评测时把正文注入运行时变量 `__prompt__`；
- `input_snapshot` 不保存注入后的提示词，保证原始数据行保真。

如果模板里没有 `{{__prompt__}}`，创建优化任务会被拒绝。

### 3.2 至少准备一个 dev baseline

要求：

- 评测类型是“接口实时评测”；
- 状态是 `completed`；
- 有 `scenario_snapshot`；
- 有逐条失败明细。

dev baseline 用于：

- 失败分析；
- Thinker 上下文；
- 标注建议；
- 候选评测对比。

也可以不手动准备：创建任务时选择“自动切分数据集并创建 baseline”，平台会按 `dataset_row_id + split_seed` 哈希切分，并自动创建 dev / validation / holdout baseline 评测任务。

切分规则：

| 样本量 | 切分 |
|---|---|
| >= 50 | dev 60% / validation 20% / holdout 20% |
| 20 ~ 49 | dev 70% / holdout 30%，不做 validation |
| < 20 | 只做 dev，不做 holdout |

切分结果会冻结到 campaign 的 `split_snapshot`。

### 3.3 建议准备一个 holdout baseline

要求：

- 与 dev baseline 使用不同数据行；
- 同样是已完成的接口实时评测。

holdout 只用于最终验收，不进入 Thinker 上下文。

平台不会把 holdout 的失败明细、正确答案或判断依据交给 Thinker。

### 3.4 配置 Thinker

Thinker 默认走平台配置的外部 `LLMConfig`。

只有非 OpenAI 协议的外部 Agent 服务，才选择 `thinker_endpoint_id`。

两类配置至少填一个；同时填写时以 `thinker_endpoint_id` 为准。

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
| 被测接口 | 必须带 `{{__prompt__}}` 占位符 |
| Baseline 来源 | 手动选择已有报告，或自动切分数据集并创建 baseline |
| Dev baseline 报告 | 手动模式必填，用于失败分析和标注建议 |
| Holdout baseline 报告 | 手动模式可选，建议配置 |
| 数据集 / 场景 / Baseline Judge LLM | 自动切分模式必填 |
| 分层字段 / 切分种子 | 自动切分模式可选 |
| Thinker LLM 配置 | 默认模型 |
| Thinker Endpoint | 可选，覆盖 LLM 配置 |
| 门禁策略 | 可不选，使用默认策略 |
| 初始提示词名称 | 例如 `v0` |
| 初始提示词正文 | 当前正在用的提示词正文 |

创建时平台会做三件事：

1. 把初始提示词存成 `PromptVersion`。
2. 把它置为 `published`，作为回滚起点。
3. 让被测接口当前指向这个版本。

### 4.2 执行 Thinker 迭代

在任务详情页点：

```text
执行 Thinker 迭代
```

平台自动执行：

1. 只读 dev baseline 的失败样本。
2. 生成结构化输出：
   - `diagnosis`
   - `hypothesis`
   - `annotation_candidates`
   - `prompt_patch`
3. 校验输出：
   - 证据行必须属于 dev；
   - `prompt_patch.type` 只能是 `replace_text` 或 `full_rewrite`；
   - `replace_text.old_text` 必须在当前提示词中唯一存在。
4. 生成候选 `PromptVersion`。
5. 复制 baseline 的 `scenario_snapshot`、`llm_config_id`、`row_ids`。
6. 使用 campaign 冻结的被测接口配置快照创建候选 `EvalTask`，强制 `task_only`。
7. 启动评测。

注意：

- 迭代期间 **不会** 把候选版本提升为 `current_prompt_version_id`；
- 只有迭代被 `accept` 或 `publish` 后，`current_prompt_version_id` 才会推进；
- 这样可以避免上一轮失败的候选提示词级联污染下一轮迭代。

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

### 4.4 刷新判定

评测完成后点：

```text
刷新判定
```

结果：

- `GATE_PASSED`：门禁通过；
- `GATE_FAILED`：门禁未通过；
- `DISCARDED`：评测失败或取消。

如果配置了 holdout：

```text
dev 门禁通过 → 平台自动创建 holdout 候选评测 → 再刷新一次 → 得出最终门禁结果
```

holdout 验收主要看“是否不回归”，允许比 holdout baseline 低不超过 `holdout_pass_rate_tolerance`。

holdout 评测如果失败或被取消，平台会在最多 3 次预算内自动重建一次新的 holdout 评测，不会让迭代永久卡死；预算用尽仍未通过时，最终门禁会标记为未通过。

### 4.5 判定

门禁通过后点：

```text
执行判定
```

默认 `auto_publish=false`，所以这一步只是确认，不会自动上线。

### 4.6 发布

判定为 `accept` 后点：

```text
发布该版本
```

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

### 4.7 回滚

如果新版效果不好，点：

```text
回滚版本
```

选择旧版本即可。

回滚也是只切换当前提示词指针，历史评测不受影响。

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

1. 创建优化任务。
2. 执行 Thinker 迭代。
3. 查看 Thinker 给出的诊断、假设和标注建议。
4. 在“标注工作台”逐条编辑、采纳、确认、驳回标注。
5. 从 dev baseline 报告明细一键进入标注工作台。
6. 手工提交提示词补丁。
7. 刷新门禁判定。
8. 发布和回滚。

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
- `AuditLog`：创建任务、迭代、标注保存/确认、判定、发布、回滚等关键动作审计。

当前行为：

- 标注工作台保存时同时写入 JSON 兼容字段和独立标注表；
- 已确认标注会形成 `AnnotationVersion`；
- Thinker 下一轮优先读取独立标注表中的已确认标注；
- 优化任务详情页新增“审计记录”Tab；
- 标注工作台展示当前 campaign 的标注版本。

---

## 八、常见误区

| 误区 | 正确理解 |
|---|---|
| “AI 改提示词就是直接改被测接口模板” | 不是。平台只改 `PromptVersion`，模板保持不变 |
| “标注就是改数据集” | 不是。标注是叠加层，不覆盖原始数据 |
| “holdout 失败明细也可以给 Thinker 看” | 不行。holdout 只用于最终验收 |
| “门禁通过后自动发布” | 默认不会。`auto_publish=false` |
| “回滚会影响历史报告” | 不会。历史评测任务已有冻结配置 |
| “候选评测可以写回数据集” | 不行。候选评测强制 `task_only` |
| “所有报告都能直接标注用于优化” | 不行。只有 campaign 的 dev baseline 可以 |

---

## 九、推荐操作口诀

```text
先有旧报告，再建优化任务；
dev 用来学，holdout 用来考；
Thinker 出建议，人工来确认；
门禁通过后再发布，效果不好就回滚；
原始数据不改，提示词版本化。
```
