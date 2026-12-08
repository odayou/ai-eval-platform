import csv
import io
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import Integer, func
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.models.evaluation import EvalTask, EvalRowResult
from app.models.metric_definition import MetricDefinition
from app.core.evaluation_engine import DEFAULT_SUMMARY_PASS_THRESHOLD
from app.schemas.evaluation import (
    EvalTaskResponse,
    EvalRowResultResponse,
    EvalRowReviewUpdate,
    ReportCompareResponse,
    ReportListResponse,
    ReportSummary,
    ReportRowsResponse,
)

router = APIRouter(prefix="/reports", tags=["Reports"])


@router.get("", response_model=ReportListResponse)
def list_reports(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    evaluation_mode: str | None = Query(None),
    keyword: str | None = Query(None),
    db: Session = Depends(get_db),
):
    query = (
        db.query(EvalTask)
        .options(
            joinedload(EvalTask.dataset),
            joinedload(EvalTask.scenario),
            joinedload(EvalTask.endpoint_target),
        )
    )
    if status:
        query = query.filter(EvalTask.status == status)
    if evaluation_mode:
        query = query.filter(EvalTask.evaluation_mode == evaluation_mode)
    if keyword:
        query = query.filter(EvalTask.name.ilike(f"%{keyword.strip()}%"))

    total = query.count()
    tasks = (
        query
        .order_by(EvalTask.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    task_ids = [task.id for task in tasks]
    row_stats = _load_report_row_stats(db, task_ids)

    items = []
    for task in tasks:
        stats = row_stats.get(task.id, {})
        total_count = int(stats.get("total_count") or 0)
        pass_count = int(stats.get("pass_count") or 0)
        fail_count = int(stats.get("fail_count") or 0)
        error_count = int(stats.get("error_count") or 0)
        pass_rate = pass_count / total_count if total_count else 0.0
        endpoint_name = task.endpoint_target.name if task.endpoint_target else None
        items.append(
            {
                "eval_id": task.id,
                "task_name": task.name,
                "dataset_id": task.dataset_id,
                "dataset_name": task.dataset.name if task.dataset else None,
                "scenario_id": task.scenario_id,
                "scenario_name": (task.scenario_snapshot or {}).get("name")
                or (task.scenario.name if task.scenario else None),
                "evaluation_mode": task.evaluation_mode or "offline",
                "endpoint_target_id": task.endpoint_target_id,
                "endpoint_name": endpoint_name,
                "status": task.status,
                "total_count": total_count,
                "pass_count": pass_count,
                "fail_count": fail_count,
                "error_count": error_count,
                "pass_rate": round(pass_rate, 4),
                "progress": task.progress or 0,
                "completed_rows": task.completed_rows or 0,
                "total_rows": task.total_rows,
                "error_message": task.error_message,
                "created_at": task.created_at,
                "started_at": task.started_at,
                "finished_at": task.finished_at,
            }
        )

    return ReportListResponse(total=total, page=page, page_size=page_size, items=items)


def _load_report_row_stats(db: Session, task_ids: list[int]) -> dict[int, dict]:
    if not task_ids:
        return {}
    rows = (
        db.query(
            EvalRowResult.eval_task_id,
            func.count(EvalRowResult.id).label("total_count"),
            func.sum(EvalRowResult.is_pass.is_(True).cast(Integer)).label("pass_count"),
            func.sum(EvalRowResult.is_pass.is_(False).cast(Integer)).label("fail_count"),
            func.sum(EvalRowResult.error.isnot(None).cast(Integer)).label("error_count"),
        )
        .filter(EvalRowResult.eval_task_id.in_(task_ids))
        .group_by(EvalRowResult.eval_task_id)
        .all()
    )
    return {
        row.eval_task_id: {
            "total_count": row.total_count,
            "pass_count": row.pass_count,
            "fail_count": row.fail_count,
            "error_count": row.error_count,
        }
        for row in rows
    }


def _ordered_keys(primary: list[str], sources: list[dict]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for key in primary:
        name = str(key)
        if name and name not in seen:
            keys.append(name)
            seen.add(name)
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in source.keys():
            name = str(key)
            if name not in seen:
                keys.append(name)
                seen.add(name)
    return keys


def _csv_cell(value):
    if value is None:
        return ""
    if isinstance(value, (list, dict, tuple)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _apply_report_status_filter(query, status: str | None):
    if status == "pass":
        return query.filter(EvalRowResult.is_pass.is_(True))  # noqa: E712
    if status == "fail":
        return query.filter(EvalRowResult.is_pass.is_(False))  # noqa: E712
    if status == "error":
        return query.filter(EvalRowResult.error.isnot(None))
    return query


def _build_report_export(task: EvalTask, rows: list[EvalRowResult]):
    data_sources: list[dict] = []
    traces: list[dict] = []
    extracted_maps: list[dict] = []
    score_maps: list[dict] = []
    snapshots: list[dict | None] = []

    for row in rows:
        snapshot = row.input_snapshot if isinstance(row.input_snapshot, dict) else None
        snapshots.append(snapshot)
        if snapshot is not None:
            data_sources.append(snapshot)
        elif row.dataset_row is not None and isinstance(row.dataset_row.data, dict):
            data_sources.append(row.dataset_row.data)
        else:
            data_sources.append({})

        trace = row.endpoint_trace if isinstance(row.endpoint_trace, dict) else {}
        traces.append(trace)
        extracted = trace.get("extracted_fields")
        extracted_maps.append(extracted if isinstance(extracted, dict) else {})
        score_maps.append(row.metric_scores if isinstance(row.metric_scores, dict) else {})

    schema_names: list[str] = []
    field_schema = task.dataset.field_schema if task.dataset else None
    if isinstance(field_schema, list):
        for field in field_schema:
            if isinstance(field, dict) and field.get("name"):
                schema_names.append(str(field["name"]))

    data_fields = _ordered_keys(schema_names, data_sources)
    extracted_fields = _ordered_keys([], extracted_maps)
    summary_names = list((task.summary_scores or {}).keys())
    metric_names = _ordered_keys(summary_names, score_maps)

    fixed_columns = [
        "row_id",
        "row_index",
        "status",
        "is_pass",
        "input_source",
        "error",
        "execution_time_ms",
        "manual_status",
        "manual_score",
        "manual_tags",
        "manual_note",
        "reviewed_at",
    ]
    model_fixed_columns = [
        "model__status",
        "model__status_code",
        "model__latency_ms",
        "model__request_body",
        "model__raw_response",
        "model__mapping_errors",
        "model__error",
    ]
    columns = (
        fixed_columns
        + [f"data__{name}" for name in data_fields]
        + model_fixed_columns
        + [f"model__extracted__{name}" for name in extracted_fields]
        + [part for name in metric_names for part in (f"score__{name}", f"reason__{name}")]
    )

    records: list[dict] = []
    for index, row in enumerate(rows):
        snapshot = snapshots[index]
        source = data_sources[index]
        trace = traces[index]
        extracted = extracted_maps[index]
        scores = score_maps[index]

        if row.error:
            status_label = "异常"
        elif row.is_pass is True:
            status_label = "通过"
        elif row.is_pass is False:
            status_label = "不通过"
        else:
            status_label = "未评测"

        record = {
            "row_id": row.dataset_row_id,
            "row_index": row.row_index,
            "status": status_label,
            "is_pass": row.is_pass,
            "input_source": "execution_snapshot" if snapshot is not None else "current_dataset_row",
            "error": row.error,
            "execution_time_ms": row.execution_time_ms,
            "manual_status": row.manual_status,
            "manual_score": row.manual_score,
            "manual_tags": row.manual_tags,
            "manual_note": row.manual_note,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        }
        for name in data_fields:
            record[f"data__{name}"] = source.get(name)

        trace_values = {
            "model__status": trace.get("status"),
            "model__status_code": trace.get("status_code"),
            "model__latency_ms": trace.get("latency_ms"),
            "model__request_body": trace.get("request_body"),
            "model__raw_response": trace.get("raw_response"),
            "model__mapping_errors": trace.get("mapping_errors"),
            "model__error": trace.get("error"),
        }
        record.update(trace_values)
        for name in extracted_fields:
            record[f"model__extracted__{name}"] = extracted.get(name)

        for name in metric_names:
            item = scores.get(name)
            if isinstance(item, dict):
                record[f"score__{name}"] = item.get("score")
                record[f"reason__{name}"] = item.get("reason")
            else:
                record[f"score__{name}"] = item
                record[f"reason__{name}"] = None

        records.append(record)

    return columns, records


@router.get("/{eval_id}/summary", response_model=ReportSummary)
def get_report_summary(eval_id: int, db: Session = Depends(get_db)):
    task = (
        db.query(EvalTask)
        .options(
            joinedload(EvalTask.dataset),
            joinedload(EvalTask.scenario),
            joinedload(EvalTask.llm_config),
        )
        .filter(EvalTask.id == eval_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")

    row_results = (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == eval_id)
        .all()
    )

    total_count = len(row_results)
    pass_count = sum(1 for r in row_results if r.is_pass is True)
    fail_count = sum(1 for r in row_results if r.is_pass is False)
    error_count = sum(1 for r in row_results if r.error is not None)
    pass_rate = (pass_count / total_count) if total_count > 0 else 0.0

    metric_summary = _normalize_metric_summary(task.summary_scores or {}, row_results)
    _attach_metric_types(db, metric_summary)
    manual_review_summary = {
        "reviewed_count": sum(1 for r in row_results if r.manual_status is not None),
        "manual_pass_count": sum(1 for r in row_results if r.manual_status == "pass"),
        "manual_fail_count": sum(1 for r in row_results if r.manual_status == "fail"),
        "manual_needs_fix_count": sum(1 for r in row_results if r.manual_status == "needs_fix"),
        "manual_needs_review_count": sum(1 for r in row_results if r.manual_status == "needs_review"),
    }

    return ReportSummary(
        eval_task=EvalTaskResponse.model_validate(task),
        total_count=total_count,
        pass_count=pass_count,
        fail_count=fail_count,
        error_count=error_count,
        pass_rate=round(pass_rate, 4),
        metric_summary=metric_summary,
        manual_review_summary=manual_review_summary,
    )


def _attach_metric_types(db: Session, metric_summary: dict) -> None:
    """给指标汇总补上 metric_type，便于前端按类型展示（如 0/1 二值显示）。"""
    names = [name for name in (metric_summary or {}).keys() if name]
    if not names:
        return
    rows = (
        db.query(MetricDefinition.name, MetricDefinition.metric_type)
        .filter(MetricDefinition.name.in_(names))
        .all()
    )
    type_by_name = {name: metric_type for name, metric_type in rows}
    for name, info in metric_summary.items():
        if isinstance(info, dict):
            info["metric_type"] = type_by_name.get(name)


def _normalize_metric_summary(metric_summary: dict, row_results: list[EvalRowResult]) -> dict:
    """Fill display pass rates for old reports whose metrics had no threshold."""

    normalized = {
        name: dict(info or {})
        for name, info in (metric_summary or {}).items()
    }
    if not normalized:
        return normalized

    for metric_name, info in normalized.items():
        if info.get("pass_rate") is not None:
            continue
        threshold = info.get("effective_pass_threshold")
        if threshold is None:
            threshold = info.get("pass_threshold")
        if threshold is None:
            threshold = DEFAULT_SUMMARY_PASS_THRESHOLD

        values = []
        for row in row_results:
            raw = (row.metric_scores or {}).get(metric_name)
            score = raw.get("score") if isinstance(raw, dict) else raw
            if score is None:
                continue
            if isinstance(score, str):
                values.append(1.0 if score.lower() in ("pass", "yes", "true", "1") else 0.0)
            else:
                values.append(float(score))

        if values:
            pass_count = sum(1 for value in values if value >= threshold)
            info["pass_rate"] = round(pass_count / len(values), 4)
            info["effective_pass_threshold"] = threshold
        else:
            info["pass_rate"] = None

    return normalized


@router.get("/{eval_id}/rows", response_model=ReportRowsResponse)
def get_report_rows(
    eval_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = Query(None),
    db: Session = Depends(get_db),
):
    task = db.query(EvalTask).filter(EvalTask.id == eval_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")

    query = (
        db.query(EvalRowResult)
        .options(joinedload(EvalRowResult.dataset_row))
        .filter(EvalRowResult.eval_task_id == eval_id)
    )

    # Optional filter by pass/fail status
    query = _apply_report_status_filter(query, status)

    total = query.count()
    offset = (page - 1) * page_size
    items = (
        query
        .order_by(EvalRowResult.row_index)
        .offset(offset)
        .limit(page_size)
        .all()
    )

    return ReportRowsResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=items,
    )


@router.get("/{eval_id}/export")
def export_report_rows(
    eval_id: int,
    format: str = Query("csv"),
    status: str | None = Query(None),
    db: Session = Depends(get_db),
):
    task = (
        db.query(EvalTask)
        .options(joinedload(EvalTask.dataset))
        .filter(EvalTask.id == eval_id)
        .first()
    )
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")

    query = _apply_report_status_filter(
        db.query(EvalRowResult)
        .options(joinedload(EvalRowResult.dataset_row))
        .filter(EvalRowResult.eval_task_id == eval_id),
        status,
    )
    rows = query.order_by(EvalRowResult.row_index).all()
    columns, records = _build_report_export(task, rows)
    export_format = (format or "csv").lower()
    filename = f"report-{eval_id}.{export_format}"

    if export_format == "json":
        payload = json.dumps(records, ensure_ascii=False, indent=2)
        return StreamingResponse(
            iter([payload.encode("utf-8")]),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    if export_format == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for record in records:
            writer.writerow({key: _csv_cell(record.get(key)) for key in columns})
        return StreamingResponse(
            iter([buffer.getvalue().encode("utf-8-sig")]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    raise HTTPException(
        status_code=422,
        detail="Unsupported export format. Please choose csv or json.",
    )


@router.get("/{eval_id}/rows/{row_id}", response_model=EvalRowResultResponse)
def get_report_row_detail(
    eval_id: int, row_id: int, db: Session = Depends(get_db)
):
    row_result = (
        db.query(EvalRowResult)
        .options(joinedload(EvalRowResult.dataset_row))
        .filter(
            EvalRowResult.eval_task_id == eval_id,
            EvalRowResult.id == row_id,
        )
        .first()
    )
    if not row_result:
        raise HTTPException(status_code=404, detail="Row result not found")
    return row_result


@router.patch("/{eval_id}/rows/{row_id}/review", response_model=EvalRowResultResponse)
def update_report_row_review(
    eval_id: int,
    row_id: int,
    payload: EvalRowReviewUpdate,
    db: Session = Depends(get_db),
):
    row_result = (
        db.query(EvalRowResult)
        .options(joinedload(EvalRowResult.dataset_row))
        .filter(
            EvalRowResult.eval_task_id == eval_id,
            EvalRowResult.id == row_id,
        )
        .first()
    )
    if not row_result:
        raise HTTPException(status_code=404, detail="Row result not found")

    data = payload.model_dump(exclude_unset=True)
    for key, value in data.items():
        setattr(row_result, key, value)
    row_result.reviewed_at = None if not data else datetime.now(timezone.utc)
    db.commit()
    db.refresh(row_result)
    return row_result


@router.get("/{eval_id}/compare", response_model=ReportCompareResponse)
def compare_report(
    eval_id: int,
    baseline_eval_id: int = Query(...),
    db: Session = Depends(get_db),
):
    current = _load_eval_task_for_compare(db, eval_id)
    baseline = _load_eval_task_for_compare(db, baseline_eval_id)
    _validate_comparable_tasks(current, baseline)

    current_rows = _load_compare_rows(db, current.id)
    baseline_rows = _load_compare_rows(db, baseline.id)
    current_by_dataset_row = {row.dataset_row_id: row for row in current_rows}
    baseline_by_dataset_row = {row.dataset_row_id: row for row in baseline_rows}

    row_changes: dict[str, list[dict]] = {
        "new_failures": [],
        "fixed": [],
        "still_failing": [],
        "still_passing": [],
        "new_errors": [],
        "missing_in_current": [],
        "missing_in_baseline": [],
    }

    for dataset_row_id in sorted(set(current_by_dataset_row) | set(baseline_by_dataset_row)):
        current_row = current_by_dataset_row.get(dataset_row_id)
        baseline_row = baseline_by_dataset_row.get(dataset_row_id)
        item = _build_row_compare_item(current_row, baseline_row)

        if current_row is None:
            row_changes["missing_in_current"].append(item)
            continue
        if baseline_row is None:
            row_changes["missing_in_baseline"].append(item)
            continue
        if current_row.error is not None and baseline_row.error is None:
            row_changes["new_errors"].append(item)
        elif baseline_row.is_pass is True and current_row.is_pass is False:
            row_changes["new_failures"].append(item)
        elif baseline_row.is_pass is False and current_row.is_pass is True:
            row_changes["fixed"].append(item)
        elif baseline_row.is_pass is False and current_row.is_pass is False:
            row_changes["still_failing"].append(item)
        elif baseline_row.is_pass is True and current_row.is_pass is True:
            row_changes["still_passing"].append(item)

    current_total = len(current_rows)
    baseline_total = len(baseline_rows)
    current_pass = sum(1 for row in current_rows if row.is_pass is True)
    baseline_pass = sum(1 for row in baseline_rows if row.is_pass is True)
    current_fail = sum(1 for row in current_rows if row.is_pass is False)
    baseline_fail = sum(1 for row in baseline_rows if row.is_pass is False)
    current_errors = sum(1 for row in current_rows if row.error is not None)
    baseline_errors = sum(1 for row in baseline_rows if row.error is not None)
    current_pass_rate = current_pass / current_total if current_total else 0.0
    baseline_pass_rate = baseline_pass / baseline_total if baseline_total else 0.0

    current_summary = _normalize_metric_summary(current.summary_scores or {}, current_rows)
    baseline_summary = _normalize_metric_summary(baseline.summary_scores or {}, baseline_rows)
    metric_names = _metric_names_from_snapshot(current.scenario_snapshot)

    return {
        "current_eval": EvalTaskResponse.model_validate(current),
        "baseline_eval": EvalTaskResponse.model_validate(baseline),
        "summary_delta": {
            "current_pass_rate": round(current_pass_rate, 4),
            "baseline_pass_rate": round(baseline_pass_rate, 4),
            "pass_rate_delta": round(current_pass_rate - baseline_pass_rate, 4),
            "current_fail_count": current_fail,
            "baseline_fail_count": baseline_fail,
            "fail_count_delta": current_fail - baseline_fail,
            "current_error_count": current_errors,
            "baseline_error_count": baseline_errors,
            "error_count_delta": current_errors - baseline_errors,
        },
        "metric_deltas": [
            _build_metric_delta(name, current_summary.get(name) or {}, baseline_summary.get(name) or {})
            for name in metric_names
        ],
        "row_changes": row_changes,
    }


def _load_eval_task_for_compare(db: Session, eval_id: int) -> EvalTask:
    task = (
        db.query(EvalTask)
        .options(
            joinedload(EvalTask.dataset),
            joinedload(EvalTask.scenario),
            joinedload(EvalTask.llm_config),
        )
        .filter(EvalTask.id == eval_id)
        .first()
    )
    if task is None:
        raise HTTPException(status_code=404, detail="Evaluation task not found")
    return task


def _load_compare_rows(db: Session, eval_id: int) -> list[EvalRowResult]:
    return (
        db.query(EvalRowResult)
        .options(joinedload(EvalRowResult.dataset_row))
        .filter(EvalRowResult.eval_task_id == eval_id)
        .all()
    )


def _metric_names_from_snapshot(snapshot: dict | None) -> list[str]:
    names = []
    for item in (snapshot or {}).get("metrics") or []:
        metric_definition = item.get("metric_definition") or {}
        name = metric_definition.get("name")
        if name:
            names.append(name)
    return names


def _validate_comparable_tasks(current: EvalTask, baseline: EvalTask) -> None:
    if current.dataset_id != baseline.dataset_id:
        raise HTTPException(status_code=422, detail="只能对比同一数据集下的评测任务")
    if current.scenario_id != baseline.scenario_id:
        raise HTTPException(status_code=422, detail="只能对比同一评测场景下的任务")
    current_metrics = set(_metric_names_from_snapshot(current.scenario_snapshot))
    baseline_metrics = set(_metric_names_from_snapshot(baseline.scenario_snapshot))
    if current_metrics != baseline_metrics:
        raise HTTPException(status_code=422, detail="只能对比指标集一致的评测任务")


def _row_status(row: EvalRowResult | None) -> str | None:
    if row is None:
        return None
    if row.error is not None:
        return "error"
    if row.is_pass is True:
        return "pass"
    if row.is_pass is False:
        return "fail"
    return "unknown"


def _score_value(row: EvalRowResult | None, metric: str):
    if row is None:
        return None
    raw = (row.metric_scores or {}).get(metric)
    return raw.get("score") if isinstance(raw, dict) else raw


def _numeric_score(value):
    if value is None:
        return None
    if isinstance(value, str):
        return 1.0 if value.lower() in ("pass", "yes", "true", "1") else 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _build_row_compare_item(current_row: EvalRowResult | None, baseline_row: EvalRowResult | None) -> dict:
    row = current_row or baseline_row
    metric_names = set((current_row.metric_scores or {}).keys() if current_row else [])
    metric_names.update((baseline_row.metric_scores or {}).keys() if baseline_row else [])
    metric_deltas = {}
    for metric in sorted(metric_names):
        current_score = _score_value(current_row, metric)
        baseline_score = _score_value(baseline_row, metric)
        current_numeric = _numeric_score(current_score)
        baseline_numeric = _numeric_score(baseline_score)
        metric_deltas[metric] = {
            "current_score": current_score,
            "baseline_score": baseline_score,
            "delta": (
                round(current_numeric - baseline_numeric, 4)
                if current_numeric is not None and baseline_numeric is not None
                else None
            ),
        }
    return {
        "dataset_row_id": row.dataset_row_id,
        "row_index": row.row_index,
        "current_result_id": current_row.id if current_row else None,
        "baseline_result_id": baseline_row.id if baseline_row else None,
        "current_status": _row_status(current_row),
        "baseline_status": _row_status(baseline_row),
        "metric_deltas": metric_deltas,
        "dataset_row": row.dataset_row,
    }


def _delta(current, baseline):
    if current is None or baseline is None:
        return None
    return round(current - baseline, 4)


def _build_metric_delta(metric: str, current: dict, baseline: dict) -> dict:
    current_mean = current.get("mean")
    baseline_mean = baseline.get("mean")
    current_pass_rate = current.get("pass_rate")
    baseline_pass_rate = baseline.get("pass_rate")
    return {
        "metric": metric,
        "current_mean": current_mean,
        "baseline_mean": baseline_mean,
        "mean_delta": _delta(current_mean, baseline_mean),
        "current_pass_rate": current_pass_rate,
        "baseline_pass_rate": baseline_pass_rate,
        "pass_rate_delta": _delta(current_pass_rate, baseline_pass_rate),
        "current_error_count": int(current.get("error_count") or 0),
        "baseline_error_count": int(baseline.get("error_count") or 0),
    }
