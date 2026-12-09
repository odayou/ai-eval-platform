import asyncio
import threading
import time
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.core.database import get_db, SessionLocal
from app.core.evaluation_engine import scenario_needs_llm
from app.core.metric_kinds import metric_needs_llm as classify_metric_needs_llm
from app.core.prompt_injection import resolve_prompt_content, validate_prompt_injection
from app.core.scenario_snapshot import build_scenario_snapshot, snapshot_to_scenario_metrics
from app.models.evaluation import EvalTask
from app.models.dataset import Dataset, DatasetRow
from app.models.endpoint_target import EndpointTarget
from app.models.scenario import EvalScenario, ScenarioMetric
from app.models.llm_config import LLMConfig
from app.schemas.evaluation import EvalDebugRequest, EvalDebugResponse, EvalTaskCreate, EvalTaskResponse
from app.schemas.evaluation import EndpointEvalTargetTestRequest, EndpointEvalTargetTestResponse

router = APIRouter(prefix="/evaluations", tags=["Evaluations"])


def _launch_evaluation(task_id: int) -> None:
    """Run evaluation outside the FastAPI event loop so progress APIs stay responsive."""
    from app.core.evaluation_engine import run_evaluation

    def runner() -> None:
        asyncio.run(run_evaluation(task_id, SessionLocal))

    thread = threading.Thread(
        target=runner,
        name=f"eval-task-{task_id}",
        daemon=True,
    )
    thread.start()


def _validate_endpoint_payload(payload: EvalTaskCreate) -> None:
    if payload.evaluation_mode != "endpoint":
        return
    target_config = payload.target_config or {}
    if not str(target_config.get("endpoint_url") or "").strip():
        raise HTTPException(status_code=400, detail="接口实时评测必须配置 endpoint_url")
    if str(target_config.get("transport_mode") or "json") not in {"json", "sse"}:
        raise HTTPException(status_code=400, detail="transport_mode 仅支持 json 或 sse")
    if payload.result_save_mode not in {"task_only", "write_back"}:
        raise HTTPException(status_code=400, detail="result_save_mode 不合法")


def _snapshot_endpoint_config(payload: EvalTaskCreate, db: Session) -> tuple[dict | None, dict | None]:
    if payload.evaluation_mode != "endpoint":
        return payload.target_config, payload.response_mapping
    if not payload.endpoint_target_id:
        return payload.target_config, payload.response_mapping

    target = db.query(EndpointTarget).filter(EndpointTarget.id == payload.endpoint_target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Endpoint target not found")
    target_config = {
        "endpoint_url": target.endpoint_url,
        "transport_mode": target.transport_mode or "json",
        "authorization": target.authorization or "",
        "extra_headers": target.extra_headers or "{}",
        "request_body_template": target.request_body_template or "",
        "verify_ssl": target.verify_ssl is not False,
    }
    # 本页显式修改过的配置优先，否则用户在页面上临时取消 TLS 校验会被接口存档覆盖
    payload_config = payload.target_config or {}
    if isinstance(payload_config.get("verify_ssl"), bool):
        target_config["verify_ssl"] = payload_config["verify_ssl"]
    response_mapping = payload.response_mapping or target.response_mapping or {}
    return target_config, response_mapping


def _resolve_endpoint_test_config(
    payload: EndpointEvalTargetTestRequest,
    db: Session,
) -> tuple[dict, dict]:
    target_config = dict(payload.target_config or {})
    response_mapping = dict(payload.response_mapping or {})
    if not payload.endpoint_target_id:
        return target_config, response_mapping

    target = db.query(EndpointTarget).filter(EndpointTarget.id == payload.endpoint_target_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="Endpoint target not found")

    stored_config = {
        "endpoint_url": target.endpoint_url,
        "transport_mode": target.transport_mode or "json",
        "authorization": target.authorization or "",
        "extra_headers": target.extra_headers or "{}",
        "request_body_template": target.request_body_template or "",
        "verify_ssl": target.verify_ssl is not False,
    }
    stored_config.update({key: value for key, value in target_config.items() if value is not None})
    if not str(target_config.get("authorization") or "").strip():
        stored_config["authorization"] = target.authorization or ""

    return stored_config, response_mapping or target.response_mapping or {}


@router.get("", response_model=List[EvalTaskResponse])
def list_evaluations(db: Session = Depends(get_db)):
    return db.query(EvalTask).order_by(EvalTask.created_at.desc()).all()


def _prepare_task_payload(payload: EvalTaskCreate, db: Session):
    """校验任务配置并返回规范化参数；创建与编辑共用同一套校验规则。"""

    target_config, response_mapping = _snapshot_endpoint_config(payload, db)
    if payload.evaluation_mode == "endpoint":
        payload.target_config = target_config
        payload.response_mapping = response_mapping
    _validate_endpoint_payload(payload)

    endpoint_target = (
        db.query(EndpointTarget)
        .filter(EndpointTarget.id == payload.endpoint_target_id)
        .first()
        if payload.endpoint_target_id
        else None
    )
    try:
        prompt_injection = validate_prompt_injection(
            db, payload.prompt_injection, target_config, endpoint_target
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dataset = db.query(Dataset).filter(Dataset.id == payload.dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    scenario = (
        db.query(EvalScenario)
        .options(
            joinedload(EvalScenario.metrics).joinedload(ScenarioMetric.metric_definition)
        )
        .filter(EvalScenario.id == payload.scenario_id)
        .first()
    )
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")
    if not scenario.metrics:
        raise HTTPException(status_code=400, detail="Scenario has no metrics")

    needs_llm = scenario_needs_llm(scenario)
    if payload.llm_config_id is None:
        if needs_llm:
            raise HTTPException(
                status_code=400,
                detail="当前场景包含需要 Judge 模型的指标，请选择 LLM 配置",
            )
    elif not db.query(LLMConfig).filter(LLMConfig.id == payload.llm_config_id).first():
        raise HTTPException(status_code=404, detail="LLM config not found")

    actual_row_count = (
        db.query(DatasetRow)
        .filter(DatasetRow.dataset_id == payload.dataset_id)
        .count()
    )
    dataset.row_count = actual_row_count

    # 指定行 id：去重保序；全部不属于本数据集时拒绝，避免创建一个空任务
    selected_row_ids: list[int] | None = None
    if payload.row_ids:
        selected_row_ids = list(dict.fromkeys(int(value) for value in payload.row_ids if int(value) > 0))
        if not selected_row_ids:
            raise HTTPException(status_code=400, detail="指定的行 id 不合法")
        # 用集合求交而不是 SQL IN，避免大量 id 触发 SQLite 变量数上限（约 32766）
        existing_ids = {
            row_id
            for (row_id,) in db.query(DatasetRow.id)
            .filter(DatasetRow.dataset_id == payload.dataset_id)
            .all()
        }
        if len(existing_ids.intersection(selected_row_ids)) == 0:
            raise HTTPException(status_code=400, detail="指定的行 id 均不属于当前数据集")

    return (
        scenario,
        target_config,
        response_mapping,
        actual_row_count,
        selected_row_ids,
        prompt_injection,
    )


def _task_total_rows(selected_row_ids: list[int] | None, actual_row_count: int) -> int:
    return (
        min(len(selected_row_ids), actual_row_count)
        if selected_row_ids is not None
        else actual_row_count
    )


def _get_pending_task(task_id: int, db: Session) -> EvalTask:
    task = db.query(EvalTask).filter(EvalTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")
    if task.status != "pending":
        raise HTTPException(status_code=400, detail="只有未开始的任务可以编辑或启动")
    return task


@router.post("", response_model=EvalTaskResponse, status_code=201)
async def create_evaluation(payload: EvalTaskCreate, db: Session = Depends(get_db)):
    (
        scenario,
        target_config,
        response_mapping,
        actual_row_count,
        selected_row_ids,
        prompt_injection,
    ) = _prepare_task_payload(payload, db)

    task = EvalTask(
        name=payload.name,
        dataset_id=payload.dataset_id,
        row_ids=selected_row_ids,
        scenario_id=payload.scenario_id,
        llm_config_id=payload.llm_config_id,
        status="pending",
        total_rows=_task_total_rows(selected_row_ids, actual_row_count),
        scenario_snapshot=build_scenario_snapshot(scenario, payload.metric_overrides),
        evaluation_mode=payload.evaluation_mode,
        endpoint_target_id=payload.endpoint_target_id,
        target_config=target_config,
        response_mapping=response_mapping,
        result_save_mode=payload.result_save_mode,
        prompt_injection=prompt_injection,
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    should_run = settings.RUN_EVAL_ON_CREATE if payload.auto_run is None else payload.auto_run
    if should_run:
        _launch_evaluation(task.id)

    return task


@router.put("/{task_id}", response_model=EvalTaskResponse)
async def update_evaluation(
    task_id: int, payload: EvalTaskCreate, db: Session = Depends(get_db)
):
    """编辑未开始的任务：换配置后重新校验并重建场景快照。"""

    task = _get_pending_task(task_id, db)
    (
        scenario,
        target_config,
        response_mapping,
        actual_row_count,
        selected_row_ids,
        prompt_injection,
    ) = _prepare_task_payload(payload, db)

    task.name = payload.name
    task.dataset_id = payload.dataset_id
    task.row_ids = selected_row_ids
    task.scenario_id = payload.scenario_id
    task.llm_config_id = payload.llm_config_id
    task.total_rows = _task_total_rows(selected_row_ids, actual_row_count)
    task.scenario_snapshot = build_scenario_snapshot(scenario, payload.metric_overrides)
    task.evaluation_mode = payload.evaluation_mode
    task.endpoint_target_id = payload.endpoint_target_id
    task.target_config = target_config
    task.response_mapping = response_mapping
    task.result_save_mode = payload.result_save_mode
    task.prompt_injection = prompt_injection

    db.commit()
    db.refresh(task)
    return task


@router.post("/{task_id}/start", response_model=EvalTaskResponse)
def start_evaluation(task_id: int, db: Session = Depends(get_db)):
    """手动启动一个未开始（草稿）任务。"""

    task = _get_pending_task(task_id, db)
    _launch_evaluation(task.id)
    return task


@router.post("/test-endpoint", response_model=EndpointEvalTargetTestResponse)
async def test_endpoint_eval_target(
    payload: EndpointEvalTargetTestRequest,
    db: Session = Depends(get_db),
):
    from app.core.endpoint_eval import extract_eval_fields, invoke_endpoint

    try:
        target_config, response_mapping = _resolve_endpoint_test_config(payload, db)
        response_payload = await invoke_endpoint(payload.row_data or {}, target_config)
        extracted_fields, mapping_errors = extract_eval_fields(
            response_payload,
            response_mapping,
        )
        return EndpointEvalTargetTestResponse(
            success=True,
            message="接口调用成功",
            request_body=response_payload.get("request_body"),
            status_code=response_payload.get("status_code"),
            latency_ms=response_payload.get("latency_ms"),
            raw_response=response_payload.get("raw_response"),
            extracted_fields=extracted_fields,
            mapping_errors=mapping_errors,
        )
    except Exception as exc:
        return EndpointEvalTargetTestResponse(
            success=False,
            message=str(exc),
        )


@router.post("/debug", response_model=EvalDebugResponse)
async def debug_evaluation_flow(payload: EvalDebugRequest, db: Session = Depends(get_db)):
    """Run one dataset row through the same endpoint + Judge path without persisting a task."""
    from app.core.endpoint_eval import extract_eval_fields, invoke_endpoint
    from app.core.evaluation_engine import (
        OpenAIJudgeClient,
        _determine_pass,
        _missing_fields_for_metrics,
        build_metric,
        diagnose_metric_prompt,
    )

    started = time.time()
    errors: list[str] = []
    warnings: list[str] = []
    metric_scores: dict = {}
    judge_traces: list[dict] = []
    endpoint_trace: dict | None = None

    target_config, response_mapping = _snapshot_endpoint_config(payload, db)
    if payload.evaluation_mode == "endpoint":
        payload.target_config = target_config
        payload.response_mapping = response_mapping
    _validate_endpoint_payload(payload)

    endpoint_target = (
        db.query(EndpointTarget)
        .filter(EndpointTarget.id == payload.endpoint_target_id)
        .first()
        if payload.endpoint_target_id
        else None
    )
    try:
        prompt_injection = validate_prompt_injection(
            db, payload.prompt_injection, target_config, endpoint_target
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dataset = db.query(Dataset).filter(Dataset.id == payload.dataset_id).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    row_query = db.query(DatasetRow).filter(DatasetRow.dataset_id == payload.dataset_id)
    if payload.row_id:
        row_query = row_query.filter(DatasetRow.id == payload.row_id)
    dataset_row = row_query.order_by(DatasetRow.row_index.asc()).first()
    if not dataset_row:
        raise HTTPException(status_code=404, detail="Dataset row not found")

    scenario = (
        db.query(EvalScenario)
        .options(
            joinedload(EvalScenario.metrics).joinedload(ScenarioMetric.metric_definition)
        )
        .filter(EvalScenario.id == payload.scenario_id)
        .first()
    )
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")
    if not scenario.metrics:
        raise HTTPException(status_code=400, detail="Scenario has no metrics")

    llm_config = (
        db.query(LLMConfig).filter(LLMConfig.id == payload.llm_config_id).first()
        if payload.llm_config_id
        else None
    )
    if payload.llm_config_id and not llm_config:
        raise HTTPException(status_code=404, detail="LLM config not found")

    base_row_data = dict(dataset_row.data or {})
    row_data = {**base_row_data, "_dataset_data": base_row_data}
    if payload.evaluation_mode == "endpoint":
        try:
            invoke_data = dict(base_row_data)
            prompt_content = resolve_prompt_content(db, prompt_injection)
            if prompt_content is not None:
                invoke_data["__prompt__"] = prompt_content
            response_payload = await invoke_endpoint(invoke_data, target_config or {})
            extracted_fields, mapping_errors = extract_eval_fields(
                response_payload,
                response_mapping or {},
            )
            endpoint_trace = {
                "status": "success",
                "status_code": response_payload.get("status_code"),
                "latency_ms": response_payload.get("latency_ms"),
                "request_body": response_payload.get("request_body"),
                "raw_response": response_payload.get("raw_response"),
                "extracted_fields": extracted_fields,
                "mapping_errors": mapping_errors,
            }
            row_data = {
                **base_row_data,
                **extracted_fields,
                "_dataset_data": base_row_data,
                "_endpoint_trace": endpoint_trace,
            }
        except Exception as exc:
            error = f"接口调用失败: {str(exc)[:800]}"
            errors.append(error)
            endpoint_trace = {"status": "error", "error": error}

    scenario_snapshot = build_scenario_snapshot(scenario, payload.metric_overrides)
    scenario_metrics = snapshot_to_scenario_metrics(scenario_snapshot)
    metrics: list[tuple[str, object, ScenarioMetric]] = []
    needs_llm = False
    for scenario_metric in scenario_metrics:
        metric_def = scenario_metric.metric_definition
        try:
            kind, metric_instance = build_metric(
                metric_def,
                prompt_override=getattr(scenario_metric, "prompt_override", None),
                scenario_metric=scenario_metric,
            )
            if kind == "llm":
                needs_llm = True
            metrics.append((metric_def.name, metric_instance, scenario_metric))
        except Exception as exc:
            errors.append(f"指标 [{metric_def.display_name}] 构建失败: {str(exc)[:300]}")

    if not metrics:
        raise HTTPException(status_code=400, detail="No metrics could be built")

    missing_fields = _missing_fields_for_metrics(row_data, metrics)
    if missing_fields:
        warnings.append(f"字段缺失可能导致无法完整评分: {', '.join(missing_fields)}")

    if needs_llm and not llm_config:
        raise HTTPException(
            status_code=400,
            detail="当前场景包含需要 Judge 模型的指标，请先选择可用的 LLM 配置",
        )
    if not needs_llm:
        warnings.append("当前场景全部为确定性指标，不会调用 Judge 模型。")

    judge_client = OpenAIJudgeClient(llm_config) if needs_llm else None
    for metric_name, metric_instance, scenario_metric in metrics:
        metric_def = scenario_metric.metric_definition
        metric_warnings = diagnose_metric_prompt(
            metric_def,
            row_data,
            prompt_override=getattr(scenario_metric, "prompt_override", None),
            scenario_metric=scenario_metric,
            evaluation_mode=payload.evaluation_mode,
        )
        warnings.extend(metric_warnings)
        trace = {
            "metric_name": metric_name,
            "metric_display_name": metric_def.display_name,
            "metric_type": metric_def.metric_type,
            # 由后端分类事实源下发，前端不再自行推断
            "needs_llm": classify_metric_needs_llm(metric_def.metric_type, metric_def.name),
            "prompt_messages": None,
            "judge_raw_response": None,
            "warnings": metric_warnings,
            "error": None,
        }
        try:
            if judge_client is not None:
                judge_client.last_messages = None
                judge_client.last_raw_response = None
            result = await metric_instance.ascore(row_data, judge_client)
            value = result.value
            if isinstance(value, (int, float)):
                value = round(float(value), 4)
            metric_scores[metric_name] = {
                "score": value,
                "reason": str(result.reason or "")[:800],
            }
        except Exception as exc:
            error = str(exc)[:800]
            metric_scores[metric_name] = {"score": None, "reason": error}
            trace["error"] = error
            errors.append(f"指标 [{metric_name}] 评分失败: {error}")
        finally:
            if judge_client is not None:
                trace["prompt_messages"] = judge_client.last_messages
                trace["judge_raw_response"] = judge_client.last_raw_response
            trace["parsed_result"] = metric_scores.get(metric_name)
            judge_traces.append(trace)
        await asyncio.sleep(0)

    is_pass = _determine_pass(metric_scores, metrics)
    execution_time_ms = int((time.time() - started) * 1000)
    return EvalDebugResponse(
        success=(
            len([item for item in metric_scores.values() if item.get("score") is None]) == 0
            and not errors
            and not warnings
        ),
        message="调试完成" if not errors and not warnings else "调试完成，但存在错误或风险",
        dataset_row=dataset_row,
        row_data={key: value for key, value in row_data.items() if not str(key).startswith("_")},
        endpoint_trace=endpoint_trace,
        metric_scores=metric_scores,
        judge_traces=judge_traces,
        is_pass=is_pass,
        execution_time_ms=execution_time_ms,
        warnings=warnings,
        errors=errors,
    )


@router.get("/{task_id}", response_model=EvalTaskResponse)
def get_evaluation(task_id: int, db: Session = Depends(get_db)):
    task = db.query(EvalTask).filter(EvalTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")
    return task


@router.get("/{task_id}/logs")
def get_evaluation_logs(task_id: int, db: Session = Depends(get_db)):
    task = db.query(EvalTask).filter(EvalTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")
    return {
        "task_id": task_id,
        "status": task.status,
        "progress": task.progress or 0,
        "total_rows": task.total_rows or 0,
        "completed_rows": task.completed_rows or 0,
        "logs": task.logs or "",
    }


@router.post("/{task_id}/cancel", response_model=EvalTaskResponse)
def cancel_evaluation(task_id: int, db: Session = Depends(get_db)):
    task = db.query(EvalTask).filter(EvalTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Evaluation task not found")
    task.status = "cancelled"
    db.commit()
    db.refresh(task)
    return task
