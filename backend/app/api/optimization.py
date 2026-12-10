from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, selectinload

from app.api.evaluation import _launch_evaluation
from app.core.database import get_db
from app.core.optimization_gate import compute_report_stats, evaluate_gate
from app.core.optimization_orchestrator import is_running, start_auto_loop
from app.core.prompt_extraction import PromptExtractionError, extract_prompt_from_config
from app.core.prompt_injection import PROMPT_INJECTION_FIELD, template_has_placeholder
from app.core.scenario_snapshot import build_scenario_snapshot
from app.core.thinker import (
    PromptPatchArtifact,
    ThinkerBudgetExceeded,
    apply_prompt_patch,
    build_thinker_payload,
    think_with_retry,
)
from app.models.dataset import Dataset, DatasetRow
from app.models.endpoint_target import EndpointTarget
from app.models.evaluation import EvalRowResult, EvalTask
from app.models.scenario import EvalScenario
from app.models.llm_config import LLMConfig
from app.models.optimization import (
    AnnotationVersion,
    AuditLog,
    DatasetRowAnnotation,
    GatePolicy,
    OptimizationCampaign,
    OptimizationIteration,
    PromptVersion,
)
from app.schemas.optimization import (
    AnnotationConfirmRequest,
    AnnotationUpsertRequest,
    AnnotationVersionResponse,
    AuditLogResponse,
    CampaignDetailResponse,
    DatasetRowAnnotationResponse,
    DecideRequest,
    GatePolicyCreate,
    GatePolicyResponse,
    GatePolicyUpdate,
    IterateRequest,
    OptimizationCampaignBrief,
    OptimizationCampaignCreate,
    OptimizationIterationBrief,
    PromptPreviewRequest,
    PromptPreviewResponse,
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


def _digest(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _audit(
    db: Session,
    action: str,
    resource_type: str,
    resource_id: Any,
    payload: Any = None,
    result_ref: Any = None,
    idempotency_key: Optional[str] = None,
) -> None:
    db.add(
        AuditLog(
            actor_type="user",
            actor_id="platform-user",
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            input_digest=_digest(payload) if payload is not None else None,
            result_ref=json.dumps(result_ref, ensure_ascii=False, default=str)[:1000]
            if result_ref is not None
            else None,
            idempotency_key=idempotency_key,
        )
    )


def _upsert_annotation_rows(
    db: Session,
    dataset_id: int,
    campaign: OptimizationCampaign,
    iteration: OptimizationIteration,
    items: List[dict[str, Any]],
) -> List[DatasetRowAnnotation]:
    rows: List[DatasetRowAnnotation] = []
    now = datetime.now(timezone.utc)
    for value in items:
        row_id = int(value["row_id"])
        annotation = (
            db.query(DatasetRowAnnotation)
            .filter(
                DatasetRowAnnotation.campaign_id == campaign.id,
                DatasetRowAnnotation.iteration_id == iteration.id,
                DatasetRowAnnotation.dataset_row_id == row_id,
            )
            .first()
        )
        if annotation is None:
            annotation = DatasetRowAnnotation(
                campaign_id=campaign.id,
                iteration_id=iteration.id,
                dataset_id=dataset_id,
                dataset_row_id=row_id,
            )
            db.add(annotation)
        annotation.expected_answer = value.get("expected_answer") or ""
        annotation.rationale = value.get("rationale") or ""
        annotation.status = str(value.get("status") or "candidate")
        annotation.source = str(value.get("source") or "human")
        annotation.confidence = value.get("confidence")
        annotation.updated_at = now
        rows.append(annotation)
    db.flush()
    return rows


def _sync_annotation_version(
    db: Session,
    campaign: OptimizationCampaign,
    iteration: OptimizationIteration,
    note: Optional[str] = None,
) -> AnnotationVersion:
    all_rows = (
        db.query(DatasetRowAnnotation)
        .filter(
            DatasetRowAnnotation.campaign_id == campaign.id,
            DatasetRowAnnotation.iteration_id == iteration.id,
        )
        .all()
    )
    confirmed_ids = [row.id for row in all_rows if row.status == "confirmed"]
    version = (
        db.query(AnnotationVersion)
        .filter(
            AnnotationVersion.campaign_id == campaign.id,
            AnnotationVersion.iteration_id == iteration.id,
        )
        .first()
    )
    if version is None:
        version = AnnotationVersion(
            campaign_id=campaign.id,
            iteration_id=iteration.id,
            version=f"iter-{iteration.iteration_no}-annotations",
        )
        db.add(version)
    version.annotation_ids = confirmed_ids
    version.annotation_count = len(confirmed_ids)
    version.note = note or f"迭代 {iteration.iteration_no} 人工确认标注"
    db.flush()

    for row in all_rows:
        row.annotation_version_id = version.id if row.id in confirmed_ids else None
    db.flush()
    return version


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


def _resolve_initial_prompt(
    db: Session,
    payload: Any,
    config_source: Dict[str, Any],
    dev: Optional[EvalTask],
) -> tuple[PromptVersion, Dict[str, Any], str]:
    """解析初始提示词与注入版配置。

    优先级：显式版本 > 显式正文 > baseline 已注入版本 > 从模板抽取。
    返回 (初始版本, 注入版配置, 来源标记)。
    """
    try:
        extraction = extract_prompt_from_config(config_source, payload.prompt_field_path)
    except PromptExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    injected_config = extraction["injected_config"]
    extracted_text = extraction["prompt_text"]

    if payload.initial_prompt_version_id is not None:
        version = _get_or_404(
            db, PromptVersion, payload.initial_prompt_version_id, "Prompt version"
        )
        if extracted_text and extracted_text.strip() != (version.content or "").strip():
            raise HTTPException(
                status_code=422,
                detail="所选提示词版本与 baseline 中写死的提示词不一致，会造成门禁口径错配；"
                "请改用自动切分模式，或选择与 baseline 一致的提示词版本",
            )
        if dev is not None and dev.prompt_injection:
            baseline_version_id = int(dev.prompt_injection.get("prompt_version_id") or 0)
            if baseline_version_id and baseline_version_id != version.id:
                raise HTTPException(
                    status_code=422,
                    detail="所选提示词版本与 baseline 实际注入的版本不一致，会造成门禁口径错配",
                )
        return version, injected_config, "explicit_version"

    if (payload.initial_prompt_content or "").strip():
        content = payload.initial_prompt_content.strip()
        if extracted_text and extracted_text.strip() != content:
            raise HTTPException(
                status_code=422,
                detail="填写的初始提示词与 baseline 中写死的提示词不一致，会造成门禁口径错配；"
                "请改用自动切分模式，或填写与 baseline 一致的提示词",
            )
        version = PromptVersion(
            name=(payload.initial_prompt_name or "").strip()
            or f"{payload.name}-初始提示词",
            content=content,
            status="draft",
            change_summary="优化任务初始提示词",
        )
        db.add(version)
        db.flush()
        return version, injected_config, "explicit_content"

    if extracted_text:
        version = PromptVersion(
            name=(payload.initial_prompt_name or "").strip()
            or f"{payload.name}-自动抽取提示词",
            content=extracted_text,
            status="draft",
            change_summary=f"从被测接口模板字段 {extraction['field_path']} 自动抽取",
        )
        db.add(version)
        db.flush()
        return version, injected_config, f"extracted:{extraction['field_path']}"

    if dev is not None and dev.prompt_injection:
        version_id = int(dev.prompt_injection.get("prompt_version_id") or 0)
        version = _get_or_404(db, PromptVersion, version_id, "Baseline prompt version")
        return version, injected_config, "baseline_injection"

    raise HTTPException(
        status_code=422,
        detail="未能自动识别初始提示词：被测接口模板既无 {{__prompt__}} 占位符，"
        "也未找到可抽取的 system 提示词；请填写初始提示词正文或指定 prompt_field_path",
    )


def _get_validation_baseline(
    db: Session, campaign: OptimizationCampaign
) -> Optional[EvalTask]:
    """自动切分模式的 validation baseline；手动模式没有则返回 None。"""
    snapshot = campaign.split_snapshot or {}
    validation = snapshot.get("validation") or {}
    task_id = validation.get("eval_task_id")
    if not task_id:
        return None
    return db.query(EvalTask).filter(EvalTask.id == int(task_id)).first()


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


def _hash_key(row_id: int, split_key: str) -> str:
    return hashlib.sha256(f"{row_id}:{split_key}".encode("utf-8")).hexdigest()


def _split_dataset_rows(
    db: Session,
    dataset_id: int,
    split_key: str,
    slice_field: Optional[str],
) -> Dict[str, List[int]]:
    """按 dataset_row_id + split_key 哈希切分，并按分片字段分层。"""

    rows = db.query(DatasetRow).filter(DatasetRow.dataset_id == dataset_id).all()
    if not rows:
        raise HTTPException(status_code=422, detail="数据集没有可切分的数据行")

    total = len(rows)
    if total >= 50:
        ratios = (0.6, 0.2, 0.2)
    elif total >= 20:
        ratios = (0.7, 0.0, 0.3)
    else:
        ratios = (1.0, 0.0, 0.0)

    groups: Dict[str, List[DatasetRow]] = defaultdict(list)
    field = str(slice_field or "").strip()
    for row in rows:
        data = row.data if isinstance(row.data, dict) else {}
        value = data.get(field) if field else None
        group_key = str(value) if value not in (None, "") else "__all__"
        groups[group_key].append(row)

    result: Dict[str, List[int]] = {"dev": [], "validation": [], "holdout": []}
    for group_rows in groups.values():
        ordered = sorted(group_rows, key=lambda item: _hash_key(int(item.id), split_key))
        count = len(ordered)
        dev_count = max(1, int(count * ratios[0])) if count else 0
        validation_count = int(count * ratios[1]) if count else 0
        holdout_count = count - dev_count - validation_count
        result["dev"].extend(int(item.id) for item in ordered[:dev_count])
        result["validation"].extend(
            int(item.id) for item in ordered[dev_count:dev_count + validation_count]
        )
        result["holdout"].extend(
            int(item.id) for item in ordered[dev_count + validation_count:]
        )

    # 小样本/分片偏斜时保证总体比例不失真
    if total >= 20 and not result["holdout"] and result["dev"]:
        moved = result["dev"].pop()
        result["holdout"].append(moved)
    if total >= 50 and not result["validation"] and len(result["dev"]) > 2:
        moved = result["dev"].pop()
        result["validation"].append(moved)

    return result


def _create_auto_baselines(
    db: Session,
    payload: Any,
    subject: EndpointTarget,
    initial_version: PromptVersion,
    split_key: str,
    target_config: Dict[str, Any] | None = None,
) -> tuple[Dict[str, int], Dict[str, Any]]:
    dataset = _get_or_404(db, Dataset, int(payload.dataset_id), "Dataset")
    scenario = _get_or_404(db, EvalScenario, int(payload.scenario_id), "Scenario")
    llm_config = _get_or_404(
        db, LLMConfig, int(payload.baseline_llm_config_id), "Baseline LLM config"
    )
    split = _split_dataset_rows(db, dataset.id, split_key, payload.split_field)
    scenario_snapshot = build_scenario_snapshot(scenario)
    subject_config = copy.deepcopy(target_config or _endpoint_config(subject))

    task_ids: Dict[str, int] = {}
    for split_name in ("dev", "validation", "holdout"):
        row_ids = split[split_name]
        if not row_ids:
            continue
        task = EvalTask(
            name=f"[{payload.name}] {split_name} baseline(auto)",
            dataset_id=dataset.id,
            row_ids=row_ids,
            scenario_id=scenario.id,
            llm_config_id=llm_config.id,
            status="pending",
            total_rows=len(row_ids),
            scenario_snapshot=copy.deepcopy(scenario_snapshot),
            evaluation_mode="endpoint",
            endpoint_target_id=subject.id,
            target_config=copy.deepcopy(subject_config),
            response_mapping=copy.deepcopy(subject.response_mapping or {}),
            result_save_mode="task_only",
            prompt_injection={
                "field": PROMPT_INJECTION_FIELD,
                "prompt_version_id": initial_version.id,
            },
        )
        db.add(task)
        db.flush()
        task_ids[split_name] = task.id

    split_snapshot = {
        "method": "hash_auto_split",
        "split_key": split_key,
        "slice_field": str(payload.split_field or "").strip() or None,
        "sample_count": sum(len(value) for value in split.values()),
        "dev": {"dataset_id": dataset.id, "eval_task_id": task_ids.get("dev"), "row_ids": split["dev"]},
        "validation": {
            "dataset_id": dataset.id,
            "eval_task_id": task_ids.get("validation"),
            "row_ids": split["validation"],
        },
        "holdout": {
            "dataset_id": dataset.id,
            "eval_task_id": task_ids.get("holdout"),
            "row_ids": split["holdout"],
        },
        "frozen_at": datetime.now(timezone.utc).isoformat(),
    }
    return task_ids, split_snapshot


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
    # 关系在 list/detail 中通过 selectinload 预加载，避免逐 campaign 查询 iterations
    iterations = list(reversed(campaign.iterations))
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


def _iteration_brief(
    db: Session,
    iteration: OptimizationIteration,
    version_map: Optional[Dict[int, PromptVersion]] = None,
    task_map: Optional[Dict[int, EvalTask]] = None,
) -> Dict[str, Any]:
    data = OptimizationIterationBrief.model_validate(iteration).model_dump()
    version_map = version_map or {}
    task_map = task_map or {}

    def _get_version(version_id: Optional[int]) -> Optional[PromptVersion]:
        if not version_id:
            return None
        if version_id in version_map:
            return version_map[version_id]
        return db.query(PromptVersion).filter(PromptVersion.id == version_id).first()

    def _get_task(task_id: Optional[int]) -> Optional[EvalTask]:
        if not task_id:
            return None
        if task_id in task_map:
            return task_map[task_id]
        return db.query(EvalTask).filter(EvalTask.id == task_id).first()

    base = _get_version(iteration.base_prompt_version_id)
    candidate = _get_version(iteration.candidate_prompt_version_id)
    data["base_prompt_content"] = base.content if base else None
    data["candidate_prompt_content"] = candidate.content if candidate else None

    task = _get_task(iteration.eval_task_id)
    data["eval_task_status"] = task.status if task else None
    snapshot = iteration.report_summary_snapshot or {}
    data["eval_task_pass_rate"] = (snapshot.get("dev") or {}).get("pass_rate")
    validation_task = _get_task(iteration.validation_eval_task_id)
    data["validation_task_status"] = validation_task.status if validation_task else None
    holdout_task = _get_task(iteration.holdout_eval_task_id)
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
    campaigns = (
        db.query(OptimizationCampaign)
        .options(selectinload(OptimizationCampaign.iterations))
        .order_by(OptimizationCampaign.created_at.desc())
        .all()
    )
    return [_campaign_brief(db, campaign) for campaign in campaigns]


@router.post("/prompt-preview", response_model=PromptPreviewResponse)
def preview_prompt(payload: PromptPreviewRequest, db: Session = Depends(get_db)):
    """预览将被抽取的提示词与注入版模板，不写库。"""
    subject = _get_or_404(db, EndpointTarget, payload.subject_endpoint_id, "Endpoint target")
    dev: Optional[EvalTask] = None
    if payload.dev_baseline_eval_id is not None:
        dev = _get_or_404(db, EvalTask, payload.dev_baseline_eval_id, "Dev baseline")
    config_source = copy.deepcopy(
        (dev.target_config if dev is not None else None) or _endpoint_config(subject)
    )
    try:
        extraction = extract_prompt_from_config(config_source, payload.prompt_field_path)
    except PromptExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    version_id: Optional[int] = None
    if extraction["prompt_text"] is None and dev is not None and dev.prompt_injection:
        version_id = int(dev.prompt_injection.get("prompt_version_id") or 0) or None

    template = str(
        (extraction["injected_config"] or {}).get("request_body_template") or ""
    )
    return PromptPreviewResponse(
        prompt_text=extraction["prompt_text"],
        field_path=extraction["field_path"],
        source=extraction["source"],
        prompt_version_id=version_id,
        injected_request_body_template=template,
        already_injected=extraction["prompt_text"] is None,
    )


@router.post("/campaigns", response_model=OptimizationCampaignBrief, status_code=201)
def create_campaign(payload: OptimizationCampaignCreate, db: Session = Depends(get_db)):
    subject = _get_or_404(db, EndpointTarget, payload.subject_endpoint_id, "Endpoint target")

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

    # 手动模式先取 baseline，用它的冻结配置作为提示词抽取来源
    dev: Optional[EvalTask] = None
    holdout: Optional[EvalTask] = None
    if payload.dev_baseline_eval_id is not None:
        dev = _get_or_404(db, EvalTask, payload.dev_baseline_eval_id, "Dev baseline")
        _validate_baseline(dev)
        if payload.holdout_baseline_eval_id is not None:
            holdout = _get_or_404(
                db, EvalTask, payload.holdout_baseline_eval_id, "Holdout baseline"
            )
            _validate_baseline(holdout)

    config_source = copy.deepcopy(
        (dev.target_config if dev is not None else None) or _endpoint_config(subject)
    )
    initial_version, injected_config, prompt_source = _resolve_initial_prompt(
        db, payload, config_source, dev
    )

    # 前置条件：被测接口当前配置必须指向一个已发布的 PromptVersion，才能回滚
    if initial_version.status == "draft":
        initial_version.status = "published"
    if subject.current_prompt_version_id is None:
        subject.current_prompt_version_id = initial_version.id

    auto_baseline_task_ids: Dict[str, int] = {}
    if dev is None:
        split_key = payload.split_seed or f"campaign:{payload.name}:{uuid.uuid4().hex}"
        auto_baseline_task_ids, split_snapshot = _create_auto_baselines(
            db, payload, subject, initial_version, split_key, injected_config
        )
        dev = _get_or_404(db, EvalTask, auto_baseline_task_ids["dev"], "Dev baseline")
        if auto_baseline_task_ids.get("holdout"):
            holdout = _get_or_404(
                db, EvalTask, auto_baseline_task_ids["holdout"], "Holdout baseline"
            )
    else:
        split_snapshot = _build_split_snapshot(dev, holdout, db)

    if not template_has_placeholder(injected_config):
        raise HTTPException(
            status_code=422,
            detail="注入版接口配置缺少 {{__prompt__}}，无法创建迭代评测",
        )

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
        thinker_token_budget=payload.thinker_token_budget,
        split_snapshot=split_snapshot,
        publish_history=[],
        subject_config_snapshot=copy.deepcopy(injected_config),
    )
    db.add(campaign)
    _audit(
        db,
        "campaign.create",
        "optimization_campaign",
        campaign.id,
        {**payload.model_dump(), "prompt_source": prompt_source},
        result_ref={"status": campaign.status, "prompt_source": prompt_source},
        idempotency_key=f"campaign:{payload.name}",
    )
    db.commit()
    if auto_baseline_task_ids and payload.auto_run_baselines:
        for task_id in auto_baseline_task_ids.values():
            _launch_evaluation(task_id)
    db.refresh(campaign)
    return _campaign_brief(db, campaign)


@router.get("/campaigns/{campaign_id}", response_model=CampaignDetailResponse)
def get_campaign(campaign_id: int, db: Session = Depends(get_db)):
    campaign = (
        db.query(OptimizationCampaign)
        .options(selectinload(OptimizationCampaign.iterations))
        .filter(OptimizationCampaign.id == campaign_id)
        .first()
    )
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    policy = _get_or_404(db, GatePolicy, campaign.gate_policy_id, "Gate policy")
    iterations = list(campaign.iterations)
    version_ids = {
        campaign.initial_prompt_version_id,
        campaign.current_prompt_version_id,
        campaign.published_prompt_version_id,
    }
    task_ids: set[int] = set()
    for iteration in iterations:
        if iteration.base_prompt_version_id:
            version_ids.add(iteration.base_prompt_version_id)
        if iteration.candidate_prompt_version_id:
            version_ids.add(iteration.candidate_prompt_version_id)
        if iteration.eval_task_id:
            task_ids.add(iteration.eval_task_id)
        if iteration.holdout_eval_task_id:
            task_ids.add(iteration.holdout_eval_task_id)
    version_ids.discard(None)
    versions = (
        db.query(PromptVersion)
        .filter(PromptVersion.id.in_(version_ids))
        .order_by(PromptVersion.id.asc())
        .all()
    )
    version_map = {item.id: item for item in versions}
    task_map: Dict[int, EvalTask] = {}
    if task_ids:
        task_map = {
            item.id: item
            for item in db.query(EvalTask).filter(EvalTask.id.in_(task_ids)).all()
        }
    annotations = (
        db.query(DatasetRowAnnotation)
        .filter(DatasetRowAnnotation.campaign_id == campaign.id)
        .order_by(DatasetRowAnnotation.dataset_row_id.asc())
        .all()
    )
    annotation_versions = (
        db.query(AnnotationVersion)
        .filter(AnnotationVersion.campaign_id == campaign.id)
        .order_by(AnnotationVersion.created_at.asc())
        .all()
    )
    audit_logs = (
        db.query(AuditLog)
        .filter(
            (AuditLog.resource_type == "optimization_campaign")
            & (AuditLog.resource_id == str(campaign.id))
        )
        .order_by(AuditLog.created_at.desc())
        .limit(100)
        .all()
    )
    iteration_ids = {str(item.id) for item in iterations}
    if iteration_ids:
        audit_logs.extend(
            db.query(AuditLog)
            .filter(
                (AuditLog.resource_type == "optimization_iteration")
                & (AuditLog.resource_id.in_(iteration_ids))
            )
            .order_by(AuditLog.created_at.desc())
            .limit(100)
            .all()
        )
    audit_logs = sorted(audit_logs, key=lambda item: item.created_at or datetime.min, reverse=True)[:100]
    return CampaignDetailResponse(
        campaign=_campaign_brief(db, campaign),
        gate_policy=GatePolicyResponse.model_validate(policy),
        prompt_versions=[PromptVersionBrief.model_validate(item) for item in versions],
        iterations=[_iteration_brief(db, item, version_map, task_map) for item in iterations],
        annotations=[DatasetRowAnnotationResponse.model_validate(item) for item in annotations],
        annotation_versions=[
            AnnotationVersionResponse.model_validate(item) for item in annotation_versions
        ],
        audit_logs=[AuditLogResponse.model_validate(item) for item in audit_logs],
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
    target_config = copy.deepcopy(
        campaign.subject_config_snapshot or _endpoint_config(subject)
    )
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
    # 注意：不在 commit 前启动评测线程；由调用方在 commit 后统一 launch，
    # 避免 SQLite 未提交数据对后台线程不可见导致任务“启动即丢失”。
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
    # accept 会推进 campaign.current_prompt_version_id，但生产指针要等 publish 才推进。
    # 未发布就开下一轮会让基线口径和被测提示词脱节，先堵住。
    pending_publish = (
        db.query(OptimizationIteration)
        .filter(
            OptimizationIteration.campaign_id == campaign.id,
            OptimizationIteration.decision == "accept",
        )
        .first()
    )
    if (
        pending_publish is not None
        and campaign.published_prompt_version_id
        != pending_publish.candidate_prompt_version_id
    ):
        raise HTTPException(
            status_code=409,
            detail="已有接受但未发布的迭代，请先发布或回滚后再开下一轮",
        )

    base_version = (
        db.query(PromptVersion)
        .filter(PromptVersion.id == campaign.current_prompt_version_id)
        .first()
        or _get_or_404(
            db, PromptVersion, campaign.initial_prompt_version_id, "Initial prompt version"
        )
    )
    dev_baseline = _get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline")
    # 自动切分模式下 baseline 是异步启动的；未完成时 Thinker 拿不到失败样本，
    # 候选评测也会对着空 baseline 计算 delta，必须拦截。
    _validate_baseline(dev_baseline)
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
        try:
            output, thinker_raw = await think_with_retry(
                db,
                campaign,
                thinker_payload,
                base_version.content,
                dev_row_ids,
                policy.max_thinker_calls_per_iteration,
            )
        except ThinkerBudgetExceeded as exc:
            campaign.status = "BUDGET_EXHAUSTED"
            campaign.auto_loop_enabled = False
            db.commit()
            raise HTTPException(status_code=422, detail=str(exc)) from exc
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
    _audit(
        db,
        "iteration.create",
        "optimization_iteration",
        iteration.id,
        {"campaign_id": campaign.id, "use_thinker": payload.use_thinker},
        result_ref={
            "eval_task_id": task.id,
            "candidate_prompt_version_id": candidate_version.id,
        },
        idempotency_key=f"iteration:{campaign.id}:{iteration.iteration_no}",
    )
    db.commit()
    _launch_evaluation(task.id)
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

    # validation 是自动切分模式独有的复核层：baseline 已建但未跑完时继续等待，
    # 不能拿空 baseline 判定，也不能让后台循环误判为失败。
    validation_baseline = _get_validation_baseline(db, campaign)
    validation_current = None
    if validation_baseline is not None and validation_baseline.status != "completed":
        iteration.gate_result_json = {
            **gate,
            "passed": False,
            "validation": {"applied": False, "passed": None, "status": validation_baseline.status},
            "checks": gate["checks"]
            + [
                {
                    "name": "validation_evaluation",
                    "passed": False,
                    "detail": f"validation baseline 评测进行中，状态 {validation_baseline.status}",
                }
            ],
        }
        iteration.status = "EVAL_RUNNING"
        db.commit()
        return _iteration_brief(db, iteration)

    if validation_baseline is not None:
        _validate_baseline(validation_baseline)

    if gate["passed"] and validation_baseline is not None:
        validation_task = None
        if iteration.validation_eval_task_id:
            validation_task = (
                db.query(EvalTask)
                .filter(EvalTask.id == iteration.validation_eval_task_id)
                .first()
            )
        if (
            validation_task is not None
            and validation_task.status in {"failed", "cancelled"}
            and iteration.validation_attempts < 3
        ):
            iteration.validation_eval_task_id = None
            validation_task = None
        if validation_task is None and iteration.validation_attempts < 3:
            candidate_version = _get_or_404(
                db, PromptVersion, iteration.candidate_prompt_version_id, "Candidate prompt"
            )
            validation_ids = _task_row_ids(db, validation_baseline)
            validation_task = _create_candidate_eval_task(
                db,
                campaign,
                iteration,
                candidate_version,
                validation_baseline,
                validation_ids,
                "validation",
            )
            iteration.validation_eval_task_id = validation_task.id
            iteration.validation_attempts += 1
            gate["passed"] = False
            gate["validation"] = {"applied": False, "passed": None, "status": "running"}
            gate["checks"].append(
                {
                    "name": "validation_evaluation",
                    "passed": False,
                    "detail": "dev 门禁通过，validation 独立复核评测已启动",
                }
            )
            iteration.gate_result_json = gate
            iteration.status = "EVAL_RUNNING"
            # validation 会额外调用被测接口/Judge LLM，属于真实成本；
            # 记录审计并受每轮 3 次重建上限 + campaign 迭代上限双重约束。
            _audit(
                db,
                "iteration.validation_launch",
                "optimization_iteration",
                iteration.id,
                {
                    "campaign_id": campaign.id,
                    "validation_task_id": validation_task.id,
                    "attempt": iteration.validation_attempts,
                    "row_count": len(validation_ids),
                },
                result_ref=f"validation 复核评测启动（第 {iteration.validation_attempts} 次）",
                idempotency_key=(
                    f"validation:{iteration.id}:{iteration.validation_attempts}"
                ),
            )
            db.commit()
            _launch_evaluation(validation_task.id)
            return _iteration_brief(db, iteration)

        if validation_task is not None:
            if validation_task.status not in {"completed", "failed", "cancelled"}:
                iteration.gate_result_json = {
                    **gate,
                    "passed": False,
                    "validation": {
                        "applied": False,
                        "passed": None,
                        "status": validation_task.status,
                    },
                    "checks": gate["checks"]
                    + [
                        {
                            "name": "validation_evaluation",
                            "passed": False,
                            "detail": f"validation 评测进行中，状态 {validation_task.status}",
                        }
                    ],
                }
                iteration.status = "EVAL_RUNNING"
                db.commit()
                return _iteration_brief(db, iteration)
            if validation_task.status == "completed":
                validation_current = validation_task
                gate = evaluate_gate(
                    db,
                    task,
                    dev_baseline,
                    policy,
                    validation_current=validation_current,
                    validation_baseline=validation_baseline,
                )
                validation_stats = compute_report_stats(
                    validation_task, _load_rows(db, validation_task)
                )
                iteration.report_summary_snapshot["validation"] = validation_stats
            else:
                gate["passed"] = False
                gate["checks"].append(
                    {
                        "name": "validation_evaluation",
                        "passed": False,
                        "detail": f"validation 评测状态 {validation_task.status}",
                    }
                )
    elif gate["passed"]:
        gate["validation"] = {
            "applied": False,
            "passed": None,
            "reason": "no_validation_baseline",
        }

    holdout_baseline = None
    if campaign.holdout_baseline_eval_id is not None:
        holdout_baseline = _get_or_404(
            db, EvalTask, campaign.holdout_baseline_eval_id, "Holdout baseline"
        )
        # 自动切分模式下 holdout baseline 异步启动：未跑完时继续等待，
        # 不能拿空 baseline 判定，也不能让后台循环把它当成迭代失败。
        if holdout_baseline.status not in {"completed", "failed", "cancelled"}:
            iteration.gate_result_json = {
                **gate,
                "passed": False,
                "holdout": {
                    "applied": False,
                    "passed": None,
                    "status": holdout_baseline.status,
                },
                "checks": gate["checks"]
                + [
                    {
                        "name": "holdout_evaluation",
                        "passed": False,
                        "detail": f"holdout baseline 评测进行中，状态 {holdout_baseline.status}",
                    }
                ],
            }
            iteration.status = "EVAL_RUNNING"
            db.commit()
            return _iteration_brief(db, iteration)
        _validate_baseline(holdout_baseline)

    if gate["passed"] and holdout_baseline is not None:
        holdout_task = None
        if iteration.holdout_eval_task_id:
            holdout_task = (
                db.query(EvalTask).filter(EvalTask.id == iteration.holdout_eval_task_id).first()
            )
        # holdout 评测失败时，在 3 次预算内允许重建，避免迭代永久卡死
        if (
            holdout_task is not None
            and holdout_task.status in {"failed", "cancelled"}
            and iteration.holdout_attempts < 3
        ):
            iteration.holdout_eval_task_id = None
            holdout_task = None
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
            _launch_evaluation(holdout_task.id)
            return _iteration_brief(db, iteration)

        if holdout_task is not None:
            if holdout_task.status not in {"completed", "failed", "cancelled"}:
                # holdout 仍在运行时不能判定失败：门禁此时还没有最终结果。
                iteration.gate_result_json = {
                    **gate,
                    "passed": False,
                    "holdout": {
                        "applied": False,
                        "passed": None,
                        "status": holdout_task.status,
                    },
                    "checks": gate["checks"]
                    + [
                        {
                            "name": "holdout_evaluation",
                            "passed": False,
                            "detail": f"holdout 评测进行中，状态 {holdout_task.status}",
                        }
                    ],
                }
                iteration.status = "EVAL_RUNNING"
                db.commit()
                return _iteration_brief(db, iteration)
            if holdout_task.status == "completed":
                gate = evaluate_gate(
                    db,
                    task,
                    dev_baseline,
                    policy,
                    validation_current=validation_current,
                    validation_baseline=validation_baseline,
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
    campaign.status = "GATE_CHECKING" if gate["passed"] else "REJECTED"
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
    if iteration.decision == "publish" and target.current_prompt_version_id == version.id:
        # 幂等发布：重复调用不再追加历史/审计
        return
    previous_id = target.current_prompt_version_id
    version.status = "published"
    target.current_prompt_version_id = version.id
    campaign.published_prompt_version_id = version.id
    campaign.current_prompt_version_id = version.id
    campaign.status = "PUBLISHED"
    campaign.auto_loop_enabled = False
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
    _audit(
        db,
        "prompt.publish",
        "prompt_version",
        version.id,
        {"iteration_id": iteration.id, "reason": iteration.decision_reason},
        result_ref={
            "endpoint_target_id": target.id,
            "published_prompt_version_id": version.id,
        },
        idempotency_key=f"publish:{iteration.id}:{version.id}",
    )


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
    # 反思是内部工件，自动生成、零额外模型调用；下一轮 Thinker 直接复用。
    failed_checks = [
        item.get("name")
        for item in (gate.get("checks") or [])
        if isinstance(item, dict) and not item.get("passed")
    ]
    iteration.reflection_json = {
        "iteration_no": iteration.iteration_no,
        "decision": decision,
        "status": iteration.status,
        "failed_checks": failed_checks,
        "hypothesis": (iteration.hypothesis_json or {}).get("statement"),
        "candidate_prompt_version_id": iteration.candidate_prompt_version_id,
    }
    if decision == "accept":
        campaign.status = "ACCEPTED"
        if iteration.candidate_prompt_version_id:
            campaign.current_prompt_version_id = iteration.candidate_prompt_version_id
        if gate.get("auto_publish_allowed"):
            _publish_iteration(db, campaign, iteration, "auto_publish")
    else:
        campaign.status = "REJECTED"
    _audit(
        db,
        "iteration.decide",
        "optimization_iteration",
        iteration.id,
        {"action": payload.action, "reason": payload.reason},
        result_ref={"decision": decision, "campaign_status": campaign.status},
        idempotency_key=f"decide:{iteration.id}:{decision}",
    )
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
    campaign.auto_loop_enabled = False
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
    _audit(
        db,
        "prompt.rollback",
        "prompt_version",
        version.id,
        {"reason": payload.reason, "campaign_id": campaign.id},
        result_ref={
            "endpoint_target_id": target.id,
            "current_prompt_version_id": version.id,
        },
        idempotency_key=f"rollback:{campaign.id}:{version.id}:{len(history)}",
    )
    db.commit()
    return _campaign_brief(db, campaign)


@router.post("/campaigns/{campaign_id}/auto-loop/start", response_model=OptimizationCampaignBrief)
def start_campaign_auto_loop(campaign_id: int, db: Session = Depends(get_db)):
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    if campaign.status in {"PUBLISHED", "BUDGET_EXHAUSTED"}:
        raise HTTPException(status_code=422, detail="当前任务状态不允许启动自动循环")
    if is_running(campaign_id):
        raise HTTPException(status_code=409, detail="自动循环已在运行")
    # 没跑完的 baseline 不能作为自动循环的口径
    _validate_baseline(_get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline"))
    if campaign.holdout_baseline_eval_id is not None:
        _validate_baseline(
            _get_or_404(db, EvalTask, campaign.holdout_baseline_eval_id, "Holdout baseline")
        )
    campaign.auto_loop_enabled = True
    db.commit()
    start_auto_loop(campaign_id)
    return _campaign_brief(db, campaign)


@router.post("/campaigns/{campaign_id}/auto-loop/stop", response_model=OptimizationCampaignBrief)
def stop_campaign_auto_loop(campaign_id: int, db: Session = Depends(get_db)):
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    campaign.auto_loop_enabled = False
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
    requested = set(payload.row_ids or [])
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
    for item in confirmed:
        item["status"] = "confirmed"
        item.setdefault("source", "model")
    iteration.confirmed_annotations_json = confirmed
    _upsert_annotation_rows(db, dev_baseline.dataset_id, campaign, iteration, confirmed)
    version = _sync_annotation_version(db, campaign, iteration)
    _audit(
        db,
        "annotation.confirm",
        "optimization_iteration",
        iteration.id,
        {"row_ids": payload.row_ids or []},
        result_ref={"annotation_version_id": version.id, "confirmed_count": len(confirmed)},
        idempotency_key=f"annotation-confirm:{iteration.id}:{_digest(payload.row_ids or [])}",
    )
    db.commit()
    return {
        "iteration_id": iteration.id,
        "confirmed_count": len(confirmed),
        "annotation_version_id": version.id,
        "items": confirmed,
    }


@router.post("/campaigns/{campaign_id}/annotations")
def save_annotations(
    campaign_id: int,
    payload: AnnotationUpsertRequest,
    db: Session = Depends(get_db),
):
    """逐条保存标注工作台结果；不回写原始数据集行。"""

    iteration = _get_iteration(campaign_id, payload.iteration_id, db)
    campaign = _get_or_404(db, OptimizationCampaign, campaign_id, "Campaign")
    dev_baseline = _get_or_404(db, EvalTask, campaign.dev_baseline_eval_id, "Dev baseline")
    dev_row_ids = set(_task_row_ids(db, dev_baseline))

    invalid_rows = sorted({item.row_id for item in payload.items} - dev_row_ids)
    if invalid_rows:
        raise HTTPException(status_code=422, detail=f"不能标注非 dev 数据集行: {invalid_rows}")

    def _upsert(items: list[dict[str, Any]], value: dict[str, Any]) -> list[dict[str, Any]]:
        row_id = value["row_id"]
        remaining = [item for item in items if int(item.get("row_id")) != row_id]
        remaining.append(value)
        return sorted(remaining, key=lambda item: int(item.get("row_id") or 0))

    candidates = [dict(item) for item in iteration.annotation_candidates_json or []]
    confirmed = [dict(item) for item in iteration.confirmed_annotations_json or []]
    now = datetime.now(timezone.utc).isoformat()

    for item in payload.items:
        value = item.model_dump()
        value["updated_at"] = now
        candidates = _upsert(candidates, value)
        if value["status"] == "confirmed":
            confirmed = _upsert(confirmed, value)
        else:
            confirmed = [entry for entry in confirmed if int(entry.get("row_id")) != item.row_id]

    iteration.annotation_candidates_json = candidates
    iteration.confirmed_annotations_json = confirmed
    _upsert_annotation_rows(
        db,
        dev_baseline.dataset_id,
        campaign,
        iteration,
        [item.model_dump() for item in payload.items],
    )
    version = _sync_annotation_version(
        db,
        campaign,
        iteration,
        note=f"迭代 {iteration.iteration_no} 标注工作台保存",
    )
    _audit(
        db,
        "annotation.save",
        "optimization_iteration",
        iteration.id,
        {"items": [item.row_id for item in payload.items]},
        result_ref={
            "annotation_version_id": version.id,
            "confirmed_count": len(confirmed),
        },
        idempotency_key=f"annotation-save:{iteration.id}:{_digest(payload.model_dump())}",
    )
    db.commit()
    return {
        "iteration_id": iteration.id,
        "saved_count": len(payload.items),
        "candidate_count": len(candidates),
        "confirmed_count": len(confirmed),
        "annotation_version_id": version.id,
        "items": candidates,
    }
