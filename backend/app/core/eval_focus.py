"""解析 baseline 评测配置中"评测实际关注的目标字段"。

模型输出可能包含 userType、demandType、Projectreason 等多个字段，
而评测场景往往只关注其中部分字段。目标字段来源三层：

1. 确定性指标（exact_match）：metric config.field 显式指向输出字段；
2. LLM Judge 指标：prompt 模板中的 {字段} 变量（复用 extract_prompt_variables）；
3. EvalTask.response_mapping → extracted_fields 键 = 可抽取字段全集（兜底）。

解析只依赖 baseline 冻结的 scenario_snapshot / response_mapping，
与"同口径冻结"设计一致，不回查场景外键。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List

from app.core.metric_kinds import metric_needs_llm
from app.core.prompt_manager import extract_prompt_variables

# 模板上下文中的系统命名空间，不是模型输出字段
_SYSTEM_VARIABLE_PREFIXES = ("dataset.", "metric.", "endpoint.")
_SYSTEM_FLAT_KEYS = {"response", "retrieved_contexts", "tool_calls", "retrieved_context_ids"}


def _candidate_fields(response_mapping: Dict[str, Any] | None) -> List[str]:
    """response_mapping 能抽取的字段全集（extract_eval_fields 的静态键）。"""

    mapping = response_mapping or {}
    keys = []
    if mapping.get("response_path") or mapping.get("custom_parser"):
        keys.append("response")
    if mapping.get("retrieved_contexts_path"):
        keys.append("retrieved_contexts")
    if mapping.get("tool_calls_path"):
        keys.append("tool_calls")
    if mapping.get("retrieved_context_ids_path"):
        keys.append("retrieved_context_ids")
    return keys


def _metric_prompt(metric: Dict[str, Any]) -> str:
    """与 get_metric_prompt_template 相同的取值优先级（确定性指标无 prompt）。"""

    if metric.get("metric_type") == "exact_match":
        return ""
    config = metric.get("config") or {}
    return str(
        metric.get("prompt_override")
        or config.get("prompt")
        or config.get("definition")
        or config.get("description")
        or ""
    )


def _strip_namespace(variable: str) -> str | None:
    """把模板变量还原为输出字段名；数据集/系统命名空间返回 None。"""

    if variable.startswith(_SYSTEM_VARIABLE_PREFIXES):
        if variable.startswith("endpoint."):
            rest = variable.split(".", 1)[1]
            if not rest or "." in rest or rest in _SYSTEM_FLAT_KEYS:
                return None
            return rest or None
        return None  # dataset. / metric. 指向数据集或指标自身，不是输出字段
    if variable in _SYSTEM_FLAT_KEYS:
        return None
    return variable


def resolve_eval_focus(baseline_task: Any) -> Dict[str, Any]:
    """从 baseline 冻结配置解析评测关注的目标字段。

    返回 {
      target_fields: [...],        # 评测关注的输出字段
      field_sources: {field: [...]},
      candidate_fields: [...],     # response_mapping 可抽取字段全集
      resolved: bool,
    }
    """

    snapshot = getattr(baseline_task, "scenario_snapshot", None) or {}
    mapping = getattr(baseline_task, "response_mapping", None) or {}

    target_sources: Dict[str, List[str]] = {}
    for item in snapshot.get("metrics") or []:
        metric = item.get("metric_definition") or {}
        source_name = metric.get("display_name") or metric.get("name") or f"指标#{item.get('metric_definition_id')}"
        config = metric.get("config") or {}

        if metric.get("metric_type") == "exact_match":
            field = str(config.get("field") or "").strip()
            stripped = _strip_namespace(field) if field else None
            if stripped:
                target_sources.setdefault(stripped, []).append(f"确定性指标 [{source_name}] 的比对字段")
            continue

        prompt = _metric_prompt({**metric, "prompt_override": item.get("prompt_override")})
        for variable in sorted(extract_prompt_variables(prompt)):
            stripped = _strip_namespace(variable)
            if stripped:
                target_sources.setdefault(stripped, []).append(
                    f"指标 [{source_name}] 的提示词变量 {{{variable}}}"
                )

    return {
        "target_fields": sorted(target_sources.keys()),
        "field_sources": target_sources,
        "candidate_fields": _candidate_fields(mapping),
        "resolved": bool(target_sources),
    }


# ======================== 失败归因（F1） ========================
# 失败行进入标注工作台前先做归因分类，防止把 Judge 主观判败当成
# "缺少唯一正确答案"来补写伪确定答案。归因只依赖 baseline 冻结快照，
# 与 _determine_pass 同一套阈值语义。

ATTRIBUTION_EXECUTION_ERROR = "execution_error"  # 接口调用/解析失败，技术排障
ATTRIBUTION_DETERMINISTIC = "deterministic"      # 确定性指标失败 → 字段校正任务
ATTRIBUTION_JUDGE = "judge"                      # 仅 Judge 主观判败 → rubric 类标注
ATTRIBUTION_UNKNOWN = "unknown"                  # 失败但无指标可归因（口径异常信号）


def _metric_score_number(raw: Any) -> Any:
    """与 _determine_pass 一致的分数归一：字符串 pass/yes/true/1 → 1.0。"""

    score = raw.get("score") if isinstance(raw, dict) else raw
    if isinstance(score, str):
        return 1.0 if score.lower() in ("pass", "yes", "true", "1") else 0.0
    return score


def scenario_metric_specs(baseline_task: Any) -> Dict[str, Dict[str, Any]]:
    """从 baseline 冻结快照取 {指标名: {metric_type, needs_llm, pass_threshold}}。"""

    snapshot = getattr(baseline_task, "scenario_snapshot", None) or {}
    specs: Dict[str, Dict[str, Any]] = {}
    for item in snapshot.get("metrics") or []:
        definition = item.get("metric_definition") or {}
        name = definition.get("name") or definition.get("display_name")
        if not name:
            continue
        metric_type = definition.get("metric_type") or ""
        specs[str(name)] = {
            "metric_type": metric_type,
            "needs_llm": metric_needs_llm(
                metric_type, definition.get("name")
            ),
            "pass_threshold": item.get("pass_threshold"),
        }
    return specs


def _failing_metrics(
    specs: Dict[str, Dict[str, Any]],
    metric_scores: Dict[str, Any] | None,
) -> List[Dict[str, Any]]:
    """按 _determine_pass 的阈值语义找出导致行失败的指标。

    有任一指标配置阈值时只看阈值指标；全部无阈值时要求每个指标
    都拿到正分，否则视为失败。
    """

    scores = metric_scores if isinstance(metric_scores, dict) else {}
    has_threshold = any(spec.get("pass_threshold") is not None for spec in specs.values())
    failed: List[Dict[str, Any]] = []
    for name, raw in scores.items():
        spec = specs.get(name, {"pass_threshold": None, "needs_llm": True})
        threshold = spec.get("pass_threshold")
        if has_threshold and threshold is None:
            continue
        score = _metric_score_number(raw)
        if score is None:
            failed.append({"name": name, "needs_llm": spec.get("needs_llm", True)})
            continue
        try:
            numeric = float(score)
        except (TypeError, ValueError):
            failed.append({"name": name, "needs_llm": spec.get("needs_llm", True)})
            continue
        if threshold is not None:
            ok = numeric >= float(threshold)
        else:
            ok = numeric > 0
        if not ok:
            failed.append({"name": name, "needs_llm": spec.get("needs_llm", True)})
    return failed


def attribute_row_failure(baseline_task: Any, row: Any) -> Dict[str, Any]:
    """对单条失败行做归因分类，返回 {category, failed_metrics, detail}。"""

    if getattr(row, "error", None):
        return {
            "category": ATTRIBUTION_EXECUTION_ERROR,
            "failed_metrics": [],
            "detail": f"执行错误：{str(row.error)[:200]}",
        }

    specs = scenario_metric_specs(baseline_task)
    failed = _failing_metrics(specs, getattr(row, "metric_scores", None) or {})
    deterministic_failed = [item["name"] for item in failed if not item["needs_llm"]]
    judge_failed = [item["name"] for item in failed if item["needs_llm"]]

    if deterministic_failed:
        return {
            "category": ATTRIBUTION_DETERMINISTIC,
            "failed_metrics": deterministic_failed + judge_failed,
            "detail": f"确定性指标失败：{', '.join(deterministic_failed)}；可按字段校正任务标注期望值",
        }
    if judge_failed:
        return {
            "category": ATTRIBUTION_JUDGE,
            "failed_metrics": judge_failed,
            "detail": f"仅 Judge 主观判败：{', '.join(judge_failed)}；请按主观评价口径标注，勿补写唯一正确答案",
        }
    return {
        "category": ATTRIBUTION_UNKNOWN,
        "failed_metrics": [],
        "detail": "行判失败但无指标可归因，请检查评测配置口径",
    }


# ======================== 口径指纹（F4） ========================

def calibre_fingerprint(baseline_task: Any) -> str:
    """标注口径指纹：指标配置 + 响应映射 + 关注字段集合 的 sha256。

    标注保存时写入；消费侧（标注工作台、Thinker 上下文）比对不一致时
    将该标注降级为"待重新确认"，防止旧口径标注无声污染新口径优化。
    """

    snapshot = getattr(baseline_task, "scenario_snapshot", None) or {}
    focus = resolve_eval_focus(baseline_task)
    payload = {
        "metrics": [
            {
                "metric_definition_id": item.get("metric_definition_id"),
                "name": (item.get("metric_definition") or {}).get("name"),
                "metric_type": (item.get("metric_definition") or {}).get("metric_type"),
                "config": (item.get("metric_definition") or {}).get("config"),
                "weight": item.get("weight"),
                "pass_threshold": item.get("pass_threshold"),
                "prompt_override": item.get("prompt_override"),
            }
            for item in snapshot.get("metrics") or []
        ],
        "response_mapping": getattr(baseline_task, "response_mapping", None) or {},
        "target_fields": focus["target_fields"],
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
