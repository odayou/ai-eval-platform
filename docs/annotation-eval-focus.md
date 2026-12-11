# 评测配置驱动的定向标注与提示词优化适配：可行性评估与实现

## 1. 背景

模型输出包含 `userType、judgmentBasic、demandType、demandTypeBasic、Projectreason`
等多个字段，而评测场景往往只关注其中部分字段（如 `demandType`）。标注与提示词
优化若不区分字段，会把非评测关注字段的"错误"也当失败样本处理，稀释优化方向。

## 2. 可行性评估

### 2.1 评测配置可识别性（调研结论：可识别，三层来源）

| 来源 | 位置 | 识别方式 | 可靠度 |
|------|------|----------|--------|
| 确定性指标 | `scenario_snapshot.metrics[].metric_definition.config.field` | 显式声明输出字段（如 `demandType`） | 高，直接读取 |
| LLM Judge 指标 | 指标 prompt 模板（`prompt_override` 或 `config.prompt/definition`） | `{字段}` 模板变量，复用现成解析器 `extract_prompt_variables`（prompt_manager.py） | 中，依赖模板写了变量 |
| 候选字段全集 | `EvalTask.response_mapping` → `extracted_fields` 键 | 平台可从输出抽取的字段（response/retrieved_contexts/tool_calls/...） | 高，全集兜底 |

评测基线任务冻结了 `scenario_snapshot`（含全部指标 config），解析不依赖
外键回查，baseline 维度即可完成——与"同口径冻结"设计一致。

### 2.2 定向标注现状与缺口

- 现状：标注为行级 `expected_answer` + 自由文本分段 `segments[].target`，
  已能表达"只校正输出中某部分"，但 **target 无字段引导**，标注人员需自己
  从多字段输出中辨认哪些字段是评测关注项；
- 缺口：工作台不展示"评测关注字段"，分段校正 target 靠手填；
  Thinker 上下文没有明确的"评测只关注这些字段"约束。

结论：**可行**。增量点为配置解析器、工作台引导、Thinker 上下文适配，
不改动评测内核与门禁，风险低。

### 2.3 限制条件

1. LLM 指标 prompt 未用模板变量（如只写"判断意图分类是否正确"）→ 无法自动
   识别目标字段，回退为不限定（resolved=false），前端提示人工补充；
2. `{demandType}` 变量与数据集字段重名时存在歧义（模板上下文同时平铺
   数据集行与抽取字段）——按"变量出现在 extracted_fields 候选集中优先视为
   输出字段"消歧，其余标来源供人工判断；
3. 自定义解析器动态产出的字段静态不可枚举，标注 target 始终允许自由输入，
   字段列表只做引导不做白名单硬校验。

### 2.4 预期效果

- 标注人员打开工作台即知"评测只关注 demandType"，校正点可一键带入字段名；
- Thinker payload 显式携带 `evaluation_focus`，补丁只针对关注字段的指令，
  非关注字段（userType 等）的输出瑕疵不再驱动提示词改写；
- 配置变更（场景指标调整）后新 baseline 自动反映，无需额外维护字段清单。

## 3. 评测配置解析逻辑（已实现）

新增 [backend/app/core/eval_focus.py](../../backend/app/core/eval_focus.py)：

```
resolve_eval_focus(baseline_task) -> {
  target_fields:  ["demandType", ...]        # 评测关注的目标输出字段
  field_sources:  {field: [来源说明, ...]}    # 每个字段的识别来源，可追溯
  candidate_fields: [...]                     # response_mapping 可抽取字段全集
  resolved: bool                              # 是否识别到至少一个目标字段
}
```

解析规则：
1. 遍历 `scenario_snapshot.metrics`；
2. `metric_type == "exact_match"` → `config.field` 直接入选（跳过系统键
   `response`）；
3. 其他指标 → 取 `prompt_override`（优先）或 `config.prompt/definition/
   description` 的模板变量（`extract_prompt_variables`），剥 `endpoint.` 前缀，
   排除 `dataset.` 前缀（数据集字段）与 `metric/endpoint` 系统命名空间；
4. 变量去重后按字段归并来源。

## 4. 智能标注字段匹配规则（已实现）

- readiness 接口（`GET /campaigns/{id}/annotation-readiness`）返回
  `evaluation_focus`，工作台顶部展示"评测关注字段"；
- 分段校正 `target` 输入框改为自动完成（AutoComplete）：候选为目标字段列表，
  仍允许自由输入（应对解析器动态字段与描述性 target）；
- 整行标注不强制绑定字段，保持向后兼容。

## 5. 提示词动态生成适配（已实现）

- `build_thinker_payload` 的 `context` 新增 `evaluation_focus`
  （target_fields + candidate_fields）；
- `THINKER_SYSTEM_PROMPT` 明确：评测仅关注 target_fields，诊断、标注建议与
  prompt_patch 只针对这些字段的指令；非关注字段的瑕疵不得驱动补丁。

## 6. 验证测试用例

`backend/tests/test_eval_focus.py` 覆盖：

| 用例 | 输入 | 预期 |
|------|------|------|
| exact_match 字段识别 | 指标 config.field=demandType | target_fields 含 demandType，来源含指标名 |
| LLM 模板变量识别 | prompt 引用 `{demandType}` | target_fields 含 demandType |
| endpoint. 前缀变量 | `{endpoint.demandType}` | 同上 |
| dataset. 前缀排除 | 仅引用 `{dataset.demandType}` | target_fields 不含 demandType |
| 无变量回退 | prompt 无任何模板变量 | resolved=False，target_fields 为空 |
| 系统键排除 | config.field=response | 不入选 |
| Thinker payload 集成 | build_thinker_payload | context.evaluation_focus 存在且字段正确 |
