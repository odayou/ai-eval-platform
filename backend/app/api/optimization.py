from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.evaluation import _launch_evaluation
from app.core.database import get_db
from app.core.optimization_gate import compute_report_stats, evaluate_gate
from app.core.prompt_injection import PROMPT_INJECTION_FIELD, template_has_placeholder
from app.core.thinker import (
    PromptPatchArtifact,
    apply_prompt_patch,
    build_thinker_payload,
    think_with_retry,
)
from app.models.endpoint_target import EndpointTarget
from app.models.evaluation import EvalRowResult, EvalTask
from app.models.llm_config import LLMConfig
from app.models.optimization import (
    GatePolicy,
    OptimizationCampaign,
    OptimizationIteration,
    PromptVersion,
)
from app.schemas.optimization import (
    AnnotationConfirmRequest,
    CampaignDetailResponse,
    DecideRequest,
    GatePolicyCreate,
    GatePolicyResponse,
    GatePolicyUpdate,
    IterateRequest,
    OptimizationCampaignBrief,
    OptimizationCampaignCreate,
    OptimizationIterationBrief,
    PromptVersionBrief,
    PromptVersionCreate,
    PublishRequest,
    RollbackRequest,
)

router = APIRouter(prefix="/optimization", tags=["Optimization"])


def _get_or_404(db: Session, model: Any, object_id: int, label: str) -> Any:
    item = db.query(model).filter(model.id == object_id).first()
    if item is None:
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return item


def _endpoint_config(target: EndpointTarget) -> Dict[str, Any]:
    return {
        "endpoint_url": target.endpoint_url,
        "transport_mode": target.transport_mode or "json",
        "authorization": target.authorization or "",
        "extra_headers": target.extra_headers or "{}",
        "request_body_template": target.request_body_template or "",
        "verify_ssl": target.verify_ssl is not False,
    }


def _task_row_ids(db: Session, task: EvalTask) -> List[int]:
    if task.row_ids:
        return [int(value) for value in task.row_ids]
    rows = (
        db.query(EvalRowResult.dataset_row_id)
        .filter(EvalRowResult.eval_task_id == task.id)
        .all()
    )
    return [int(row[0]) for row in rows]


def _validate_baseline(task: EvalTask) -> None:
    if task.status != "completed":
        raise HTTPException(status_code=422, detail="baseline 评测必须已完成")
    if not task.scenario_snapshot:
        raise HTTPException(status_code=422, detail="baseline 缺少场景快照，请先补齐或重跑 baseline")
    if task.evaluation_mode != "endpoint":
        raise HTTPException(status_code=422, detail="baseline 必须是接口实时评测")


def _build_split_snapshot(dev: EvalTask, holdout: EvalTask | None, db: Session) -> Dict[str, Any]:
    dev_ids = _task_row_ids(db, dev)
    holdout_ids = _task_row_ids(db, holdout) if holdout is not None else []
    if holdout is not None and dev.dataset_id == holdout.dataset_id:
        overlap = set(dev_ids).intersection(holdout_ids)
        if overlap:
            raise HTTPException(
                status_code=422,
                detail="dev 与 holdout baseline 的行 id 不能重叠，避免信息泄漏",
            )
    return {
        "method": "baseline_frozen",
        "dev": {"dataset_id": dev.dataset_id, "eval_task_id": dev.id, "row_ids": dev_ids},
        "validation": {"row_ids": []},
        "holdout": {
            "dataset_id": holdout.dataset_id if holdout else None,
            "eval_task_id": holdout.id if holdout else None,
            "row_ids": holdout_ids,
        },
        "frozen_at": datetime.now(timezone.utc).isoformat(),
    }


def _default_policy(db: Session, name: str) -> GatePolicy:
    base_name = f"{name}-默认门禁"
    candidate = base_name
    suffix = 1
    while db.query(GatePolicy).filter(GatePolicy.name == candidate).first() is not None:
        suffix += 1
        candidate = f"{base_name}-{suffix}"
    payload = GatePolicyCreate(name=candidate)
    policy = GatePolicy(**payload.model_dump())
    db.add(policy)
    db.flush()
    return policy


def _campaign_brief(db: Session, campaign: OptimizationCampaign) -> Dict[str, Any]:
    data = OptimizationCampaignBrief.model_validate(campaign).model_dump()
    iterations = (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.campaign_id == campaign.id)
        .order_by(OptimizationIteration.iteration_no.desc())
        .all()
    )
    data["last_gate_result"] = iterations[0].gate_result_json if iterations else None
    passed_versions = [
        item.candidate_prompt_version_id
        for item in iterations
        if item.candidate_prompt_version_id and (item.gate_result_json or {}).get("passed")
    ]
    data["best_prompt_version_id"] = (
        campaign.published_prompt_version_id
        or (passed_versions[0] if passed_versions else None)
        or campaign.current_prompt_version_id
    )
    return data


def _iteration_brief(db: Session, iteration: OptimizationIteration) -> Dict[str, Any]:
    data = OptimizationIterationBrief.model_validate(iteration).model_dump()
    base = (
        db.query(PromptVersion)
        .filter(PromptVersion.id == iteration.base_prompt_version_id)
        .first()
        if iteration.base_prompt_version_id
        else None
    )
    candidate = (
        db.query(PromptVersion)
        .filter(PromptVersion.id == iteration.candidate_prompt_version_id)
        .first()
        if iteration.candidate_prompt_version_id
        else None
    )
    data["base_prompt_content"] = base.content if base else None
    data["candidate_prompt_content"] = candidate.content if candidate else None

    task = (
        db.query(EvalTask).filter(EvalTask.id == iteration.eval_task_id).first()
        if iteration.eval_task_id
        else None
    )
    data["eval_task_status"] = task.status if task else None
    snapshot = iteration.report_summary_snapshot or {}
    dev_pass_rate = (snapshot.get("dev") or {}).get("pass_rate")
    data["eval_task_pass_rate"] = dev_pass_rate
    holdout_task = (
        db.query(EvalTask).filter(EvalTask.id == iteration.holdout_eval_task_id).first()
        if iteration.holdout_eval_task_id
        else None
    )
    data["holdout_task_status"] = holdout_task.status if holdout_task else None
    return data


# ======================== GatePolicy / PromptVersion ========================


@router.get("/gate-policies", response_model=List[GatePolicyResponse])
def list_gate_policies(db: Session = Depends(get_db)):
    return db.query(GatePolicy).order_by(GatePolicy.id.asc()).all()


@router.post("/gate-policies", response_model=GatePolicyResponse, status_code=201)
def create_gate_policy(payload: GatePolicyCreate, db: Session = Depends(get_db)):
    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="name 不能为空")
    if db.query(GatePolicy).filter(GatePolicy.name == payload.name).first():
        raise HTTPException(status_code=409, detail="门禁策略名称已存在")
    policy = GatePolicy(**payload.model_dump())
    db.add(policy)
    db.commit()
    db.refresh(policy)
    return policy


@router.put("/gate-policies/{policy_id}", response_model=GatePolicyResponse)
def update_gate_policy(policy_id: int, payload: GatePolicyUpdate, db: Session = Depends(get_db)):
    policy = _get_or_404(db, GatePolicy, policy_id, "Gate policy")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(policy, key, value)
    db.commit()
    db.refresh(policy)
    return policy


@router.get("/prompt-versions", response_model=List[PromptVersionBrief])
def list_prompt_versions(
    campaign_id: Optional[int] = None,
    db: Session = Depends(get_db),
):
    query = db.query(PromptVersion)
    if campaign_id is not None:
        campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
        version_ids = {campaign.initial_prompt_version_id, campaign.current_prompt_version_id}
        version_ids.discard(None)
        for iteration in (
            db.query(OptimizationIteration)
            .filter(OptimizationIteration.campaign_id == campaign.id)
            .all()
        ):
            if iteration.base_prompt_version_id:
                version_ids.add(iteration.base_prompt_version_id)
            if iteration.candidate_prompt_version_id:
                version_ids.add(iteration.candidate_prompt_version_id)
        query = query.filter(PromptVersion.id.in_(version_ids))
    return query.order_by(PromptVersion.id.asc()).all()


@router.post("/prompt-versions", response_model=PromptVersionBrief, status_code=201)
def create_prompt_version(payload: PromptVersionCreate, db: Session = Depends(get_db)):
    version = PromptVersion(
        **payload.model_dump(),
        status="draft",
    )
    db.add(version)
    db.commit()
    db.refresh(version)
    return version


# ======================== Campaign ========================


@router.get("/campaigns", response_model=List[OptimizationCampaignBrief])
def list_campaigns(db: Session = Depends(get_db)):
    campaigns = db.query(OptimizationCampaign).order_by(OptimizationCampaign.created_at.desc()).all()
    return [_campaign_brief(db, campaign) for campaign in campaigns]


@router.post("/campaigns", response_model=OptimizationCampaignBrief, status_code=201)
def create_campaign(payload: OptimizationCampaignCreate, db: Session = Depends(get_db)):
    subject = _get_or_404(db, EndpointTarget, payload.subject_endpoint_id, "Endpoint target")
    if not template_has_placeholder(_endpoint_config(subject)):
        raise HTTPException(
            status_code=422,
            detail="被测接口请求模板必须包含 {{__prompt__}} 占位符",
        )

    dev = _get_or_404(db, EvalTask, payload.dev_baseline_eval_id, "Dev baseline")
    _validate_baseline(dev)
    holdout = None
    if payload.holdout_baseline_eval_id is not None:
        holdout = _get_or_404(db, EvalTask, payload.holdout_baseline_eval_id, "Holdout baseline")
        _validate_baseline(holdout)

    if payload.thinker_llm_config_id is None and payload.thinker_endpoint_id is None:
        raise HTTPException(status_code=422, detail="至少需要配置 Thinker LLM 或 Thinker Endpoint")
    if payload.thinker_llm_config_id is not None:
        _get_or_404(db, LLMConfig, payload.thinker_llm_config_id, "Thinker LLM config")
    if payload.thinker_endpoint_id is not None:
        _get_or_404(db, EndpointTarget, payload.thinker_endpoint_id, "Thinker endpoint")

    if payload.gate_policy_id is not None:
        policy = _get_or_404(db, GatePolicy, payload.gate_policy_id, "Gate policy")
    else:
        policy = _default_policy(db, payload.name)

    if payload.initial_prompt_version_id is not None:
        initial_version = _get_or_404(
            db, PromptVersion, payload.initial_prompt_version_id, "Prompt version"
        )
    else:
        initial_version = PromptVersion(
            name=payload.initial_prompt_name or f"{payload.name}-初始提示词",
            content=payload.initial_prompt_content or "",
            status="draft",
            change_summary="优化任务初始提示词",
        )
        db.add(initial_version)
        db.flush()

    # 前置条件：被测接口当前配置必须指向一个已发布的 PromptVersion，才能回滚
    if initial_version.status == "draft":
        initial_version.status = "published"
    if subject.current_prompt_version_id is None:
        subject.current_prompt_version_id = initial_version.id

    split_snapshot = _build_split_snapshot(dev, holdout, db)
    campaign = OptimizationCampaign(
        name=payload.name,
        description=payload.description,
        subject_endpoint_id=subject.id,
        thinker_llm_config_id=payload.thinker_llm_config_id,
        thinker_endpoint_id=payload.thinker_endpoint_id,
        dev_baseline_eval_id=dev.id,
        holdout_baseline_eval_id=holdout.id if holdout else None,
        dev_dataset_version_id=dev.dataset_id,
        holdout_dataset_version_id=holdout.dataset_id if holdout else None,
        initial_prompt_version_id=initial_version.id,
        current_prompt_version_id=initial_version.id,
        gate_policy_id=policy.id,
        max_iterations=payload.max_iterations or policy.max_iterations,
        split_snapshot=split_snapshot,
        publish_history=[],
    )
    db.add(campaign)
    db.commit()
    db.refresh(campaign)
    return _campaign_brief(db, campaign)


@router.get("/campaigns/{campaign_id}", response_model=CampaignDetailResponse)
def get_campaign(campaign_id: int, db: Session = Depends(get_db)):
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    policy = _get_or_404(db, GatePolicy, campaign.gate_policy_id, "Gate policy")
    iterations = (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.campaign_id == campaign.id)
        .order_by(OptimizationIteration.iteration_no.asc())
        .all()
    )
    version_ids = {
        campaign.initial_prompt_version_id,
        campaign.current_prompt_version_id,
        campaign.published_prompt_version_id,
    }
    for iteration in iterations:
        if iteration.base_prompt_version_id:
            version_ids.add(iteration.base_prompt_version_id)
        if iteration.candidate_prompt_version_id:
            version_ids.add(iteration.candidate_prompt_version_id)
    version_ids.discard(None)
    versions = (
        db.query(PromptVersion)
        .filter(PromptVersion.id.in_(version_ids))
        .order_by(PromptVersion.id.asc())
        .all()
    )
    return CampaignDetailResponse(
        campaign=_campaign_brief(db, campaign),
        gate_policy=GatePolicyResponse.model_validate(policy),
        prompt_versions=[PromptVersionBrief.model_validate(item) for item in versions],
        iterations=[_iteration_brief(db, item) for item in iterations],
    )


# ======================== Iteration orchestration ========================


def _create_candidate_eval_task(
    db: Session,
    campaign: OptimizationCampaign,
    iteration: OptimizationIteration,
    prompt_version: PromptVersion,
    baseline: EvalTask,
    row_ids: List[int],
    label: str,
) -> EvalTask:
    if not baseline.scenario_snapshot:
        raise HTTPException(status_code=422, detail="baseline 缺少场景快照，无法创建同口径评测")
    subject = _get_or_404(db, EndpointTarget, campaign.subject_endpoint_id, "Endpoint target")
    target_config = _endpoint_config(subject)
    if not template_has_placeholder(target_config):
        raise HTTPException(status_code=422, detail="被测接口请求模板缺少 {{__prompt__}}，本轮终止")

    task = EvalTask(
        name=f"[{campaign.name}] 迭代{iteration.iteration_no}-{label}",
        dataset_id=baseline.dataset_id,
        row_ids=list(row_ids) if row_ids else None,
        scenario_id=baseline.scenario_id,
        llm_config_id=baseline.llm_config_id,
        status="pending",
        total_rows=len(row_ids) if row_ids else None,
        scenario_snapshot=copy.deepcopy(baseline.scenario_snapshot),
        evaluation_mode="endpoint",
        endpoint_target_id=subject.id,
        target_config=target_config,
        response_mapping=copy.deepcopy(baseline.response_mapping or subject.response_mapping or {}),
        result_save_mode="task_only",
        prompt_injection={
            "field": PROMPT_INJECTION_FIELD,
            "prompt_version_id": prompt_version.id,
        },
    )
    db.add(task)
    db.flush()
    _launch_evaluation(task.id)
    return task


async def _create_iteration(
    campaign_id: int,
    payload: IterateRequest,
    db: Session,
) -> Dict[str, Any]:
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    if campaign.current_iteration >= campaign.max_iterations:
        raise HTTPException(status_code=422, detail="已达到最大迭代次数")
    active = (
        db.query(OptimizationIteration)
        .filter(
            OptimizationIteration.campaign_id == campaign.id,
            OptimizationIteration.status == "EVAL_RUNNING",
        )
        .first()
    )
    if active:
        raise HTTPException(status_code=409, detail="当前已有评测中的迭代，请等待完成")

    base_version = (
        db.query(PromptVersion)
        .filter(PromptVersion.id == campaign.current_prompt_version_id)
        .first()
        or _get_or_404(
            db, PromptVersion, campaign.initial_prompt_version_id, "Initial prompt version"
        )
    )
    dev_baseline = _get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline")
    dev_row_ids = set(_task_row_ids(db, dev_baseline))
    policy = _get_or_404(db, GatePolicy, campaign.gate_policy_id, "Gate policy")
    previous = (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.campaign_id == campaign.id)
        .order_by(OptimizationIteration.iteration_no.asc())
        .all()
    )

    diagnosis = payload.diagnosis_json
    hypothesis = payload.hypothesis_json
    annotations = payload.annotation_candidates_json
    raw_patch = payload.prompt_patch_json
    thinker_raw: Optional[str] = None

    if raw_patch is None and payload.use_thinker:
        thinker_payload = build_thinker_payload(
            db,
            dev_baseline,
            base_version.content,
            previous,
            policy.max_thinker_rows,
            policy.max_context_chars,
        )
        output, thinker_raw = await think_with_retry(
            db,
            campaign,
            thinker_payload,
            base_version.content,
            dev_row_ids,
            policy.max_thinker_calls_per_iteration,
        )
        diagnosis = output.diagnosis.model_dump()
        hypothesis = output.hypothesis.model_dump()
        annotations = [item.model_dump() for item in output.annotation_candidates]
        raw_patch = output.prompt_patch.model_dump()

    if raw_patch is None:
        raise HTTPException(status_code=422, detail="请提供 prompt_patch_json，或开启 Thinker 自动生成")
    try:
        patch = PromptPatchArtifact.model_validate(raw_patch)
        candidate_content = apply_prompt_patch(base_version.content, patch)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    annotation_values = annotations or []
    invalid_rows = sorted(
        {int(item.get("row_id")) for item in annotation_values if item.get("row_id") is not None}
        - dev_row_ids
    )
    if invalid_rows:
        raise HTTPException(status_code=422, detail=f"标注建议包含非 dev 数据集行: {invalid_rows}")

    iteration = OptimizationIteration(
        campaign_id=campaign.id,
        iteration_no=campaign.current_iteration + 1,
        status="PENDING",
        diagnosis_json=diagnosis or {},
        hypothesis_json=hypothesis or {},
        annotation_candidates_json=annotation_values,
        confirmed_annotations_json=[],
        prompt_patch_json=raw_patch,
        base_prompt_version_id=base_version.id,
    )
    db.add(iteration)
    db.flush()

    candidate_version = PromptVersion(
        name=f"{base_version.name}-iter{iteration.iteration_no}",
        version=f"iter-{iteration.iteration_no}",
        content=candidate_content,
        parent_version_id=base_version.id,
        status="candidate",
        change_summary=(hypothesis or {}).get("statement") or payload.note or "提示词迭代候选",
        source_iteration_id=iteration.id,
    )
    db.add(candidate_version)
    db.flush()

    iteration.candidate_prompt_version_id = candidate_version.id
    task = _create_candidate_eval_task(
        db,
        campaign,
        iteration,
        candidate_version,
        dev_baseline,
        sorted(dev_row_ids),
        "dev",
    )
    iteration.eval_task_id = task.id
    iteration.status = "EVAL_RUNNING"
    if thinker_raw is not None:
        diagnosis = diagnosis or {}
        diagnosis["thinker_raw_preview"] = thinker_raw[:500]
        iteration.diagnosis_json = diagnosis
    campaign.current_iteration = iteration.iteration_no
    campaign.status = "EVALUATING"
    campaign.current_prompt_version_id = candidate_version.id
    db.commit()
    db.refresh(iteration)
    return _iteration_brief(db, iteration)


@router.post("/campaigns/{campaign_id}/iterate", response_model=OptimizationIterationBrief)
async def iterate_campaign(campaign_id: int, payload: IterateRequest, db: Session = Depends(get_db)):
    return await _create_iteration(campaign_id, payload, db)


@router.post("/campaigns/{campaign_id}/prompt-patches/accept", response_model=OptimizationIterationBrief)
async def accept_prompt_patch(campaign_id: int, payload: IterateRequest, db: Session = Depends(get_db)):
    payload.use_thinker = False
    return await _create_iteration(campaign_id, payload, db)


@router.get(
    "/campaigns/{campaign_id}/iterations/{iteration_id}",
    response_model=OptimizationIterationBrief,
)
def get_iteration(campaign_id: int, iteration_id: int, db: Session = Depends(get_db)):
    iteration = _get_iteration(campaign_id, iteration_id, db)
    return _iteration_brief(db, iteration)


def _get_iteration(campaign_id: int, iteration_id: int, db: Session) -> OptimizationIteration:
    iteration = (
        db.query(OptimizationIteration)
        .filter(
            OptimizationIteration.id == iteration_id,
            OptimizationIteration.campaign_id == campaign_id,
        )
        .first()
    )
    if iteration is None:
        raise HTTPException(status_code=404, detail="Iteration not found")
    return iteration


@router.post(
    "/campaigns/{campaign_id}/iterations/{iteration_id}/refresh",
    response_model=OptimizationIterationBrief,
)
def refresh_iteration(campaign_id: int, iteration_id: int, db: Session = Depends(get_db)):
    iteration = _get_iteration(campaign_id, iteration_id, db)
    if iteration.status not in {"EVAL_RUNNING"}:
        return _iteration_brief(db, iteration)

    task = (
        db.query(EvalTask).filter(EvalTask.id == iteration.eval_task_id).first()
        if iteration.eval_task_id
        else None
    )
    if task is None:
        raise HTTPException(status_code=422, detail="迭代缺少评测任务")
    if task.status not in {"completed", "failed", "cancelled"}:
        return _iteration_brief(db, iteration)

    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    policy = _get_or_404(db, GatePolicy, campaign.gate_policy_id, "Gate policy")
    dev_baseline = _get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline")

    if task.status in {"failed", "cancelled"}:
        iteration.gate_result_json = {
            "passed": False,
            "checks": [
                {
                    "name": "eval_task_status",
                    "passed": False,
                    "detail": f"候选评测状态为 {task.status}: {task.error_message or ''}",
                }
            ],
        }
        iteration.status = "DISCARDED"
        iteration.decision_reason = "候选评测未成功完成"
        campaign.status = "REJECTED"
        db.commit()
        return _iteration_brief(db, iteration)

    dev_stats = compute_report_stats(task, _load_rows(db, task))
    baseline_stats = compute_report_stats(dev_baseline, _load_rows(db, dev_baseline))
    iteration.report_summary_snapshot = {
        "dev": dev_stats,
        "baseline": baseline_stats,
    }
    gate = evaluate_gate(db, task, dev_baseline, policy)

    holdout_baseline = None
    if campaign.holdout_baseline_eval_id is not None:
        holdout_baseline = _get_or_404(
            db, EvalTask, campaign.holdout_baseline_eval_id, "Holdout baseline"
        )

    if gate["passed"] and holdout_baseline is not None:
        holdout_task = None
        if iteration.holdout_eval_task_id:
            holdout_task = (
                db.query(EvalTask).filter(EvalTask.id == iteration.holdout_eval_task_id).first()
            )
        if holdout_task is None and iteration.holdout_attempts < 3:
            candidate_version = _get_or_404(
                db, PromptVersion, iteration.candidate_prompt_version_id, "Candidate prompt"
            )
            holdout_ids = _task_row_ids(db, holdout_baseline)
            holdout_task = _create_candidate_eval_task(
                db,
                campaign,
                iteration,
                candidate_version,
                holdout_baseline,
                holdout_ids,
                "holdout",
            )
            iteration.holdout_eval_task_id = holdout_task.id
            iteration.holdout_attempts += 1
            gate["passed"] = False
            gate["holdout"] = {"applied": False, "passed": None, "status": "running"}
            gate["checks"].append(
                {
                    "name": "holdout_evaluation",
                    "passed": False,
                    "detail": "dev 门禁通过，holdout 验收评测已启动",
                }
            )
            iteration.gate_result_json = gate
            iteration.status = "EVAL_RUNNING"
            db.commit()
            return _iteration_brief(db, iteration)

        if holdout_task is not None:
            if holdout_task.status == "completed":
                gate = evaluate_gate(
                    db,
                    task,
                    dev_baseline,
                    policy,
                    holdout_current=holdout_task,
                    holdout_baseline=holdout_baseline,
                )
                holdout_stats = compute_report_stats(holdout_task, _load_rows(db, holdout_task))
                iteration.report_summary_snapshot["holdout"] = holdout_stats
            else:
                gate["passed"] = False
                gate["checks"].append(
                    {
                        "name": "holdout_evaluation",
                        "passed": False,
                        "detail": f"holdout 评测状态 {holdout_task.status}",
                    }
                )

    iteration.gate_result_json = gate
    iteration.status = "GATE_PASSED" if gate["passed"] else "GATE_FAILED"
    campaign.status = "GATE_CHECKING"
    db.commit()
    return _iteration_brief(db, iteration)


def _load_rows(db: Session, task: EvalTask) -> list[EvalRowResult]:
    return db.query(EvalRowResult).filter(EvalRowResult.eval_task_id == task.id).all()


def _publish_iteration(
    db: Session,
    campaign: OptimizationCampaign,
    iteration: OptimizationIteration,
    reason: str | None,
) -> None:
    gate = iteration.gate_result_json or {}
    if not gate.get("passed"):
        raise HTTPException(status_code=422, detail="门禁未通过，不允许发布")
    if campaign.holdout_baseline_eval_id is not None and not (gate.get("holdout") or {}).get("applied"):
        raise HTTPException(status_code=422, detail="holdout 验收尚未完成，不允许发布")
    if iteration.decision not in {"accept", "publish"}:
        raise HTTPException(status_code=422, detail="只有已接受的迭代可以发布")

    version = _get_or_404(
        db, PromptVersion, iteration.candidate_prompt_version_id, "Candidate prompt"
    )
    target = _get_or_404(db, EndpointTarget, campaign.subject_endpoint_id, "Endpoint target")
    previous_id = target.current_prompt_version_id
    version.status = "published"
    target.current_prompt_version_id = version.id
    campaign.published_prompt_version_id = version.id
    campaign.current_prompt_version_id = version.id
    campaign.status = "PUBLISHED"
    iteration.decision = "publish"
    iteration.decision_reason = reason or "门禁通过后发布"
    history = list(campaign.publish_history or [])
    history.append(
        {
            "action": "publish",
            "from_prompt_version_id": previous_id,
            "to_prompt_version_id": version.id,
            "iteration_id": iteration.id,
            "reason": iteration.decision_reason,
            "at": datetime.now(timezone.utc).isoformat(),
        }
    )
    campaign.publish_history = history


@router.post(
    "/campaigns/{campaign_id}/iterations/{iteration_id}/decide",
    response_model=OptimizationIterationBrief,
)
def decide_iteration(
    campaign_id: int,
    iteration_id: int,
    payload: DecideRequest,
    db: Session = Depends(get_db),
):
    iteration = _get_iteration(campaign_id, iteration_id, db)
    if iteration.decision:
        return _iteration_brief(db, iteration)

    gate = iteration.gate_result_json or {}
    if payload.action == "gate":
        if iteration.status not in {"GATE_PASSED", "GATE_FAILED"}:
            raise HTTPException(status_code=409, detail="请先刷新判定，等待门禁结果")
        decision = "accept" if gate.get("passed") else "reject"
    elif payload.action == "accept":
        if not gate.get("passed"):
            raise HTTPException(status_code=422, detail="门禁未通过，不能人工接受")
        decision = "accept"
    else:
        decision = "reject"

    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    iteration.decision = decision
    iteration.decision_reason = payload.reason or f"按门禁结果判定: {decision}"
    if decision == "accept":
        campaign.status = "ACCEPTED"
        if gate.get("auto_publish_allowed"):
            _publish_iteration(db, campaign, iteration, "auto_publish")
    else:
        campaign.status = "REJECTED"
    db.commit()
    return _iteration_brief(db, iteration)


@router.post("/campaigns/{campaign_id}/publish", response_model=OptimizationIterationBrief)
def publish_campaign(
    campaign_id: int,
    payload: PublishRequest,
    db: Session = Depends(get_db),
):
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    if payload.iteration_id is not None:
        iteration = _get_iteration(campaign_id, payload.iteration_id, db)
    else:
        iteration = (
            db.query(OptimizationIteration)
            .filter(
                OptimizationIteration.campaign_id == campaign.id,
                OptimizationIteration.decision.in_(["accept", "publish"]),
            )
            .order_by(OptimizationIteration.iteration_no.desc())
            .first()
        )
        if iteration is None:
            raise HTTPException(status_code=409, detail="没有可发布的已接受迭代")
    _publish_iteration(db, campaign, iteration, payload.reason)
    db.commit()
    return _iteration_brief(db, iteration)


@router.post("/campaigns/{campaign_id}/rollback", response_model=OptimizationCampaignBrief)
def rollback_campaign(
    campaign_id: int,
    payload: RollbackRequest,
    db: Session = Depends(get_db),
):
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    history = list(campaign.publish_history or [])
    target_version_id = payload.prompt_version_id
    if target_version_id is None:
        for event in reversed(history):
            if event.get("action") == "publish" and event.get("from_prompt_version_id"):
                target_version_id = event["from_prompt_version_id"]
                break
        if target_version_id is None:
            target_version_id = campaign.initial_prompt_version_id
        if target_version_id is None:
            raise HTTPException(status_code=422, detail="没有可回滚的历史提示词版本，请显式指定")

    version = _get_or_404(db, PromptVersion, target_version_id, "Prompt version")
    if version.status != "published":
        raise HTTPException(status_code=422, detail="只能回滚到已发布的提示词版本")

    lineage = {campaign.initial_prompt_version_id}
    for iteration in (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.campaign_id == campaign.id)
        .all()
    ):
        if iteration.candidate_prompt_version_id:
            lineage.add(iteration.candidate_prompt_version_id)
    if version.id not in lineage:
        raise HTTPException(status_code=422, detail="目标版本不属于本优化任务的版本链")

    target = _get_or_404(db, EndpointTarget, campaign.subject_endpoint_id, "Endpoint target")
    previous_id = target.current_prompt_version_id
    target.current_prompt_version_id = version.id
    campaign.published_prompt_version_id = version.id
    campaign.current_prompt_version_id = version.id
    campaign.status = "ROLLED_BACK"
    history.append(
        {
            "action": "rollback",
            "from_prompt_version_id": previous_id,
            "to_prompt_version_id": version.id,
            "reason": payload.reason or "人工回滚",
            "at": datetime.now(timezone.utc).isoformat(),
        }
    )
    campaign.publish_history = history
    db.commit()
    return _campaign_brief(db, campaign)


@router.post("/campaigns/{campaign_id}/annotations/confirm")
def confirm_annotations(
    campaign_id: int,
    payload: AnnotationConfirmRequest,
    db: Session = Depends(get_db),
):
    iteration = _get_iteration(campaign_id, payload.iteration_id, db)
    candidates = iteration.annotation_candidates_json or []
    requested = set(payload.annotation_ids)
    available = {int(item.get("row_id")) for item in candidates if item.get("row_id") is not None}
    missing = sorted(requested - available)
    if missing:
        raise HTTPException(status_code=422, detail=f"标注候选中不存在这些行: {missing}")

    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    dev_baseline = _get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline")
    dev_row_ids = set(_task_row_ids(db, dev_baseline))
    if requested - dev_row_ids:
        raise HTTPException(status_code=422, detail="不能确认非 dev 数据集行的标注")

    confirmed = [item for item in candidates if int(item.get("row_id")) in requested]
    iteration.confirmed_annotations_json = confirmed
    db.commit()
    return {"iteration_id": iteration.id, "confirmed_count": len(confirmed), "items": confirmed}
