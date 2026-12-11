"""提示词优化任务的执行成本预估。

口径说明（与实现严格对齐）：
- Thinker 只读 dev baseline 的失败样本（且受 max_thinker_rows 限制）；
- 候选评测跑的是 **全量 dev 行**，不是失败子集，因为门禁要算整体通过率 delta
  并检测「修好失败行、弄坏通过行」的回归；
- dev 通过后才会跑 validation，validation 通过后才跑 holdout；
- baseline 已完成的历史任务不再产生成本；
- 被测接口调用不受 thinker_token_budget 约束，只受轮次上限约束。

token 优先取接口实际返回的 usage；没有 usage 时按请求体/响应字符数 ÷ 4 粗估，
并在 measurement.token_source 中标注，绝不把粗估伪装成账单级数字。
"""

from __future__ import annotations

import json
import typing as t
from statistics import mean

from sqlalchemy.orm import Session

from app.core.metric_kinds import metric_needs_llm
from app.models.evaluation import EvalRowResult, EvalTask

# 每次调用预留的输出 token 上限，与 thinker.py 一致
_THINKER_OUTPUT_RESERVE = 4096
# validation / holdout 评测失败时的最大重建次数，与 refresh_iteration 一致
_STAGE_RETRY_CAP = 3
_TRACE_SAMPLE_LIMIT = 100


def _as_dict(value: t.Any) -> dict[str, t.Any]:
    return value if isinstance(value, dict) else {}


def _trace_token_counts(trace: dict[str, t.Any]) -> tuple[int | None, int | None]:
    """返回 (实际 usage 合计, None) 或 (None, None)。"""
    usage = _as_dict(trace.get("usage"))
    total = usage.get("total_tokens")
    if total is None:
        prompt = usage.get("prompt_tokens")
        completion = usage.get("completion_tokens")
        if prompt is None and completion is None:
            return None, None
        total = int(prompt or 0) + int(completion or 0)
    try:
        return max(0, int(total)), None
    except (TypeError, ValueError):
        return None, None


def _chars(value: t.Any) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, ensure_ascii=False))


def _sample_task_measurement(db: Session, task_id: int | None) -> dict[str, t.Any]:
    """从已完成评测任务的 endpoint_trace 采样，得到单次调用的耗时与 token 口径。"""
    empty = {
        "sampled_rows": 0,
        "avg_latency_ms": None,
        "avg_input_tokens": None,
        "avg_output_tokens": None,
        "avg_total_tokens": None,
        "token_source": "unavailable",
    }
    if task_id is None:
        return empty
    rows = (
        db.query(EvalRowResult.endpoint_trace)
        .filter(
            EvalRowResult.eval_task_id == task_id,
            EvalRowResult.endpoint_trace.isnot(None),
        )
        .limit(_TRACE_SAMPLE_LIMIT)
        .all()
    )
    latencies: list[float] = []
    reported: list[int] = []
    input_tokens: list[int] = []
    output_tokens: list[int] = []
    for (trace_raw,) in rows:
        trace = _as_dict(trace_raw)
        latency = trace.get("latency_ms")
        if isinstance(latency, (int, float)) and latency > 0:
            latencies.append(float(latency))
        real_total, _ = _trace_token_counts(trace)
        if real_total is not None:
            reported.append(real_total)
        input_tokens.append((_chars(trace.get("request_body")) + 3) // 4)
        output_tokens.append((_chars(trace.get("raw_response")) + 3) // 4)

    if not rows:
        return empty
    if reported:
        avg_total = int(mean(reported))
        avg_input: int | None = None
        avg_output: int | None = None
        source = "reported_usage"
    else:
        avg_input = int(mean(input_tokens)) if input_tokens else None
        avg_output = int(mean(output_tokens)) if output_tokens else None
        avg_total = (avg_input or 0) + (avg_output or 0) if (avg_input or avg_output) else None
        source = "estimated_from_chars"
    return {
        "sampled_rows": len(rows),
        "avg_latency_ms": int(mean(latencies)) if latencies else None,
        "avg_input_tokens": avg_input,
        "avg_output_tokens": avg_output,
        "avg_total_tokens": avg_total,
        "token_source": source,
    }


def _scenario_llm_metrics(task: EvalTask | None) -> list[str]:
    """返回需要 Judge LLM 的指标名列表。"""
    if task is None:
        return []
    snapshot = _as_dict(task.scenario_snapshot)
    names: list[str] = []
    for item in snapshot.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        definition = _as_dict(item.get("metric_definition"))
        metric_type = str(definition.get("metric_type") or "")
        metric_name = definition.get("name")
        if metric_type and metric_needs_llm(metric_type, metric_name):
            names.append(str(definition.get("display_name") or metric_name or metric_type))
    return names


def _count_failed_rows(db: Session, task_id: int | None) -> int | None:
    if task_id is None:
        return None
    return (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == task_id)
        .filter(
            (EvalRowResult.is_pass.is_(False)) | (EvalRowResult.error.isnot(None))
        )
        .count()
    )


def _count_completed_calls(db: Session, task_ids: list[int]) -> int:
    """已落库的评测行数，作为实际发生的接口调用次数下界。"""
    if not task_ids:
        return 0
    return (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id.in_(task_ids))
        .count()
    )


def estimate_campaign_cost(
    db: Session,
    campaign: t.Any,
    policy: t.Any,
    iterations: list[t.Any] | None = None,
) -> dict[str, t.Any]:
    """计算 campaign 的剩余成本预估。

    返回的数值均为「最坏情况」上界，供用户执行前判断是否可接受。
    """
    iterations = iterations or []
    split = _as_dict(campaign.split_snapshot)
    dev_ids = list((_as_dict(split.get("dev")).get("row_ids")) or [])
    val_ids = list((_as_dict(split.get("validation")).get("row_ids")) or [])
    hold_ids = list((_as_dict(split.get("holdout")).get("row_ids")) or [])

    max_iterations = int(getattr(campaign, "max_iterations", 5) or 5)
    used_iterations = len(iterations)
    remaining = max(0, max_iterations - used_iterations)

    budget = int(getattr(campaign, "thinker_token_budget", 200000) or 200000)
    tokens_used = int(getattr(campaign, "thinker_token_count", 0) or 0)
    calls_used = int(getattr(campaign, "thinker_call_count", 0) or 0)
    per_iteration_calls = int(getattr(policy, "max_thinker_calls_per_iteration", 3) or 3)
    max_calls = max(1, min(50, max_iterations * per_iteration_calls))
    thinker_max_rows = int(getattr(policy, "max_thinker_rows", 30) or 30)

    dev_baseline = (
        db.query(EvalTask)
        .filter(EvalTask.id == campaign.dev_baseline_eval_id)
        .first()
        if getattr(campaign, "dev_baseline_eval_id", None)
        else None
    )
    measurement = _sample_task_measurement(db, campaign.dev_baseline_eval_id)
    judge_metrics = _scenario_llm_metrics(dev_baseline)
    failed_rows = _count_failed_rows(db, campaign.dev_baseline_eval_id)
    baseline_completed = bool(dev_baseline and dev_baseline.status == "completed")

    n_dev, n_val, n_hold = len(dev_ids), len(val_ids), len(hold_ids)
    # 正常路径：dev 必跑，后两关只有前一关通过才跑
    nominal_calls = n_dev + n_val + n_hold
    # 最坏路径：validation / holdout 各自可因失败重建至多重试上限
    worst_calls = n_dev + n_val * _STAGE_RETRY_CAP + n_hold * _STAGE_RETRY_CAP
    judge_per_row = len(judge_metrics)

    total_endpoint_calls = worst_calls * remaining
    total_judge_calls = (nominal_calls * judge_per_row) * remaining

    avg_total_tokens = measurement["avg_total_tokens"]
    estimated_endpoint_tokens = (
        total_endpoint_calls * avg_total_tokens if avg_total_tokens is not None else None
    )
    estimated_thinker_tokens = min(
        max(0, budget - tokens_used),
        max(0, max_calls - calls_used) * (_THINKER_OUTPUT_RESERVE * 4),
    )
    estimated_total_tokens = (
        (estimated_endpoint_tokens or 0) + estimated_thinker_tokens
        if estimated_endpoint_tokens is not None
        else None
    )

    avg_latency = measurement["avg_latency_ms"]
    estimated_minutes = (
        round(total_endpoint_calls * avg_latency / 60000, 1)
        if avg_latency
        else None
    )

    task_ids: list[int] = []
    for item in iterations:
        for key in ("eval_task_id", "validation_eval_task_id", "holdout_eval_task_id"):
            value = getattr(item, key, None)
            if value:
                task_ids.append(int(value))
    actual_calls = _count_completed_calls(db, task_ids)
    actual_endpoint_tokens = (
        actual_calls * avg_total_tokens if avg_total_tokens is not None else None
    )

    caveats = [
        "候选评测跑全量 dev 行（不是失败子集），门禁需要整体通过率与回归检测。",
        "Thinker 明细只读失败样本子集（按轮次轮转、回归行优先，受 max_thinker_rows 限制），"
        "另附全量失败分布摘要；多轮迭代会逐步覆盖全部失败样本。",
        "baseline 已完成，不计入后续成本；若 baseline 未完成会先等待其跑完。",
        "被测接口调用不受 Thinker token 预算约束，只受剩余轮次上限约束。",
        "validation / holdout 仅在 dev 通过后运行，失败早停会显著低于最坏值。",
    ]
    if measurement["token_source"] == "estimated_from_chars":
        caveats.append("接口未返回 usage，token 按请求体/响应字符数 ÷ 4 粗估，非账单级数值。")
    elif measurement["token_source"] == "unavailable":
        caveats.append("baseline 尚无可用 endpoint_trace，无法估算 token 与耗时。")
    if judge_per_row:
        caveats.append("场景含 LLM 评分指标，每条样本会额外产生 Judge 调用。")
    caveats.append("系统无模型单价表，无法换算金额；调用次数与 token 量是成本上界。")

    return {
        "campaign_id": int(campaign.id),
        "scope": {
            "dev_rows": n_dev,
            "validation_rows": n_val,
            "holdout_rows": n_hold,
            "baseline_failed_rows": failed_rows,
            "thinker_max_rows": thinker_max_rows,
            "thinker_rows_actually_read": (
                min(failed_rows, thinker_max_rows) if failed_rows is not None else None
            ),
            "baseline_already_completed": baseline_completed,
            "judge_llm_metrics": judge_metrics,
        },
        "per_iteration": {
            "dev_calls": n_dev,
            "validation_calls": n_val,
            "holdout_calls": n_hold,
            "judge_calls": nominal_calls * judge_per_row,
            "endpoint_calls_nominal": nominal_calls,
            "endpoint_calls_worst": worst_calls,
            "stage_retry_cap": _STAGE_RETRY_CAP,
        },
        "limits": {
            "max_iterations": max_iterations,
            "iterations_used": used_iterations,
            "iterations_remaining": remaining,
            "thinker_token_budget": budget,
            "thinker_token_used": tokens_used,
            "thinker_token_remaining": max(0, budget - tokens_used),
            "thinker_call_count": calls_used,
            "thinker_calls_max_total": max_calls,
            "thinker_calls_remaining": max(0, max_calls - calls_used),
        },
        "worst_case": {
            "endpoint_calls": total_endpoint_calls,
            "judge_calls": total_judge_calls,
            "endpoint_tokens": estimated_endpoint_tokens,
            "thinker_tokens": estimated_thinker_tokens,
            "total_tokens": estimated_total_tokens,
            "estimated_minutes": estimated_minutes,
        },
        "actual": {
            "iterations": used_iterations,
            "endpoint_calls": actual_calls,
            "endpoint_tokens": actual_endpoint_tokens,
            "thinker_tokens": tokens_used,
            "thinker_calls": calls_used,
        },
        "measurement": measurement,
        "caveats": caveats,
    }
