# 标注环节独立先行启动：流程调整与数据一致性方案

## 1. 调整后的流程逻辑说明

### 1.1 原流程（串行阻塞）

```
选定 baseline → 创建任务 → 执行 Thinker 迭代（生成标注建议+补丁）
→ 启动候选评测 → 门禁 → 人工标注（仅迭代内） → 接受/发布
```

人工标注必须先有迭代（标注工作台入口依赖 selectedIteration），标注人员无法在
Thinker 分析前介入。

### 1.2 调整后流程（标注先行，与优化并行）

```
选定 baseline → baseline 评测完成、全部用例有执行结果
→ 【标注人员提前介入】直接对 dev baseline 失败用例开展标注（无需迭代）
→ 确认后的标注自动进入后续每轮 Thinker 分析上下文
→ Thinker 迭代 / 候选评测 / 门禁 / 发布（原有流程不变，迭代内标注工作台照常可用）
```

### 1.3 就绪门禁（annotation-readiness）

标注独立启动的前置条件由 `GET /optimization/campaigns/{id}/annotation-readiness`
统一判定，两个硬条件：

1. **baseline 版本选定**：campaign 已绑定 dev baseline 且有当前提示词版本；
2. **用例结果可查**：baseline 评测 `completed`、有场景快照、为接口实时评测
   （复用 `_validate_baseline`），且每条 dev 用例在 `EvalRowResult` 中都有执行
   结果——明确失败的用例（`is_pass=False` 或 `error` 非空）同样是 EvalRowResult
   记录，天然包含在覆盖校验内。

任一条件不满足时，readiness 返回 `ready=false` 与具体 blockers；先行标注保存接口
（不带 `iteration_id`）会以 422 拒绝。

## 2. 数据一致性保障方案（数据关联映射与链路追溯）

### 2.1 标注数据的统一权威层

`DatasetRowAnnotation` 是标注的唯一持久层，主键链路字段：

| 字段 | 含义 | 先行标注取值 |
|------|------|--------------|
| `campaign_id` | 所属优化任务 | 必填 |
| `iteration_id` | 关联迭代 | **NULL**（campaign 级，区别于迭代内标注） |
| `dataset_row_id` | 关联数据集行 | 必填，受 dev 行白名单校验 |
| `annotation_version_id` | 标注版本快照 | campaign 级版本 `campaign-pre-annotations` |
| `source` / `status` / `confidence` | 来源/状态/置信度 | 人工标注 source=human |

**映射规则**：`iteration_id IS NULL` 即先行标注；`iteration_id` 非空即迭代内标注。
两层通过 `(campaign_id, dataset_row_id)` 对齐到同一 dev 用例，互不覆盖
（`uq_annotation_campaign_iteration_row` 唯一约束按 iteration 维度隔离）。

### 2.2 与后续流程的自动对接（已验证的三个衔接点）

1. **Thinker 上下文**：`build_thinker_payload` 以 `DatasetRowAnnotation` 表中
   `status=confirmed` 的记录（不区分 iteration_id）为确认标注的权威来源，
   先行标注确认后自动进入下一轮 Thinker payload，无需人工搬运。
2. **迭代标注工作台**：前端按 `dataset_row_id` 合并 campaign 全量持久化标注与
   迭代 JSON 候选，先行标注在迭代开始后原样可见、可继续编辑。
3. **版本快照**：先行标注与迭代标注各自维护 `AnnotationVersion`（前者
   `iteration_id=NULL`，命名 `campaign-pre-annotations`），确认清单可追溯。

### 2.3 全程可追溯

- 审计：先行标注保存写 `annotation.pre_save` 审计日志，resource 指向
  campaign，`result_ref` 记录 `annotation_version_id` 与 `dev_baseline_eval_id`；
  迭代内保存/确认仍写 `annotation.save` / `annotation.confirm`。审计详情页
  已展示 campaign 级日志，链路完整。
- 不回写原始数据集：先行标注同样只写标注层，`DatasetRow.data` 不变。

## 3. 现有功能评估报告

| 模块 | 现有能力 | 对「基于 baseline 失败用例独立标注」的支撑度 | 缺口 |
|------|----------|--------------------------------------------|------|
| 标注模块（DatasetRowAnnotation / AnnotationVersion / 工作台） | 持久层支持 iteration_id 可空；唯一约束按迭代隔离；按 dataset_row_id 全 campaign 合并展示 | **模型层 100% 支撑**；Thinker 侧早已把该表当权威来源 | 保存接口强制要求 iteration_id；前端工作台强制依赖 selectedIteration；无就绪门禁查询 |
| baseline 管理模块 | dev/holdout 绑定、`_validate_baseline`（completed + 场景快照 + endpoint 模式）、`_task_row_ids` 行清单 | **可复用**：口径校验与行清单可直接作为就绪门禁基础 | 缺少"每条用例均有执行结果"的覆盖校验（本次补齐） |
| 测试用例结果模块（EvalRowResult + report rows API） | 明细行含 is_pass/error/metric_scores，失败用例（is_pass=False / error 非空）可查可分页；标注工作台已用 `getReportRows(dev_baseline)` 拉取 | **完全支撑**：失败用例清单与输入/输出/参考答案齐备 | 无（标注工作台展示的正是 baseline 明细，天然不依赖迭代） |

**结论**：数据模型与 Thinker 衔接早已为先行标注预留（`iteration_id` 可空 +
权威来源查询），缺口集中在 API 入口（强制 iteration_id）、就绪门禁（缺失）、
前端入口（依赖迭代）三处，均属低风险增量改造。

## 4. 改进方向论证结论

| 改进项 | 方案 | 技术合理性 | 实现成本 | 风险 |
|--------|------|-----------|----------|------|
| 就绪门禁 | 新增 `_annotation_readiness` + readiness 查询接口，复用 `_validate_baseline`，增加 EvalRowResult 覆盖校验 | 门禁集中在单函数，保存接口与查询接口共用同一判定，口径唯一 | 低 | 无：只读校验，不改数据 |
| campaign 级保存 | `AnnotationUpsertRequest.iteration_id` 改可选；`_upsert_annotation_rows` / `_sync_annotation_version` 支持 iteration=None（显式 `IS NULL` 过滤，规避 SQLite 唯一约束对 NULL 不去重的缺陷） | URL 不变、向后兼容；upsert 先查后写保证 NULL iteration_id 不产生重复行 | 低 | 低：查询条件显式 IS NULL，与迭代内逻辑隔离 |
| 前端先行标注入口 | 工作台去掉 selectedIteration 强依赖；无迭代时展示 readiness 结果与先行标注统计；保存时 `iteration_id` 传 null | 复用现有表格/分页/合并逻辑，仅拆掉入口条件 | 低 | 低：有迭代时行为不变 |
| 明确不做的改造 | 不让先行标注直接改 baseline 行数据；不让先行标注绕过 dev 行白名单；不在先行标注阶段引入 holdout 数据 | 保持"标注层独立于原始数据"与"holdout 不进标注/Thinker"两条既有红线 | — | — |

**落地状态**：上述四项改进中前三项已实现（本次提交），第四项为设计约束。
原有流程（迭代内标注、Thinker、门禁、发布）行为未变——`iteration_id` 提供
时走完全原链路，默认参数下所有既有调用方兼容。

## 5. 补充设计决策（标注存储位置、结果筛选、标注粒度）

### 5.1 标注存储位置：保留在 campaign 下，不写入 EvalRowResult

结论：标注继续保存在 `DatasetRowAnnotation`（campaign 级），**不**直接写到
baseline 评测任务的 `EvalRowResult` 条目上。理由：

1. `EvalRowResult` 是评测执行结果的只读快照，标注是"期望答案知识"，混入会
   破坏快照语义与评测审计（报表明细会被标注污染）；
2. 同一 `dataset_row` 在多个评测任务中产生多条 `EvalRowResult`，标注复制存储
   会导致口径漂移与更新不一致；
3. 链路已通过 `campaign_id + dataset_row_id` 精确映射，可追溯性不受影响；
4. 同一 baseline 被多个 campaign 复用时标注不共享，属口径隔离的设计选择；
   如未来需要复用，可增加"创建任务时导入已有标注"的显式动作，而非隐式共享。

### 5.2 标注工作台支持评测结果筛选

工作台在标注状态筛选外新增结果筛选：全部 / 仅失败用例 / 仅错误用例 /
仅通过用例（按 `error` 与 `is_pass` 判定），标注人员可直接聚焦失败样本。

### 5.3 标注粒度：整条校正 + 分段校正（segments）

模型输出可能同时包含多个事项的回答，标注粒度直接决定提示词优化的聚焦范围。
方案：双粒度并存，由标注人员按行选择：

- **整条校正**（原有）：`expected_answer` 为完整正确输出，适用于整体偏题、
  格式错误、需要重写全部输出；
- **分段校正**（新增）：`DatasetRowAnnotation.segments` JSON 列，
  每个元素 `{target, expected_answer, rationale}`：
  - `target`：针对输出的哪个部分（如"关于退货政策的回答"）；
  - `expected_answer`：该部分的正确答案；
  - `rationale`：校正理由（可指向提示词缺失的指令）。
  仅做分段校正时整条答案可留空。

**对优化链路的影响（已实现）**：分段标注随 confirmed 标注一起进入
`build_thinker_payload` 的 `confirmed_annotations[].segments`，
THINKER_SYSTEM_PROMPT 已明确"segments 表示只校正对应部分，补丁应聚焦导致
这些部分出错的指令，而不是重写全部输出"——分段校正直接约束补丁范围，
避免一次失败样本把提示词整体重写。Thinker 自身产出的标注建议仍为整条
（模型建议 + 人工分段校正互为补充），模型侧分段建议为后续可选方向。
