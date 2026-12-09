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
    dev_baseline_eval_id: int
    holdout_baseline_eval_id: Optional[int] = None
    initial_prompt_version_id: Optional[int] = None
    initial_prompt_name: Optional[str] = None
    initial_prompt_content: Optional[str] = None
    gate_policy_id: Optional[int] = None
    max_iterations: Optional[int] = None

    @model_validator(mode="after")
    def initial_prompt_required(self):
        if not self.name.strip():
            raise ValueError("name 不能为空")
        if self.initial_prompt_version_id is None and not (self.initial_prompt_content or "").strip():
            raise ValueError("请选择初始提示词版本，或填写 initial_prompt_content")
        if self.initial_prompt_version_id is None and not (self.initial_prompt_name or "").strip():
            raise ValueError("新建初始提示词时请填写 initial_prompt_name")
        return self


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
    holdout_eval_task_id: Optional[int] = None
    holdout_attempts: int = 0
    report_summary_snapshot: Optional[Dict[str, Any]] = None
    gate_result_json: Optional[Dict[str, Any]] = None
    decision: Optional[str] = None
    decision_reason: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    base_prompt_content: Optional[str] = None
    candidate_prompt_content: Optional[str] = None
    eval_task_status: Optional[str] = None
    eval_task_pass_rate: Optional[float] = None
    holdout_task_status: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class CampaignDetailResponse(BaseModel):
    campaign: OptimizationCampaignBrief
    gate_policy: GatePolicyResponse
    prompt_versions: List[PromptVersionBrief]
    iterations: List[OptimizationIterationBrief]


class IterateRequest(BaseModel):
    use_thinker: bool = True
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


class AnnotationConfirmRequest(BaseModel):
    iteration_id: int
    annotation_ids: List[int] = Field(default_factory=list)
