"""平台侧发布门禁：按 GatePolicy 比较候选报告与 baseline 报告。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session


def _numeric(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _load_rows(db: Session, eval_task: Any) -> list[Any]:
    from app.models.evaluation import EvalRowResult

    if eval_task is None:
        return []
    return (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == eval_task.id)
        .all()
    )


def compute_report_stats(task: Any, rows: list[Any]) -> Dict[str, Any]:
    total = len(rows)
    passed = sum(1 for row in rows if row.is_pass is True)
    failed = sum(1 for row in rows if row.is_pass is False)
    errors = sum(1 for row in rows if row.error is not None)
    latencies = []
    for row in rows:
        trace = row.endpoint_trace if isinstance(row.endpoint_trace, dict) else {}
        latency = _numeric(trace.get("latency_ms"))
        if latency is not None:
            latencies.append(latency)
    summary = task.summary_scores if isinstance(task.summary_scores, dict) else {}
    return {
        "eval_task_id": task.id if task is not None else None,
        "total_count": total,
        "pass_count": passed,
        "fail_count": failed,
        "error_count": errors,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "error_rate": round(errors / total, 4) if total else 0.0,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "metric_summary": {
            name: dict(info) if isinstance(info, dict) else {"raw": info}
            for name, info in summary.items()
        },
    }


def _metric_mean(stats: Dict[str, Any], name: str) -> Optional[float]:
    info = (stats.get("metric_summary") or {}).get(name) or {}
    return _numeric(info.get("mean"))


def _slice_pass_rates(rows: list[Any], slice_field: str) -> Dict[str, Dict[str, float]]:
    buckets: Dict[str, Dict[str, int]] = {}
    for row in rows:
        snapshot = row.input_snapshot if isinstance(row.input_snapshot, dict) else {}
        value = snapshot.get(slice_field)
        if value is None or value == "":
            continue
        key = str(value)
        bucket = buckets.setdefault(key, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if row.is_pass is True:
            bucket["passed"] += 1
    return {
        key: {
            "total": info["total"],
            "pass_rate": round(info["passed"] / info["total"], 4),
        }
        for key, info in buckets.items()
    }


def _check(name: str, passed: bool, detail: str) -> Dict[str, Any]:
    return {"name": name, "passed": bool(passed), "detail": detail}


def evaluate_gate(
    db: Session,
    current_task: Any,
    baseline_task: Any,
    policy: Any,
    validation_current: Any = None,
    validation_baseline: Any = None,
    holdout_current: Any = None,
    holdout_baseline: Any = None,
) -> Dict[str, Any]:
    """比较 dev 候选与 dev baseline，可选校验 validation 与 holdout 不回归。

    validation 是 dev 与 holdout 之间的独立复核层：dev 通过后先跑，防止
    dev 过拟合直接进最终验收；holdout 仍是最终放行关卡。
    """

    current_rows = _load_rows(db, current_task)
    baseline_rows = _load_rows(db, baseline_task)
    current = compute_report_stats(current_task, current_rows)
    baseline = compute_report_stats(baseline_task, baseline_rows)

    checks: List[Dict[str, Any]] = []
    checks.append(
        _check(
            "min_sample_size",
            current["total_count"] >= policy.min_sample_size,
            f"样本数 {current['total_count']}，要求 >= {policy.min_sample_size}",
        )
    )
    checks.append(
        _check(
            "min_pass_rate",
            current["pass_rate"] >= policy.min_pass_rate,
            f"通过率 {current['pass_rate']:.4f}，要求 >= {policy.min_pass_rate}",
        )
    )
    checks.append(
        _check(
            "max_error_rate",
            current["error_rate"] <= policy.max_error_rate,
            f"错误率 {current['error_rate']:.4f}，要求 <= {policy.max_error_rate}",
        )
    )
    delta = round(current["pass_rate"] - baseline["pass_rate"], 4)
    checks.append(
        _check(
            "min_pass_rate_delta",
            delta >= policy.min_pass_rate_delta,
            f"通过率提升 {delta:.4f}，要求 >= {policy.min_pass_rate_delta}",
        )
    )

    for metric_name in policy.core_metric_names or []:
        current_mean = _metric_mean(current, str(metric_name))
        baseline_mean = _metric_mean(baseline, str(metric_name))
        if current_mean is None or baseline_mean is None:
            checks.append(
                _check(
                    f"core_metric:{metric_name}",
                    False,
                    "缺少该指标的均值，无法判定",
                )
            )
            continue
        regression = round(baseline_mean - current_mean, 4)
        checks.append(
            _check(
                f"core_metric:{metric_name}",
                regression <= policy.max_core_metric_regression,
                f"均值回退 {regression:.4f}，要求 <= {policy.max_core_metric_regression}",
            )
        )

    slice_regressions: Dict[str, Any] = {}
    slice_field = str(policy.slice_field or "").strip()
    if slice_field:
        current_slices = _slice_pass_rates(current_rows, slice_field)
        baseline_slices = _slice_pass_rates(baseline_rows, slice_field)
        for key, base_info in baseline_slices.items():
            curr_info = current_slices.get(key)
            if curr_info is None:
                continue
            if (
                base_info["total"] < policy.min_slice_sample_size
                or curr_info["total"] < policy.min_slice_sample_size
            ):
                continue
            regression = round(base_info["pass_rate"] - curr_info["pass_rate"], 4)
            slice_regressions[key] = {
                "baseline_pass_rate": base_info["pass_rate"],
                "current_pass_rate": curr_info["pass_rate"],
                "regression": regression,
            }
            checks.append(
                _check(
                    f"slice:{key}",
                    regression <= policy.max_slice_regression,
                    f"分片回退 {regression:.4f}，要求 <= {policy.max_slice_regression}",
                )
            )

    current_latency = current["avg_latency_ms"]
    baseline_latency = baseline["avg_latency_ms"]
    if current_latency and baseline_latency:
        ratio = round(current_latency / baseline_latency, 4)
        checks.append(
            _check(
                "max_latency_ratio",
                ratio <= policy.max_latency_ratio,
                f"平均耗时比 {ratio:.4f}，要求 <= {policy.max_latency_ratio}",
            )
        )
    if policy.max_latency_ms is not None and current_latency is not None:
        checks.append(
            _check(
                "max_latency_ms",
                current_latency <= policy.max_latency_ms,
                f"平均耗时 {current_latency}ms，要求 <= {policy.max_latency_ms}ms",
            )
        )

    validation_result: Dict[str, Any] = {"applied": False, "passed": None}
    if validation_current is not None and validation_baseline is not None:
        validation_rows = _load_rows(db, validation_current)
        validation_baseline_rows = _load_rows(db, validation_baseline)
        validation_stats = compute_report_stats(validation_current, validation_rows)
        validation_baseline_stats = compute_report_stats(validation_baseline, validation_baseline_rows)
        validation_delta = round(
            validation_stats["pass_rate"] - validation_baseline_stats["pass_rate"], 4
        )
        validation_pass = validation_delta >= -policy.validation_pass_rate_tolerance
        validation_result = {
            "applied": True,
            "passed": validation_pass,
            "current": validation_stats,
            "baseline": validation_baseline_stats,
            "pass_rate_delta": validation_delta,
        }
        checks.append(
            _check(
                "validation_no_regression",
                validation_pass,
                f"validation 通过率变化 {validation_delta:.4f}，允许下降不超过 "
                f"{policy.validation_pass_rate_tolerance}",
            )
        )

    holdout_result: Dict[str, Any] = {"applied": False, "passed": None}
    if holdout_current is not None and holdout_baseline is not None:
        holdout_rows = _load_rows(db, holdout_current)
        holdout_baseline_rows = _load_rows(db, holdout_baseline)
        holdout_stats = compute_report_stats(holdout_current, holdout_rows)
        holdout_baseline_stats = compute_report_stats(holdout_baseline, holdout_baseline_rows)
        holdout_delta = round(
            holdout_stats["pass_rate"] - holdout_baseline_stats["pass_rate"], 4
        )
        holdout_pass = holdout_delta >= -policy.holdout_pass_rate_tolerance
        holdout_result = {
            "applied": True,
            "passed": holdout_pass,
            "current": holdout_stats,
            "baseline": holdout_baseline_stats,
            "pass_rate_delta": holdout_delta,
        }
        checks.append(
            _check(
                "holdout_no_regression",
                holdout_pass,
                f"holdout 通过率变化 {holdout_delta:.4f}，允许下降不超过 "
                f"{policy.holdout_pass_rate_tolerance}",
            )
        )
    elif policy.require_holdout_pass:
        checks.append(_check("holdout_no_regression", False, "缺少 holdout baseline 或候选评测"))

    passed = all(check["passed"] for check in checks)
    # 设计硬约束：样本量 < 20 时禁止自动发布，即使GatePolicy把 min_sample_size 调低。
    auto_publish_sample_size_floor = 20
    return {
        "passed": passed,
        "checks": checks,
        "dev": {"current": current, "baseline": baseline, "pass_rate_delta": delta},
        "validation": validation_result,
        "holdout": holdout_result,
        "slice_regressions": slice_regressions,
        "sample_size_sufficient": current["total_count"] >= policy.min_sample_size,
        "auto_publish_allowed": bool(
            passed
            and policy.auto_publish
            and current["total_count"] >= policy.min_sample_size
            and current["total_count"] >= auto_publish_sample_size_floor
        ),
        "auto_publish_sample_size_floor": auto_publish_sample_size_floor,
    }
