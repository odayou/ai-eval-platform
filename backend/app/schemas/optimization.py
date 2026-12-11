from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PromptVersionBrief(BaseModel):
    id: int
    name: str
    version: Optional[str] = None
    content: str
    parent_version_id: Optional[int] = None
    status: str
    change_summary: Optional[str] = None
    source_iteration_id: Optional[int] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class PromptVersionCreate(BaseModel):
    name: str
    content: str
    version: Optional[str] = None
    parent_version_id: Optional[int] = None
    change_summary: Optional[str] = None

    @model_validator(mode="after")
    def content_not_blank(self):
        if not self.name.strip():
            raise ValueError("name 不能为空")
        if not self.content.strip():
            raise ValueError("content 不能为空")
        return self


class GatePolicyBase(BaseModel):
    description: Optional[str] = None
    min_sample_size: int = 50
    min_pass_rate: float = 0.85
    min_pass_rate_delta: float = 0.03
    max_error_rate: float = 0.02
    core_metric_names: List[str] = []
    max_core_metric_regression: float = 0.02
    slice_field: Optional[str] = "demandType"
    min_slice_sample_size: int = 10
    max_slice_regression: float = 0.05
    holdout_pass_rate_tolerance: float = 0.01
    validation_pass_rate_tolerance: float = 0.01
    max_latency_ratio: float = 1.2
    max_latency_ms: Optional[int] = None
    max_cost: Optional[float] = None
    require_holdout_pass: bool = False
    max_iterations: int = 5
    max_thinker_calls_per_iteration: int = 3
    max_thinker_rows: int = 30
    max_context_chars: int = 60000
    auto_publish: bool = False


class GatePolicyCreate(GatePolicyBase):
    name: str


class GatePolicyUpdate(BaseModel):
    description: Optional[str] = None
    min_sample_size: Optional[int] = None
    min_pass_rate: Optional[float] = None
    min_pass_rate_delta: Optional[float] = None
    max_error_rate: Optional[float] = None
    core_metric_names: Optional[List[str]] = None
    max_core_metric_regression: Optional[float] = None
    slice_field: Optional[str] = None
    min_slice_sample_size: Optional[int] = None
    max_slice_regression: Optional[float] = None
    holdout_pass_rate_tolerance: Optional[float] = None
    validation_pass_rate_tolerance: Optional[float] = None
    max_latency_ratio: Optional[float] = None
    max_latency_ms: Optional[int] = None
    max_cost: Optional[float] = None
    require_holdout_pass: Optional[bool] = None
    max_iterations: Optional[int] = None
    max_thinker_calls_per_iteration: Optional[int] = None
    max_thinker_rows: Optional[int] = None
    max_context_chars: Optional[int] = None
    auto_publish: Optional[bool] = None


class GatePolicyResponse(GatePolicyBase):
    id: int
    name: str
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class OptimizationCampaignCreate(BaseModel):
    name: str
    description: Optional[str] = None
    subject_endpoint_id: int
    thinker_llm_config_id: Optional[int] = None
    thinker_endpoint_id: Optional[int] = None
    dev_baseline_eval_id: Optional[int] = None
    holdout_baseline_eval_id: Optional[int] = None
    # 自动切分模式：提供数据集/场景/基线 LLM 后，平台自动创建 baseline 评测
    dataset_id: Optional[int] = None
    scenario_id: Optional[int] = None
    baseline_llm_config_id: Optional[int] = None
    split_field: Optional[str] = None
    split_seed: Optional[str] = None
    auto_run_baselines: bool = True
    initial_prompt_version_id: Optional[int] = None
    initial_prompt_name: Optional[str] = None
    initial_prompt_content: Optional[str] = None
    # 旧接口提示词写死在模板里时，可显式指定从哪个字段抽取
    prompt_field_path: Optional[str] = None
    gate_policy_id: Optional[int] = None
    max_iterations: Optional[int] = None
    thinker_token_budget: int = Field(default=200000, ge=1000, le=5000000)

    @model_validator(mode="after")
    def initial_prompt_required(self):
        if not self.name.strip():
            raise ValueError("name 不能为空")
        if self.dev_baseline_eval_id is None:
            missing = [
                field for field, value in {
                    "dataset_id": self.dataset_id,
                    "scenario_id": self.scenario_id,
                    "baseline_llm_config_id": self.baseline_llm_config_id,
                }.items() if value is None
            ]
            if missing:
                raise ValueError(f"自动切分模式缺少字段: {', '.join(missing)}")
        # 初始提示词可留空：平台会从被测接口模板或 baseline 自动抽取
        return self


class OptimizationCampaignUpdate(BaseModel):
    """任务编辑：只允许改不影响口径冻结的配置项。"""

    name: Optional[str] = None
    description: Optional[str] = None
    thinker_llm_config_id: Optional[int] = None
    thinker_endpoint_id: Optional[int] = None
    gate_policy_id: Optional[int] = None
    max_iterations: Optional[int] = None
    thinker_token_budget: Optional[int] = Field(default=None, ge=1000, le=5000000)

    @model_validator(mode="after")
    def name_not_blank(self):
        if self.name is not None and not self.name.strip():
            raise ValueError("name 不能为空")
        return self


class PromptPreviewRequest(BaseModel):
    subject_endpoint_id: int
    dev_baseline_eval_id: Optional[int] = None
    prompt_field_path: Optional[str] = None


class PromptPreviewResponse(BaseModel):
    prompt_text: Optional[str] = None
    field_path: Optional[str] = None
    source: Optional[str] = None
    prompt_version_id: Optional[int] = None
    injected_request_body_template: Optional[str] = None
    already_injected: bool = False


class OptimizationCampaignBrief(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    status: str
    subject_endpoint_id: int
    thinker_llm_config_id: Optional[int] = None
    thinker_endpoint_id: Optional[int] = None
    dev_baseline_eval_id: int
    holdout_baseline_eval_id: Optional[int] = None
    initial_prompt_version_id: int
    current_prompt_version_id: Optional[int] = None
    published_prompt_version_id: Optional[int] = None
    gate_policy_id: int
    max_iterations: int
    current_iteration: int
    auto_loop_enabled: bool = False
    thinker_call_count: int = 0
    thinker_token_count: int = 0
    thinker_token_budget: int = 200000
    split_snapshot: Optional[Dict[str, Any]] = None
    publish_history: Optional[List[Dict[str, Any]]] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    best_prompt_version_id: Optional[int] = None
    last_gate_result: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(from_attributes=True)


class OptimizationIterationBrief(BaseModel):
    id: int
    campaign_id: int
    iteration_no: int
    status: str
    diagnosis_json: Optional[Dict[str, Any]] = None
    hypothesis_json: Optional[Dict[str, Any]] = None
    annotation_candidates_json: Optional[List[Dict[str, Any]]] = None
    confirmed_annotations_json: Optional[List[Dict[str, Any]]] = None
    prompt_patch_json: Optional[Dict[str, Any]] = None
    base_prompt_version_id: Optional[int] = None
    candidate_prompt_version_id: Optional[int] = None
    eval_task_id: Optional[int] = None
    validation_eval_task_id: Optional[int] = None
    validation_attempts: int = 0
    holdout_eval_task_id: Optional[int] = None
    holdout_attempts: int = 0
    report_summary_snapshot: Optional[Dict[str, Any]] = None
    gate_result_json: Optional[Dict[str, Any]] = None
    reflection_json: Optional[Dict[str, Any]] = None
    decision: Optional[str] = None
    decision_reason: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    base_prompt_content: Optional[str] = None
    candidate_prompt_content: Optional[str] = None
    eval_task_status: Optional[str] = None
    eval_task_pass_rate: Optional[float] = None
    validation_task_status: Optional[str] = None
    holdout_task_status: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class DatasetRowAnnotationResponse(BaseModel):
    id: int
    campaign_id: int
    iteration_id: Optional[int] = None
    dataset_id: int
    dataset_row_id: int
    annotation_version_id: Optional[int] = None
    expected_answer: Optional[str] = None
    rationale: Optional[str] = None
    segments: Optional[List[Dict[str, Any]]] = None
    status: str
    source: str
    confidence: Optional[float] = None
    calibre_fingerprint: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class AnnotationVersionResponse(BaseModel):
    id: int
    campaign_id: int
    iteration_id: Optional[int] = None
    version: str
    annotation_ids: List[int] = []
    annotation_count: int
    note: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AuditLogResponse(BaseModel):
    id: int
    actor_type: str
    actor_id: Optional[str] = None
    action: str
    resource_type: str
    resource_id: Optional[str] = None
    input_digest: Optional[str] = None
    result_ref: Optional[str] = None
    idempotency_key: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CampaignDetailResponse(BaseModel):
    campaign: OptimizationCampaignBrief
    gate_policy: GatePolicyResponse
    prompt_versions: List[PromptVersionBrief]
    iterations: List[OptimizationIterationBrief]
    annotations: List[DatasetRowAnnotationResponse] = []
    annotation_versions: List[AnnotationVersionResponse] = []
    audit_logs: List[AuditLogResponse] = []


class IterateRequest(BaseModel):
    use_thinker: bool = True
    # False 时只生成/登记补丁（PATCH_READY），不创建评测任务；
    # 人工确认补丁合理后，再调 evaluate 接口启动评测。
    run_eval: bool = True
    diagnosis_json: Optional[Dict[str, Any]] = None
    hypothesis_json: Optional[Dict[str, Any]] = None
    annotation_candidates_json: Optional[List[Dict[str, Any]]] = None
    prompt_patch_json: Optional[Dict[str, Any]] = None
    note: Optional[str] = None


class DecideRequest(BaseModel):
    action: Literal["gate", "accept", "reject"] = "gate"
    reason: Optional[str] = None


class PublishRequest(BaseModel):
    iteration_id: Optional[int] = None
    reason: Optional[str] = None


class RollbackRequest(BaseModel):
    prompt_version_id: Optional[int] = None
    reason: Optional[str] = None


class AnnotationWorkbenchResponse(BaseModel):
    """标注工作台行列表：筛选在服务端生效，total 为筛选后总数。"""

    total: int
    page: int
    page_size: int
    items: List[Dict[str, Any]] = []


class AnnotationConfirmRequest(BaseModel):
    iteration_id: int
    # 新命名：语义是 dataset_row_id；annotation_ids 仅为旧客户端兼容
    row_ids: Optional[List[int]] = None
    annotation_ids: Optional[List[int]] = None
    # F2 防护：批量确认模型建议必须显式声明已完成逐条人工复核
    review: bool = False

    @model_validator(mode="after")
    def resolve_row_ids(self):
        if self.row_ids is None and self.annotation_ids is not None:
            self.row_ids = self.annotation_ids
        if self.row_ids is None:
            self.row_ids = []
        return self


class AnnotationUpsertItem(BaseModel):
    row_id: int
    expected_answer: str = ""
    rationale: str = ""
    # 分段校正：模型输出含多个事项时只校正其中部分
    # [{target: 输出的哪个部分, expected_answer: 该部分正确答案, rationale: 校正理由}]
    segments: Optional[List[Dict[str, Any]]] = None
    status: Literal["candidate", "confirmed", "rejected"] = "candidate"
    source: Literal["human", "model"] = "human"
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)


class AnnotationUpsertRequest(BaseModel):
    # iteration_id 为空表示 campaign 级先行标注（baseline 失败用例，无需先开迭代）；
    # 提供时为迭代内标注工作台保存，走原有链路。
    iteration_id: Optional[int] = None
    items: List[AnnotationUpsertItem] = Field(default_factory=list)
    # F2 防护：source=model 且 status=confirmed 的条目必须显式声明已逐条人工复核，
    # 否则拒绝——模型建议只能先落候选（待复核），不允许直通确认。
    review: bool = False
