"""
Evaluation engine for the AI Evaluation Platform.

The engine owns metric execution instead of depending on a specific third-party
metric framework. LLM-based metrics use the configured OpenAI-compatible model
directly and persist both the score and the judge's concrete reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import typing as t
from datetime import datetime, timezone

from app.core.endpoint_eval import extract_eval_fields, invoke_endpoint
from app.core.metric_kinds import (
    KIND_LLM,
    KIND_SIMPLE,
    PROMPT_METRIC_TYPES,
    classify_metric,
    get_llm_metric_spec,
)
from app.core.prompt_manager import (
    ASPECT_CRITIC_INSTRUCTION,
    BUILTIN_LLM_SCORE_INSTRUCTION,
    DISCRETE_SCORE_INSTRUCTION,
    JUDGE_SYSTEM_PROMPT,
    NUMERIC_SCORE_INSTRUCTION,
    extract_prompt_variables,
    render_prompt,
    resolve_prompt_variable,
)
from app.core.scenario_snapshot import snapshot_to_scenario_metrics

logger = logging.getLogger(__name__)


_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
DEFAULT_SUMMARY_PASS_THRESHOLD = 0.7
_DECIMAL_SCORE_RANGE_RE = re.compile(
    r"(?:0\.\d+\s*(?:到|至|~|-)\s*(?:0\.\d+|1(?:\.0)?))|(?:0\s*(?:到|至|~|-)\s*1(?:\.0)?)"
)
_BINARY_SCORE_RE = re.compile(r"(?:返回|给|打|只能|必须)?\s*0\s*(?:或|/|和|、)\s*1")


class _MetricResult:
    """Small result object shared by all metric implementations."""

    def __init__(self, value: t.Any, reason: str):
        self.value = value
        self.reason = reason


class OpenAIJudgeClient:
    """OpenAI-compatible JSON judge client used by native LLM metrics."""

    def __init__(self, llm_config):
        from openai import AsyncOpenAI

        self.model = llm_config.model_name
        self.temperature = llm_config.temperature if llm_config.temperature is not None else 0.01
        self.max_tokens = min(int(llm_config.max_tokens or 1024), 1200)
        self.last_messages: list[dict[str, str]] | None = None
        self.last_raw_response: str | None = None
        self.client = AsyncOpenAI(
            base_url=llm_config.api_base_url,
            api_key=llm_config.api_key,
            timeout=180,
            max_retries=2,
        )

    async def judge_json(self, payload: dict[str, t.Any]) -> dict[str, t.Any]:
        user_prompt = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        messages = [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        self.last_messages = messages
        self.last_raw_response = None
        logger.info(
            "========== JUDGE_PROMPT_BEGIN ==========\n%s\n========== JUDGE_PROMPT_END ==========",
            json.dumps(messages, ensure_ascii=False, indent=2),
        )

        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            logger.warning("Judge JSON mode failed, retrying without response_format: %s", exc)
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
            )

        content = response.choices[0].message.content or ""
        self.last_raw_response = content
        return _parse_json_object(content)


class NativeBuiltinLLMMetric:
    """Built-in metric implemented by our own judge prompt."""

    def __init__(
        self,
        metric_def,
        spec: dict[str, t.Any],
        prompt_override: str | None = None,
        pass_threshold: float | None = None,
        weight: float | None = None,
    ):
        self.id = getattr(metric_def, "id", None)
        self.name = metric_def.name
        self.display_name = metric_def.display_name
        self.metric_type = metric_def.metric_type
        self.config = metric_def.config or {}
        self.pass_threshold = pass_threshold
        self.weight = weight if weight is not None else 1.0
        self.required_fields = list(
            self.config.get("required_fields") or spec.get("required_fields") or []
        )
        self.criteria = (prompt_override or "").strip() or spec["criteria"]
        self.description = self.config.get("description")

    async def ascore(self, row_data: dict[str, t.Any], judge: OpenAIJudgeClient) -> _MetricResult:
        missing = _missing_required_fields(row_data, self.required_fields)
        if missing:
            return _MetricResult(None, f"缺少必需字段: {', '.join(missing)}。")

        context = build_template_context(row_data, row_data.get("_endpoint_trace"), self, self)
        criteria = render_prompt(self.criteria, context)
        payload = {
            "metric": {
                "name": self.name,
                "display_name": self.display_name,
                "score_range": "0 到 1，1 表示完全满足指标，0 表示完全不满足",
                "criteria": criteria,
                "description": self.description,
                "required_fields": self.required_fields,
            },
            "sample": _sample_payload(row_data),
            "instruction": BUILTIN_LLM_SCORE_INSTRUCTION,
        }
        result = await judge.judge_json(payload)
        score = _coerce_float(result.get("score"))
        reason = _clean_reason(result.get("reason"))
        if score is None:
            raise ValueError(f"Judge did not return a numeric score for {self.name}")
        if not reason:
            raise ValueError(f"Judge did not return a reason for {self.name}")
        return _MetricResult(round(_clamp(score, 0.0, 1.0), 4), reason)


class NativePromptMetric:
    """User-configured prompt metric implemented by the platform judge."""

    def __init__(
        self,
        metric_def,
        mode: str,
        prompt_override: str | None = None,
        pass_threshold: float | None = None,
        weight: float | None = None,
    ):
        self.id = getattr(metric_def, "id", None)
        self.name = metric_def.name
        self.display_name = metric_def.display_name
        self.metric_type = metric_def.metric_type
        self.mode = mode
        self.config = metric_def.config or {}
        self.prompt_override = (prompt_override or "").strip() or None
        self.pass_threshold = pass_threshold
        self.weight = weight if weight is not None else 1.0

    async def ascore(self, row_data: dict[str, t.Any], judge: OpenAIJudgeClient) -> _MetricResult:
        if self.mode == "numeric":
            return await self._score_numeric(row_data, judge)
        if self.mode == "discrete":
            return await self._score_discrete(row_data, judge)
        if self.mode == "aspect_critic":
            return await self._score_aspect(row_data, judge)
        raise ValueError(f"Unsupported prompt metric mode: {self.mode}")

    async def _score_numeric(
        self, row_data: dict[str, t.Any], judge: OpenAIJudgeClient
    ) -> _MetricResult:
        raw_range = self.config.get("allowed_values", [0.0, 1.0])
        lower, upper = float(raw_range[0]), float(raw_range[1])
        prompt_template = self.prompt_override or self.config.get("prompt", "")
        prompt, sample = _render_custom_prompt_and_sample(prompt_template, row_data, self, self)
        payload = {
            "metric": {
                "name": self.name,
                "display_name": self.display_name,
                "score_range": f"{lower} 到 {upper}",
                "criteria": self.config.get("description") or prompt,
            },
            "prompt": prompt,
            "sample": sample,
            "instruction": NUMERIC_SCORE_INSTRUCTION,
        }
        result = await judge.judge_json(payload)
        score = _coerce_float(result.get("score"))
        reason = _clean_reason(result.get("reason"))
        if score is None:
            raise ValueError(f"Judge did not return a numeric score for {self.name}")
        if not reason:
            raise ValueError(f"Judge did not return a reason for {self.name}")
        return _MetricResult(round(_clamp(score, lower, upper), 4), reason)

    async def _score_discrete(
        self, row_data: dict[str, t.Any], judge: OpenAIJudgeClient
    ) -> _MetricResult:
        allowed_values = [str(v) for v in self.config.get("allowed_values", ["pass", "fail"])]
        prompt_template = self.prompt_override or self.config.get("prompt", "")
        prompt, sample = _render_custom_prompt_and_sample(prompt_template, row_data, self, self)
        payload = {
            "metric": {
                "name": self.name,
                "display_name": self.display_name,
                "allowed_values": allowed_values,
                "criteria": self.config.get("description") or prompt,
            },
            "prompt": prompt,
            "sample": sample,
            "instruction": DISCRETE_SCORE_INSTRUCTION,
        }
        result = await judge.judge_json(payload)
        score = str(result.get("score", "")).strip()
        reason = _clean_reason(result.get("reason"))
        if score not in allowed_values:
            score = _match_allowed_value(score, allowed_values)
        if not score:
            raise ValueError(f"Judge did not return an allowed value for {self.name}")
        if not reason:
            raise ValueError(f"Judge did not return a reason for {self.name}")
        return _MetricResult(score, reason)

    async def _score_aspect(
        self, row_data: dict[str, t.Any], judge: OpenAIJudgeClient
    ) -> _MetricResult:
        definition_template = (
            self.prompt_override
            or self.config.get("definition")
            or self.config.get("description")
            or self.display_name
        )
        definition, sample = _render_custom_prompt_and_sample(
            str(definition_template), row_data, self, self
        )
        payload = {
            "metric": {
                "name": self.name,
                "display_name": self.display_name,
                "score_range": "0 或 1，1 表示样本满足 definition，0 表示不满足",
                "definition": definition,
                "description": self.config.get("description"),
            },
            "sample": sample,
            "instruction": ASPECT_CRITIC_INSTRUCTION,
        }
        result = await judge.judge_json(payload)
        score = _coerce_float(result.get("score"))
        reason = _clean_reason(result.get("reason"))
        if score is None:
            raise ValueError(f"Judge did not return a numeric score for {self.name}")
        if not reason:
            raise ValueError(f"Judge did not return a reason for {self.name}")
        return _MetricResult(1.0 if score >= 0.5 else 0.0, reason)


class RetrievalHitRateAtK:
    """Deterministic retrieval metric: whether any expected document id is in top-k."""

    def __init__(self, k: int = 5):
        self.k = k

    def score(
        self,
        retrieved_context_ids: list[str] | None = None,
        reference_context_ids: list[str] | None = None,
        **_: t.Any,
    ) -> _MetricResult:
        row_data = {
            "retrieved_context_ids": retrieved_context_ids,
            "reference_context_ids": reference_context_ids,
        }
        retrieved = list(row_data.get("retrieved_context_ids") or [])[: self.k]
        expected = set(row_data.get("reference_context_ids") or [])
        if not expected:
            return _MetricResult(None, "缺少 reference_context_ids，无法计算 HitRate@K。")
        hit = bool(set(retrieved) & expected)
        return _MetricResult(
            1.0 if hit else 0.0,
            f"HitRate@{self.k}: top-{self.k} 检索 ID 为 {retrieved}，标准 ID 为 {sorted(expected)}。",
        )

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        return self.score(
            retrieved_context_ids=row_data.get("retrieved_context_ids"),
            reference_context_ids=row_data.get("reference_context_ids"),
        )


class RetrievalMRR:
    """Deterministic retrieval metric: reciprocal rank of first expected document id."""

    def score(
        self,
        retrieved_context_ids: list[str] | None = None,
        reference_context_ids: list[str] | None = None,
        **_: t.Any,
    ) -> _MetricResult:
        retrieved = list(retrieved_context_ids or [])
        expected = set(reference_context_ids or [])
        if not expected:
            return _MetricResult(None, "缺少 reference_context_ids，无法计算 MRR。")
        for idx, doc_id in enumerate(retrieved, start=1):
            if doc_id in expected:
                return _MetricResult(
                    round(1.0 / idx, 4),
                    f"第一个命中的标准文档 ID 为 {doc_id!r}，位于第 {idx} 位。",
                )
        return _MetricResult(0.0, "retrieved_context_ids 中没有命中任何标准文档 ID。")

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        return self.score(
            retrieved_context_ids=row_data.get("retrieved_context_ids"),
            reference_context_ids=row_data.get("reference_context_ids"),
        )


class ToolCallAccuracyMetric:
    """Deterministic Agent metric comparing actual and expected tool calls."""

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        expected = list(row_data.get("reference_tool_calls") or [])
        actual = _extract_actual_tool_calls(row_data.get("user_input"))
        if not expected:
            return _MetricResult(None, "缺少 reference_tool_calls，无法计算工具调用准确度。")

        unmatched = list(actual)
        matched = 0
        for expected_call in expected:
            match_idx = _find_tool_call_match(expected_call, unmatched)
            if match_idx is not None:
                matched += 1
                unmatched.pop(match_idx)

        score = round(matched / len(expected), 4)
        return _MetricResult(
            score,
            f"期望工具调用 {len(expected)} 个，实际调用 {len(actual)} 个，完全匹配 {matched} 个。",
        )


class ArgumentCorrectnessMetric:
    """Deterministic Agent metric focused on arguments after the tool name matches."""

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        expected = list(row_data.get("reference_tool_calls") or [])
        actual = _extract_actual_tool_calls(row_data.get("user_input"))
        if not expected:
            return _MetricResult(None, "缺少 reference_tool_calls，无法计算参数正确性。")

        unmatched = list(actual)
        per_call_scores: list[float] = []
        matched_names = 0
        for expected_call in expected:
            match_idx, arg_score = _find_best_tool_name_match(expected_call, unmatched)
            if match_idx is not None:
                matched_names += 1
                per_call_scores.append(arg_score)
                unmatched.pop(match_idx)
            else:
                per_call_scores.append(0.0)

        score = round(sum(per_call_scores) / len(expected), 4)
        return _MetricResult(
            score,
            f"期望工具调用 {len(expected)} 个，找到同名实际调用 {matched_names} 个，参数平均匹配度 {score}。",
        )


class StepEfficiencyMetric:
    """Deterministic Agent metric penalizing missing or unnecessary tool steps."""

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        expected = list(row_data.get("reference_tool_calls") or [])
        actual = _extract_actual_tool_calls(row_data.get("user_input"))
        if not expected:
            return _MetricResult(None, "缺少 reference_tool_calls，无法计算步骤效率。")

        expected_count = len(expected)
        actual_count = len(actual)
        if actual_count == 0:
            return _MetricResult(0.0, f"期望 {expected_count} 个工具步骤，但实际没有调用工具。")
        if actual_count == expected_count:
            score = 1.0
        elif actual_count > expected_count:
            score = expected_count / actual_count
        else:
            score = actual_count / expected_count
        score = round(score, 4)
        return _MetricResult(
            score,
            f"期望工具步骤 {expected_count} 个，实际工具步骤 {actual_count} 个；步骤数量越接近期望越高分。",
        )


class ExactMatchMetric:
    """确定性匹配指标：不调用大模型，按等值/包含/正则比对字段，命中得 1 分否则 0 分。

    config 约定：
    - field: 待比对字段名，默认 response（可由自定义解析器抽取，如 demandType）
    - expected_field: 数据集中期望值字段名，默认 reference；与 expected_value 二选一
    - expected_value: 固定期望值（不依赖数据集字段时使用）
    - mode: exact（等值，默认）/ contains（包含）/ regex（正则匹配）
    - case_sensitive: 是否区分大小写，默认 False
    - strip_whitespace: 是否先去除首尾空白，默认 True
    """

    MODES = ("exact", "contains", "regex")
    MODE_LABELS = {"exact": "等值", "contains": "包含", "regex": "正则"}

    def __init__(self, config: dict | None = None):
        config = config or {}
        self.field = str(config.get("field") or "response").strip()
        self.expected_field = str(config.get("expected_field") or "").strip()
        self.expected_value = config.get("expected_value")
        if not self.expected_field and self.expected_value is None:
            self.expected_field = "reference"
        mode = str(config.get("mode") or "exact").strip()
        self.mode = mode if mode in self.MODES else "exact"
        self.case_sensitive = bool(config.get("case_sensitive", False))
        self.strip_whitespace = bool(config.get("strip_whitespace", True))
        self.required_fields = [self.field]
        if self.expected_field:
            self.required_fields.append(self.expected_field)

    @classmethod
    def _to_text(cls, value: t.Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, (list, dict)):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        return str(value)

    def _normalize(self, value: t.Any) -> str:
        text = self._to_text(value)
        if self.strip_whitespace:
            text = text.strip()
        if not self.case_sensitive:
            text = text.lower()
        return text

    def score(self, actual: t.Any, expected: t.Any) -> _MetricResult:
        label = self.MODE_LABELS.get(self.mode, self.mode)
        actual_text = self._to_text(actual)
        expected_text = self._to_text(expected)
        if actual is None or actual_text == "":
            return _MetricResult(None, f"缺少待比对字段 {self.field} 的值，无法计算匹配度。")
        if expected is None or expected_text == "":
            target = self.expected_field or "expected_value"
            return _MetricResult(None, f"缺少期望值（{target}），无法计算匹配度。")

        normalized_actual = self._normalize(actual_text)
        normalized_expected = self._normalize(expected_text)

        if self.mode == "contains":
            matched = normalized_expected in normalized_actual
            detail = f"期望值是否包含在 {self.field} 中"
        elif self.mode == "regex":
            try:
                flags = 0 if self.case_sensitive else re.IGNORECASE
                matched = re.search(expected_text, actual_text, flags) is not None
            except re.error as exc:
                return _MetricResult(None, f"期望值不是合法正则: {exc}")
            detail = f"期望正则是否匹配 {self.field}"
        else:
            matched = normalized_actual == normalized_expected
            detail = f"{self.field} 是否等于期望值"

        score = 1.0 if matched else 0.0
        reason = (
            f"{detail}：{'通过' if matched else '不通过'}。"
            f"实际值={actual_text[:200]!r}，期望值={expected_text[:200]!r}，匹配模式={label}。"
        )
        return _MetricResult(score, reason)

    async def ascore(self, row_data: dict[str, t.Any], _judge: OpenAIJudgeClient) -> _MetricResult:
        # endpoint 模式：实际值只取接口解析结果，绝不回退到数据集同名列，
        # 否则“模型没解析出字段”会退化成拿数据集里的值自己跟自己比而假通过。
        endpoint_trace = row_data.get("_endpoint_trace")
        if endpoint_trace is not None:
            extracted = endpoint_trace.get("extracted_fields") or {}
            actual = extracted.get(self.field)
        else:
            actual = row_data.get(self.field)

        # 期望值取数据集原始行：模型解析字段与数据集列同名时也能正确区分来源。
        dataset_data = row_data.get("_dataset_data")
        if self.expected_field:
            if isinstance(dataset_data, dict) and self.expected_field in dataset_data:
                expected = dataset_data.get(self.expected_field)
            else:
                expected = row_data.get(self.expected_field)
        else:
            expected = self.expected_value
        return self.score(actual, expected)


def build_metric(
    metric_def,
    llm=None,
    prompt_override: str | None = None,
    scenario_metric=None,
) -> tuple[str, t.Any]:
    """
    Instantiate a metric executor from a MetricDefinition database row.

    The default path is native and OpenAI-compatible. This keeps the platform
    independent from third-party metric internals while still supporting configurable judge
    prompts and deterministic retrieval metrics.
    """
    metric_type: str = metric_def.metric_type
    config: dict = metric_def.config or {}

    spec = get_llm_metric_spec(metric_type, metric_def.name)
    if spec:
        return (
            "llm",
            NativeBuiltinLLMMetric(
                metric_def,
                spec,
                prompt_override=prompt_override,
                pass_threshold=getattr(scenario_metric, "pass_threshold", None),
                weight=getattr(scenario_metric, "weight", None),
            ),
        )

    if metric_type == "code_retrieval_hit_rate":
        return ("simple", RetrievalHitRateAtK(k=int(config.get("k", 5))))

    if metric_type == "code_retrieval_mrr":
        return ("simple", RetrievalMRR())

    if metric_type == "builtin_tool_call_accuracy":
        return ("simple", ToolCallAccuracyMetric())

    if metric_type == "builtin_argument_correctness":
        return ("simple", ArgumentCorrectnessMetric())

    if metric_type == "builtin_step_efficiency":
        return ("simple", StepEfficiencyMetric())

    if metric_type == "exact_match":
        return ("simple", ExactMatchMetric(config))

    if metric_type in PROMPT_METRIC_TYPES:
        return (
            KIND_LLM,
            NativePromptMetric(
                metric_def,
                mode=metric_type,
                prompt_override=prompt_override,
                pass_threshold=getattr(scenario_metric, "pass_threshold", None),
                weight=getattr(scenario_metric, "weight", None),
            ),
        )

    raise ValueError(f"Unknown metric_type: {metric_type!r}")


def metric_needs_llm(metric_def) -> bool:
    """Whether this metric requires a Judge LLM call (vs. local deterministic scoring)."""

    # 分类统一由 app.core.metric_kinds 决定，无法识别的类型按需要 LLM 处理
    return classify_metric(metric_def.metric_type, getattr(metric_def, "name", None)) != KIND_SIMPLE


def scenario_needs_llm(scenario) -> bool:
    """Whether a scenario contains at least one LLM-based metric."""

    for scenario_metric in getattr(scenario, "metrics", None) or []:
        if metric_needs_llm(scenario_metric.metric_definition):
            return True
    return False


def get_metric_prompt_template(metric_def, prompt_override: str | None = None) -> str:
    """Return the business-owned prompt text used by a configurable metric."""
    # 确定性匹配指标不使用提示词，避免把指标说明当成提示词展示或诊断
    if getattr(metric_def, "metric_type", None) == "exact_match":
        return ""
    config = metric_def.config or {}
    override = (prompt_override or "").strip()
    if override:
        return override
    if metric_def.metric_type == "aspect_critic":
        return str(config.get("definition") or config.get("description") or metric_def.display_name or "")
    return str(config.get("prompt") or config.get("definition") or config.get("description") or "")


def build_template_context(
    row_data: dict[str, t.Any],
    endpoint_trace: dict[str, t.Any] | None,
    metric_def,
    scenario_metric=None,
) -> dict[str, t.Any]:
    """Build the unified variable context available to Judge prompt templates."""

    dataset_data = row_data.get("_dataset_data")
    dataset = _public_row_data(dataset_data if isinstance(dataset_data, dict) else row_data)
    endpoint_trace = endpoint_trace or {}
    extracted_fields = endpoint_trace.get("extracted_fields") or {}
    endpoint: dict[str, t.Any] = dict(extracted_fields if isinstance(extracted_fields, dict) else {})
    for key in ("raw_response", "status_code", "latency_ms", "request_body", "mapping_errors"):
        if key in endpoint_trace:
            endpoint[key] = endpoint_trace.get(key)

    metric_config = getattr(metric_def, "config", None) or {}
    metric = {
        "id": getattr(metric_def, "id", None),
        "name": getattr(metric_def, "name", None),
        "display_name": getattr(metric_def, "display_name", None),
        "metric_type": getattr(metric_def, "metric_type", None),
        "description": metric_config.get("description"),
        "score_range": _metric_score_range(metric_def),
        "pass_threshold": getattr(scenario_metric, "pass_threshold", None),
        "weight": getattr(scenario_metric, "weight", None),
        "required_fields": getattr(metric_def, "required_fields", None) or metric_config.get("required_fields"),
    }
    flat = _public_row_data(row_data)
    flat.update(endpoint)
    return {
        **flat,
        "dataset": dataset,
        "endpoint": endpoint,
        "metric": metric,
    }


def diagnose_metric_prompt(
    metric_def,
    row_data: dict[str, t.Any],
    prompt_override: str | None = None,
    scenario_metric=None,
    evaluation_mode: str | None = None,
) -> list[str]:
    """Find common conflicts between metric type, business prompt and sample fields."""
    warnings: list[str] = []
    metric_type = metric_def.metric_type
    template = get_metric_prompt_template(metric_def, prompt_override)
    normalized = template.replace("～", "~")

    if metric_type == "exact_match":
        config = metric_def.config or {}
        field = str(config.get("field") or "response").strip()
        expected_field = str(config.get("expected_field") or "").strip()
        expected_value = config.get("expected_value")
        dataset_data = row_data.get("_dataset_data")
        endpoint_trace = row_data.get("_endpoint_trace")

        if expected_field:
            # 期望值始终看数据集原始行，不能被接口解析的同名字段盖掉
            expected_sample = (
                dataset_data.get(expected_field)
                if isinstance(dataset_data, dict)
                else row_data.get(expected_field)
            )
            if not expected_sample:
                warnings.append(
                    f"确定性匹配指标 [{metric_def.display_name}] 的期望值字段 {expected_field} 在当前样本为空，该条无法评分。"
                )
        elif expected_value in (None, ""):
            if not row_data.get("reference"):
                warnings.append(
                    f"确定性匹配指标 [{metric_def.display_name}] 未配置期望值字段或固定期望值，且当前样本没有 reference，该条无法评分。"
                )

        # endpoint 模式：待比对字段只看接口解析结果，缺失时不能退回数据集同名列
        actual_sample = (
            (endpoint_trace.get("extracted_fields") or {}).get(field)
            if endpoint_trace is not None
            else row_data.get(field)
        )
        if not actual_sample:
            warnings.append(
                f"确定性匹配指标 [{metric_def.display_name}] 的待比对字段 {field} 在当前样本为空，"
                "请检查响应字段映射或自定义解析器是否正确抽取该字段。"
            )
        if (prompt_override or "").strip():
            warnings.append(
                f"确定性匹配指标 [{metric_def.display_name}] 不调用大模型，业务提示词对该指标无效，实际不会生效。"
            )
        return warnings

    if metric_type == "aspect_critic" and _DECIMAL_SCORE_RANGE_RE.search(normalized):
        warnings.append(
            f"指标 [{metric_def.display_name}] 是 0/1 判断(aspect_critic)，但业务规则中出现连续分或分档区间。"
            "建议改为 numeric 指标，或把业务规则改成严格返回 0/1。"
        )
    if metric_type == "numeric" and _BINARY_SCORE_RE.search(normalized) and not _DECIMAL_SCORE_RANGE_RE.search(normalized):
        warnings.append(
            f"指标 [{metric_def.display_name}] 是数值评分(numeric)，但业务规则看起来要求 0/1。"
            "建议改为 aspect_critic，或明确允许 0~1 连续分。"
        )
    if metric_type == "discrete" and _DECIMAL_SCORE_RANGE_RE.search(normalized):
        warnings.append(
            f"指标 [{metric_def.display_name}] 是标签判断(discrete)，但业务规则中出现数值分档。"
            "建议改为 numeric，或把 allowed_values 的每个标签判定条件写清楚。"
        )

    context = build_template_context(
        row_data,
        row_data.get("_endpoint_trace"),
        metric_def,
        scenario_metric,
    )
    for field in sorted(extract_prompt_variables(template)):
        if field.startswith("endpoint.") and evaluation_mode != "endpoint":
            warnings.append(
                f"指标 [{metric_def.display_name}] 的业务提示词引用了 {{{field}}}，但当前是已有结果评测模式，接口变量不可用。"
            )
            continue
        found, value = resolve_prompt_variable(context, field)
        if value is None or value == "" or value == [] or value == {}:
            warnings.append(
                f"指标 [{metric_def.display_name}] 的业务提示词引用了 {{{field}}}，但当前样本没有该字段或字段为空。"
            )
    return warnings


async def run_evaluation(task_id: int, session_factory) -> None:
    """
    Execute a full evaluation run for the given EvalTask.

    Designed to be launched with ``asyncio.create_task(...)`` from the API
    endpoint. ``session_factory`` is the sync ``SessionLocal`` class, so the
    background runner opens its own session.
    """
    from app.core.prompt_injection import resolve_prompt_content
    from app.models.dataset import DatasetRow
    from app.models.evaluation import EvalTask
    from app.models.metric_definition import MetricDefinition
    from app.models.scenario import ScenarioMetric

    db = session_factory()

    def _log(task_obj, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}\n"
        task_obj.logs = (task_obj.logs or "") + line
        logger.info(msg)

    def _log_metric_probe(task_obj, metric_name: str, metric_instance: t.Any, row_data: dict) -> None:
        """确定性匹配类指标的取值埋点：字段名、实际值、期望值、归一化配置。"""

        field = getattr(metric_instance, "field", None)
        if not field:
            return
        expected_field = getattr(metric_instance, "expected_field", None)
        endpoint_trace = row_data.get("_endpoint_trace")
        if endpoint_trace is not None:
            actual = (endpoint_trace.get("extracted_fields") or {}).get(field)
            actual_source = "接口解析"
        else:
            actual = row_data.get(field)
            actual_source = "样本数据"
        dataset_data = row_data.get("_dataset_data")
        if expected_field and isinstance(dataset_data, dict) and expected_field in dataset_data:
            expected = dataset_data.get(expected_field)
            expected_source = "数据集原始"
        else:
            expected = row_data.get(expected_field) if expected_field else None
            expected_source = "固定值/样本数据"
        _log(
            task_obj,
            f"    [确定性匹配] 待比对字段 {field} = {_preview(actual)} ({actual_source})",
        )
        _log(
            task_obj,
            f"    [确定性匹配] 期望值字段 {expected_field or '(未配置)'} = "
            f"{_preview(expected)} ({expected_source})",
        )
        settings = {
            attr: getattr(metric_instance, attr)
            for attr in ("mode", "case_sensitive", "strip_whitespace")
            if hasattr(metric_instance, attr)
        }
        if settings:
            _log(
                task_obj,
                "    [确定性匹配] 配置: "
                + ", ".join(f"{key}={value}" for key, value in settings.items()),
            )

    def _preview(value: t.Any, limit: int = 4000) -> str:
        """单行预览字段值：换行转成 \\n，超长截断并标注总长度。"""

        if isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = str(value)
        text = text.replace("\r", " ").replace("\n", "\\n")
        if len(text) > limit:
            return f"{text[:limit]}… (共 {len(text)} 字符)"
        return text

    try:
        task = db.query(EvalTask).get(task_id)
        if task is None:
            logger.error("EvalTask %d not found -- aborting", task_id)
            return

        dataset = task.dataset
        scenario = task.scenario
        scenario_snapshot = task.scenario_snapshot or {}
        llm_config = task.llm_config
        evaluation_mode = task.evaluation_mode or "offline"
        prompt_content = (
            resolve_prompt_content(db, task.prompt_injection)
            if evaluation_mode == "endpoint"
            else None
        )

        scenario_metrics = snapshot_to_scenario_metrics(scenario_snapshot)
        if not scenario_metrics:
            scenario_metrics = (
                db.query(ScenarioMetric)
                .filter(ScenarioMetric.scenario_id == scenario.id)
                .all()
            )
            for sm in scenario_metrics:
                _ = sm.metric_definition

        dataset_rows: list[DatasetRow] = (
            db.query(DatasetRow)
            .filter(DatasetRow.dataset_id == dataset.id)
            .order_by(DatasetRow.row_index)
            .all()
        )
        if task.row_ids:
            # 指定行 id 可以离散、乱序；执行仍按数据集原有顺序，报告行号保持一致
            wanted = {int(value) for value in task.row_ids}
            available = len(dataset_rows)
            dataset_rows = [row for row in dataset_rows if row.id in wanted]
            _log(
                task,
                f"── 评测范围: 指定 {len(wanted)} 个行 id，命中 {len(dataset_rows)} 行"
                f"（数据集共 {available} 行）──",
            )
            if len(dataset_rows) < len(wanted):
                _log(
                    task,
                    f"  ⚠ {len(wanted) - len(dataset_rows)} 个指定 id 不存在，已忽略",
                )
        total_rows = len(dataset_rows)
        if total_rows == 0:
            task.status = "failed"
            task.total_rows = 0
            task.completed_rows = 0
            task.progress = 0.0
            task.started_at = datetime.now(timezone.utc)
            _log(task, "✗ 数据集没有数据行")
            db.commit()
            raise RuntimeError(f"Dataset {dataset.id} has no rows")

        task.status = "running"
        task.total_rows = total_rows
        task.completed_rows = 0
        task.progress = 0.0
        task.started_at = datetime.now(timezone.utc)
        _log(task, "========== 评测任务启动 ==========")
        _log(task, f"任务: {task.name} (ID={task_id})")
        _log(task, f"数据集: {dataset.name} ({total_rows} 条)")
        _log(task, f"场景: {scenario_snapshot.get('name') or scenario.name}")
        _log(task, f"评测模式: {'接口实时评测' if evaluation_mode == 'endpoint' else '已有结果评测'}")
        _log(task, f"指标数: {len(scenario_metrics)} 个")
        _log(task, f"进度: 0/{total_rows} (0%)")
        db.commit()

        metrics: list[tuple[str, t.Any, ScenarioMetric]] = []
        llm_metric_count = 0
        for sm in scenario_metrics:
            metric_def: MetricDefinition = sm.metric_definition
            try:
                kind, metric_instance = build_metric(
                    metric_def,
                    prompt_override=getattr(sm, "prompt_override", None),
                    scenario_metric=sm,
                )
                metrics.append((metric_def.name, metric_instance, sm))
                if kind == "llm":
                    llm_metric_count += 1
                _log(task, f"✓ 指标 [{metric_def.display_name}] 构建成功 (类型: {kind})")
            except Exception as exc:
                _log(task, f"✗ 指标 [{metric_def.display_name}] 构建失败: {exc}")

        if not metrics:
            _log(task, "✗ 错误: 没有任何指标构建成功，无法执行评测")
            db.commit()
            raise RuntimeError("No metrics could be built for this scenario")

        # 只有当场景里存在 LLM 类指标时才需要 Judge 客户端
        needs_llm = llm_metric_count > 0
        if needs_llm and llm_config is None:
            _log(task, "✗ 错误: 场景包含需要 Judge 模型的指标，但没有配置 LLM")
            db.commit()
            raise RuntimeError("Scenario requires a Judge LLM config")

        if needs_llm:
            _log(task, f"评判 LLM: {llm_config.model_name} @ {llm_config.api_base_url}")
            _log(task, "正在构建原生评判 LLM 客户端...")
            db.commit()
            judge_client = OpenAIJudgeClient(llm_config)
            _log(task, "✓ 评判 LLM 客户端构建成功")
        else:
            _log(task, "当前场景全部为确定性指标，不调用 Judge 模型")
            judge_client = None
        db.commit()

        _log(task, f"========== 开始逐行评测 ({total_rows} 条) ==========")
        db.commit()

        all_row_scores: list[dict[str, t.Any]] = []

        for idx, dataset_row in enumerate(dataset_rows):
            db.refresh(task)
            if task.status == "cancelled":
                _log(task, f"⚠ 用户取消评测，已完成 {idx}/{total_rows} 行")
                db.commit()
                break

            row_start = time.time()
            base_row_data: dict = dict(dataset_row.data or {})
            row_data: dict = {**base_row_data, "_dataset_data": base_row_data}
            endpoint_trace: dict[str, t.Any] | None = None
            metric_scores: dict[str, t.Any] = {}
            row_error: str | None = None

            user_input_preview = str(row_data.get("user_input", ""))[:200]
            _log(task, f"── 行 #{idx + 1}/{total_rows}: {user_input_preview}...")
            db.commit()

            if evaluation_mode == "endpoint":
                try:
                    _log(task, "  ▸ 调用被测业务接口...")
                    db.commit()
                    # 提示词只参与请求渲染；input_snapshot 仍保存原始数据集行
                    invoke_data = dict(base_row_data)
                    if prompt_content is not None:
                        invoke_data["__prompt__"] = prompt_content
                    response_payload = await invoke_endpoint(
                        invoke_data,
                        task.target_config or {},
                    )
                    extract_debug: dict[str, t.Any] = {}
                    extracted_fields, mapping_errors = extract_eval_fields(
                        response_payload,
                        task.response_mapping or {},
                        trace=extract_debug,
                    )
                    endpoint_trace = {
                        "status": "success",
                        "status_code": response_payload.get("status_code"),
                        "latency_ms": response_payload.get("latency_ms"),
                        "request_body": response_payload.get("request_body"),
                        "raw_response": response_payload.get("raw_response"),
                        "extracted_fields": extracted_fields,
                        "mapping_errors": mapping_errors,
                        "usage": response_payload.get("usage"),
                    }
                    row_data = {
                        **base_row_data,
                        **extracted_fields,
                        "_dataset_data": base_row_data,
                        "_endpoint_trace": endpoint_trace,
                    }
                    if task.result_save_mode == "write_back" and extracted_fields:
                        dataset_row.data = {**(dataset_row.data or {}), **extracted_fields}
                        _ensure_dataset_schema_fields(dataset, extracted_fields)
                    missing_fields = _missing_fields_for_metrics(row_data, metrics)
                    if missing_fields:
                        row_error = f"字段缺失导致无法完整评分: {', '.join(missing_fields)}"
                    raw_response_text = str(response_payload.get("raw_response") or "")
                    _log(
                        task,
                        "  ── 接口响应 ── "
                        f"HTTP {response_payload.get('status_code')} · "
                        f"{response_payload.get('latency_ms')}ms · "
                        f"原始响应 {len(raw_response_text)} 字符",
                    )
                    if extracted_fields:
                        for field_name, field_value in extracted_fields.items():
                            _log(task, f"  · {field_name} = {_preview(field_value)}")
                    else:
                        _log(task, "  · 未提取到任何字段，请检查响应字段路径或自定义解析器")
                    if raw_response_text.strip():
                        _log(task, f"  · 响应原文 = {_preview(raw_response_text, limit=8000)}")
                    _log(
                        task,
                        "  · [埋点] 字段配置: response_path="
                        f"{extract_debug.get('response_path')} · custom_parser="
                        f"{extract_debug.get('custom_parser') or '无'} · "
                        f"响应已解析为对象={extract_debug.get('parsed_is_dict')}",
                    )
                    path_hits = extract_debug.get("path_hits") or {}
                    if path_hits:
                        _log(
                            task,
                            "  · [埋点] 路径命中: "
                            + ", ".join(
                                f"{name}={'命中' if hit else '未命中'}" for name, hit in path_hits.items()
                            ),
                        )
                    if extract_debug.get("custom_parser"):
                        _log(
                            task,
                            f"  · [埋点] 解析器 {extract_debug.get('custom_parser')}: "
                            f"{extract_debug.get('parser_status')} · "
                            f"产出字段={extract_debug.get('parser_output_fields')}",
                        )
                        _log(
                            task,
                            f"    解析器入参 response = {_preview(extract_debug.get('parser_input_response_preview'), limit=600)}",
                        )
                        _log(
                            task,
                            f"    解析器入参 raw_text  = {_preview(extract_debug.get('parser_input_raw_preview'), limit=600)}",
                        )
                        if extract_debug.get("parser_dropped_keys"):
                            _log(
                                task,
                                f"    ⚠ 解析器产出的畸形字段已丢弃: {extract_debug['parser_dropped_keys']}",
                            )
                    if mapping_errors:
                        _log(task, f"  ⚠ 字段映射提示: {mapping_errors}")
                    if row_error:
                        _log(
                            task,
                            f"  ✗ {row_error}；"
                            f"接口响应中可用的字段: {', '.join(extracted_fields.keys()) or '无'}",
                        )
                        _log(
                            task,
                            "    ↳ 需由接口响应产出的字段，请配置响应字段映射或自定义解析器；"
                            "数据集字段请确认数据集里确实存在该列",
                        )
                    db.commit()
                except Exception as exc:
                    row_error = f"接口调用失败: {str(exc)[:4000]}"
                    endpoint_trace = {
                        "status": "error",
                        "error": row_error,
                    }
                    for metric_name, _metric_instance, _sm in metrics:
                        metric_scores[metric_name] = {"score": None, "reason": row_error}
                    _log(task, f"  ✗ {row_error}")
                    db.commit()

            _log(task, f"  ── 评测指标 ({len(metrics)} 项) ──")
            db.commit()

            for metric_name, metric_instance, _sm in metrics:
                if row_error and metric_scores.get(metric_name):
                    continue
                db.refresh(task)
                if task.status == "cancelled":
                    _log(task, f"⚠ 用户取消评测，当前行停止在指标 [{metric_name}]")
                    db.commit()
                    break

                _log(task, f"  ▸ 评测指标 [{metric_name}]...")
                _log_metric_probe(task, metric_name, metric_instance, row_data)
                db.commit()
                try:
                    result = await metric_instance.ascore(row_data, judge_client)
                    val = result.value
                    if isinstance(val, (int, float)):
                        val = round(float(val), 4)
                    reason = str(result.reason or "")[:4000]
                    metric_scores[metric_name] = {"score": val, "reason": reason}
                    if val is None:
                        _log(task, f"  ✗ [{metric_name}] 无法评分: {reason}")
                        compared_field = getattr(metric_instance, "field", None)
                        if compared_field:
                            _log(
                                task,
                                f"    待比对字段 {compared_field} 当前值 = "
                                f"{_preview(row_data.get(compared_field))}",
                            )
                    else:
                        _log(task, f"  ✓ [{metric_name}] = {val}")
                except Exception as exc:
                    metric_scores[metric_name] = {"score": None, "reason": str(exc)[:4000]}
                    _log(task, f"  ✗ [{metric_name}] 失败: {str(exc)}")
                db.commit()
                await asyncio.sleep(0)

            db.refresh(task)
            if task.status == "cancelled":
                _log(task, f"⚠ 用户取消评测，已完成 {idx}/{total_rows} 行")
                db.commit()
                break

            is_pass = _determine_pass(metric_scores, metrics, row_error)
            execution_time_ms = int((time.time() - row_start) * 1000)

            _persist_row_result(
                db,
                task,
                dataset_row,
                metric_scores,
                row_error,
                is_pass,
                execution_time_ms,
                endpoint_trace=endpoint_trace,
                input_snapshot=dict(base_row_data),
            )

            task.completed_rows = idx + 1
            task.progress = round((idx + 1) / total_rows, 4)

            status_icon = "✗ 错误" if row_error else ("✓ 通过" if is_pass else "✗ 不通过")
            _log(task, f"  → 结果: {status_icon} ({execution_time_ms}ms)")
            _log(
                task,
                f"  → 进度: {task.completed_rows}/{total_rows} ({round(task.progress * 100, 1)}%)",
            )
            db.commit()

            all_row_scores.append(metric_scores)
            await asyncio.sleep(0)

        db.refresh(task)
        if task.status == "cancelled":
            _log(task, "========== 评测已取消 ==========")
            task.finished_at = datetime.now(timezone.utc)
            db.commit()
        else:
            _log(task, "========== 计算汇总统计 ==========")
            db.commit()
            summary_scores = _compute_summary_scores(all_row_scores, metrics)
            task.status = "completed"
            task.finished_at = datetime.now(timezone.utc)
            task.summary_scores = summary_scores
            task.progress = 1.0

            pass_count = sum(1 for s in all_row_scores if _determine_pass(s, metrics))
            _log(task, f"通过: {pass_count}/{total_rows} ({round(pass_count / total_rows * 100, 1)}%)")
            for m_name, info in summary_scores.items():
                mean = info.get("mean")
                pr = info.get("pass_rate")
                _log(task, f"  {m_name}: 均值={mean}, 通过率={pr}")
            _log(task, "========== 评测完成 ==========")
            db.commit()

    except Exception as exc:
        logger.exception("Evaluation failed for task %d", task_id)
        try:
            db.rollback()
            task = db.query(EvalTask).get(task_id)
            if task is not None:
                task.status = "failed"
                task.error_message = str(exc)[:2000]
                task.finished_at = datetime.now(timezone.utc)
                _log(task, f"✗✗✗ 评测失败: {str(exc)[:500]}")
                _log(task, "========== 评测异常终止 ==========")
                db.commit()
        except Exception:
            logger.exception("Failed to persist error status for task %d", task_id)
    finally:
        db.close()


def _persist_row_result(
    db,
    task,
    dataset_row,
    metric_scores: dict,
    error: str | None,
    is_pass: bool,
    execution_time_ms: int,
    endpoint_trace: dict | None = None,
    input_snapshot: dict | None = None,
) -> None:
    """Create an EvalRowResult and add it to the session (caller commits)."""
    from app.models.evaluation import EvalRowResult

    row_result = EvalRowResult(
        eval_task_id=task.id,
        dataset_row_id=dataset_row.id,
        row_index=dataset_row.row_index,
        metric_scores=metric_scores,
        endpoint_trace=endpoint_trace,
        input_snapshot=input_snapshot,
        is_pass=is_pass,
        execution_time_ms=execution_time_ms,
        error=error,
    )
    db.add(row_result)


def _missing_fields_for_metrics(row_data: dict, metrics: list) -> list[str]:
    missing_fields: set[str] = set()
    fields_to_check: set[str] = set()
    dataset_data = row_data.get("_dataset_data")
    endpoint_trace = row_data.get("_endpoint_trace")
    for _metric_name, metric_instance, _scenario_metric in metrics:
        expected_field = getattr(metric_instance, "expected_field", None)
        field = getattr(metric_instance, "field", None)
        for name in getattr(metric_instance, "required_fields", []) or []:
            # 两个判断独立：字段名与期望值字段同名时都要检查
            if name == field and endpoint_trace is not None:
                # endpoint 模式待比对字段只看接口解析结果，不能回退顶层同名数据集列
                if not (endpoint_trace.get("extracted_fields") or {}).get(name):
                    missing_fields.add(name)
            if name == expected_field:
                # 期望值字段看数据集原始行
                if not isinstance(dataset_data, dict) or not dataset_data.get(name):
                    missing_fields.add(name)
            if name != field and name != expected_field:
                fields_to_check.add(name)
    missing_fields.update(_missing_required_fields(row_data, sorted(fields_to_check)))
    return sorted(missing_fields)


def _ensure_dataset_schema_fields(dataset, extracted_fields: dict[str, t.Any]) -> None:
    existing_schema = list(dataset.field_schema or [])
    existing_names = {field.get("name") for field in existing_schema if isinstance(field, dict)}
    for field_name, value in extracted_fields.items():
        if field_name in existing_names:
            continue
        existing_schema.append(
            {
                "name": field_name,
                "type": _infer_schema_type(value),
                "required": False,
                "description": "接口实时评测回写字段",
            }
        )
    dataset.field_schema = existing_schema


def _infer_schema_type(value: t.Any) -> str:
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "json"
    if isinstance(value, (int, float)):
        return "number"
    return "text"


def _determine_pass(metric_scores: dict, metrics: list, row_error: str | None = None) -> bool:
    """
    Determine whether a row passes based on per-metric pass_threshold.

    A row passes when all metrics that have a defined threshold meet or exceed
    that threshold. Metrics with errors (score=None) cause failure.

    Row-level errors (e.g. endpoint invocation failed) always fail, and when no
    threshold is configured at all, every metric must produce a real score --
    otherwise an unscored row would silently count as passed.
    """
    if row_error:
        return False

    has_threshold = False
    for metric_name, _metric_instance, scenario_metric in metrics:
        threshold = scenario_metric.pass_threshold
        if threshold is None:
            continue
        has_threshold = True
        raw = metric_scores.get(metric_name)
        if raw is None:
            return False
        score = raw.get("score") if isinstance(raw, dict) else raw
        if score is None:
            return False
        if isinstance(score, str):
            numeric_score = 1.0 if score.lower() in ("pass", "yes", "true", "1") else 0.0
        else:
            numeric_score = float(score)
        if numeric_score < threshold:
            return False

    if has_threshold:
        return True

    # 没有配置任何阈值时：每个指标都要拿到有效分数且大于 0，
    # 否则“接口失败（None）”或“确定性不匹配（0）”都会被判成通过
    if not metrics:
        return False
    for metric_name, _metric_instance, _scenario_metric in metrics:
        raw = metric_scores.get(metric_name)
        score = raw.get("score") if isinstance(raw, dict) else raw
        if score is None:
            return False
        if isinstance(score, str):
            if score.lower() not in ("pass", "yes", "true", "1"):
                return False
        elif float(score) <= 0:
            return False
    return True


def _compute_summary_scores(all_row_scores: list[dict[str, t.Any]], metrics: list) -> dict:
    """
    Compute per-metric aggregate statistics across all evaluated rows.

    Returns a dict like:
    {
        "faithfulness": {
            "mean": 0.85, "min": 0.6, "max": 1.0,
            "pass_rate": 0.9, "count": 10, "error_count": 0
        }
    }
    """
    thresholds = {name: sm.pass_threshold for name, _, sm in metrics}
    summary: dict = {}

    for metric_name, _, _ in metrics:
        numeric_values: list[float] = []
        error_count = 0

        for row_scores in all_row_scores:
            raw = row_scores.get(metric_name)
            if raw is None:
                error_count += 1
                continue
            score = raw.get("score") if isinstance(raw, dict) else raw
            if score is None:
                error_count += 1
                continue
            if isinstance(score, str):
                numeric_values.append(
                    1.0 if score.lower() in ("pass", "yes", "true", "1") else 0.0
                )
            else:
                numeric_values.append(float(score))

        if numeric_values:
            mean_val = sum(numeric_values) / len(numeric_values)
            min_val = min(numeric_values)
            max_val = max(numeric_values)

            threshold = thresholds.get(metric_name)
            effective_threshold = threshold if threshold is not None else DEFAULT_SUMMARY_PASS_THRESHOLD
            pass_count = sum(1 for v in numeric_values if v >= effective_threshold)
            pass_rate = pass_count / len(numeric_values)
        else:
            mean_val = None
            min_val = None
            max_val = None
            pass_rate = None

        summary[metric_name] = {
            "mean": round(mean_val, 4) if mean_val is not None else None,
            "min": round(min_val, 4) if min_val is not None else None,
            "max": round(max_val, 4) if max_val is not None else None,
            "pass_rate": round(pass_rate, 4) if pass_rate is not None else None,
            "pass_threshold": thresholds.get(metric_name),
            "effective_pass_threshold": (
                thresholds.get(metric_name)
                if thresholds.get(metric_name) is not None
                else DEFAULT_SUMMARY_PASS_THRESHOLD
            ),
            "count": len(numeric_values),
            "error_count": error_count,
        }

    return summary


def _parse_json_object(content: str) -> dict[str, t.Any]:
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        match = _JSON_OBJECT_RE.search(content)
        if not match:
            raise ValueError(f"Judge response is not JSON: {content[:200]}")
        parsed = json.loads(match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("Judge response JSON must be an object")
    return parsed


def _coerce_float(value: t.Any) -> float | None:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            return float(match.group(0))
    return None


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _clean_reason(value: t.Any) -> str:
    if value is None:
        return ""
    reason = str(value).strip()
    return reason[:800]


def _missing_required_fields(row_data: dict[str, t.Any], required_fields: list[str]) -> list[str]:
    missing: list[str] = []
    for field in required_fields:
        value = row_data.get(field)
        if value is None or value == "" or value == [] or value == {}:
            missing.append(field)
    return missing


def _public_row_data(row_data: dict[str, t.Any]) -> dict[str, t.Any]:
    return {
        key: value
        for key, value in (row_data or {}).items()
        if not str(key).startswith("_")
    }


def _metric_score_range(metric_def) -> str | None:
    config = getattr(metric_def, "config", None) or {}
    metric_type = getattr(metric_def, "metric_type", "")
    if metric_type == "numeric":
        allowed = config.get("allowed_values") or [0, 1]
        if isinstance(allowed, list) and len(allowed) >= 2:
            return f"{allowed[0]} 到 {allowed[1]}"
    if metric_type == "discrete":
        allowed = config.get("allowed_values") or ["pass", "fail"]
        return " / ".join(str(item) for item in allowed)
    if metric_type in {"aspect_critic", "exact_match"}:
        return "0 或 1"
    return "0 到 1"


def _excluded_sample_fields(referenced_fields: set[str]) -> set[str]:
    excluded: set[str] = set()
    for field in referenced_fields:
        if "." not in field:
            excluded.add(field)
            continue
        namespace, name = field.split(".", 1)
        if namespace in {"dataset", "endpoint"} and name:
            excluded.add(name)
    return excluded


def _render_custom_prompt_and_sample(
    prompt_template: str,
    row_data: dict[str, t.Any],
    metric_def=None,
    scenario_metric=None,
) -> tuple[str, dict[str, t.Any]]:
    """Render a custom Judge prompt and omit embedded fields from sample.

    Custom metric prompts often contain variables such as ``{user_input}``,
    ``{reference}`` and ``{response}``. After rendering, those field values are
    already part of the business prompt, so sending them again in ``sample``
    makes the raw Judge Prompt noisy and can confuse the expected judging
    source of truth. Non-referenced fields are still kept in ``sample`` as
    useful structured context.
    """

    referenced_fields = extract_prompt_variables(prompt_template)
    context = build_template_context(
        row_data,
        row_data.get("_endpoint_trace"),
        metric_def,
        scenario_metric,
    )
    prompt = render_prompt(prompt_template, context)
    return prompt, _sample_payload(row_data, exclude_fields=_excluded_sample_fields(referenced_fields))


def _sample_payload(
    row_data: dict[str, t.Any], exclude_fields: set[str] | None = None
) -> dict[str, t.Any]:
    exclude_fields = exclude_fields or set()
    important_fields = [
        "user_input",
        "response",
        "reference",
        "retrieved_contexts",
        "reference_contexts",
        "retrieved_context_ids",
        "reference_context_ids",
        "reference_tool_calls",
        "reference_topics",
        "reference_role",
        "rubrics",
    ]
    payload = {
        key: _json_safe(row_data[key])
        for key in important_fields
        if key in row_data and key not in exclude_fields and row_data[key] is not None
    }
    for key, value in row_data.items():
        if str(key).startswith("_"):
            continue
        if key not in exclude_fields and key not in payload and len(payload) < 16:
            payload[key] = _json_safe(value)
    return payload


def _json_safe(value: t.Any, limit: int = 2400) -> t.Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _limit_text(value, limit)
    if isinstance(value, list):
        per_item_limit = max(300, limit // max(len(value), 1))
        return [_json_safe(item, per_item_limit) for item in value[:12]]
    if isinstance(value, dict):
        return {
            str(key): _json_safe(item, 700)
            for key, item in list(value.items())[:20]
        }
    return _limit_text(str(value), limit)


def _limit_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "...[truncated]"


def _match_allowed_value(value: str, allowed_values: list[str]) -> str:
    normalized = value.strip().lower()
    for allowed in allowed_values:
        if normalized == allowed.lower():
            return allowed
    for allowed in allowed_values:
        if allowed.lower() in normalized:
            return allowed
    return ""


def _extract_actual_tool_calls(user_input: t.Any) -> list[dict[str, t.Any]]:
    if not isinstance(user_input, list):
        return []
    calls: list[dict[str, t.Any]] = []
    for message in user_input:
        if not isinstance(message, dict):
            continue
        for tool_call in message.get("tool_calls") or []:
            if isinstance(tool_call, dict):
                calls.append(
                    {
                        "name": tool_call.get("name"),
                        "args": tool_call.get("args") or {},
                    }
                )
    return calls


def _find_tool_call_match(
    expected_call: dict[str, t.Any],
    actual_calls: list[dict[str, t.Any]],
) -> int | None:
    expected_name = expected_call.get("name")
    expected_args = expected_call.get("args") or {}
    for idx, actual_call in enumerate(actual_calls):
        if actual_call.get("name") != expected_name:
            continue
        if (actual_call.get("args") or {}) == expected_args:
            return idx
    return None


def _find_best_tool_name_match(
    expected_call: dict[str, t.Any],
    actual_calls: list[dict[str, t.Any]],
) -> tuple[int | None, float]:
    expected_name = expected_call.get("name")
    best_idx: int | None = None
    best_score = 0.0
    for idx, actual_call in enumerate(actual_calls):
        if actual_call.get("name") != expected_name:
            continue
        score = _argument_match_score(expected_call.get("args") or {}, actual_call.get("args") or {})
        if best_idx is None or score > best_score:
            best_idx = idx
            best_score = score
    return best_idx, best_score


def _argument_match_score(expected_args: dict[str, t.Any], actual_args: dict[str, t.Any]) -> float:
    if not expected_args:
        return 1.0 if not actual_args else 0.8
    matched = 0
    for key, expected_value in expected_args.items():
        if key in actual_args and actual_args[key] == expected_value:
            matched += 1
    return matched / len(expected_args)
