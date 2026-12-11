from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.core.database import Base


class PromptVersion(Base):
    """提示词正文版本；请求模板通过 {{__prompt__}} 引用，二者分离。"""

    __tablename__ = "prompt_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    version = Column(String(100), nullable=True)
    content = Column(Text, nullable=False)
    parent_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=True)
    status = Column(String(50), default="draft", nullable=False)
    change_summary = Column(Text, nullable=True)
    source_iteration_id = Column(Integer, nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=func.now())

    children = relationship("PromptVersion", remote_side=[id], uselist=True)


class GatePolicy(Base):
    """发布门禁规则；所有判定由平台执行，模型不能绕过。"""

    __tablename__ = "gate_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False, unique=True)
    description = Column(Text, nullable=True)
    min_sample_size = Column(Integer, default=50, nullable=False)
    min_pass_rate = Column(Float, default=0.85, nullable=False)
    min_pass_rate_delta = Column(Float, default=0.03, nullable=False)
    max_error_rate = Column(Float, default=0.02, nullable=False)
    core_metric_names = Column(JSON, nullable=True)
    max_core_metric_regression = Column(Float, default=0.02, nullable=False)
    slice_field = Column(String(100), nullable=True)
    min_slice_sample_size = Column(Integer, default=10, nullable=False)
    max_slice_regression = Column(Float, default=0.05, nullable=False)
    holdout_pass_rate_tolerance = Column(Float, default=0.01, nullable=False)
    validation_pass_rate_tolerance = Column(Float, default=0.01, nullable=False)
    max_latency_ratio = Column(Float, default=1.2, nullable=False)
    max_latency_ms = Column(Integer, nullable=True)
    max_cost = Column(Float, nullable=True)
    require_holdout_pass = Column(Boolean, default=False, nullable=False)
    max_iterations = Column(Integer, default=5, nullable=False)
    max_thinker_calls_per_iteration = Column(Integer, default=3, nullable=False)
    max_thinker_rows = Column(Integer, default=30, nullable=False)
    max_context_chars = Column(Integer, default=60000, nullable=False)
    auto_publish = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class OptimizationCampaign(Base):
    """一次提示词自优化任务。"""

    __tablename__ = "optimization_campaigns"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    status = Column(String(50), default="CREATED", nullable=False)
    subject_endpoint_id = Column(Integer, ForeignKey("endpoint_targets.id"), nullable=False)
    thinker_llm_config_id = Column(Integer, ForeignKey("llm_configs.id"), nullable=True)
    thinker_endpoint_id = Column(Integer, ForeignKey("endpoint_targets.id"), nullable=True)
    dev_baseline_eval_id = Column(Integer, ForeignKey("eval_tasks.id"), nullable=False)
    holdout_baseline_eval_id = Column(Integer, ForeignKey("eval_tasks.id"), nullable=True)
    dev_dataset_version_id = Column(Integer, nullable=True)
    holdout_dataset_version_id = Column(Integer, nullable=True)
    initial_prompt_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=False)
    current_prompt_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=True)
    published_prompt_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=True)
    gate_policy_id = Column(Integer, ForeignKey("gate_policies.id"), nullable=False)
    max_iterations = Column(Integer, default=5, nullable=False)
    current_iteration = Column(Integer, default=0, nullable=False)
    # 自动多轮与 token 硬预算：成本失控时立即停机，不靠模型自觉
    auto_loop_enabled = Column(Boolean, default=False, nullable=False)
    thinker_call_count = Column(Integer, default=0, nullable=False)
    thinker_token_count = Column(Integer, default=0, nullable=False)
    thinker_token_budget = Column(Integer, default=200000, nullable=False)
    split_snapshot = Column(JSON, nullable=True)
    publish_history = Column(JSON, nullable=True)
    # 冻结被测接口配置快照，保证候选评测与 baseline 同口径
    subject_config_snapshot = Column(JSON, nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())

    subject_endpoint = relationship("EndpointTarget", foreign_keys=[subject_endpoint_id])
    thinker_endpoint = relationship("EndpointTarget", foreign_keys=[thinker_endpoint_id])
    dev_baseline = relationship("EvalTask", foreign_keys=[dev_baseline_eval_id])
    holdout_baseline = relationship("EvalTask", foreign_keys=[holdout_baseline_eval_id])
    gate_policy = relationship("GatePolicy")
    iterations = relationship(
        "OptimizationIteration",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="OptimizationIteration.iteration_no",
    )


class OptimizationIteration(Base):
    """每轮迭代的工件、评测、门禁和发布决策。"""

    __tablename__ = "optimization_iterations"
    __table_args__ = (
        UniqueConstraint("campaign_id", "iteration_no", name="uq_iteration_campaign_no"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    campaign_id = Column(Integer, ForeignKey("optimization_campaigns.id"), nullable=False)
    iteration_no = Column(Integer, nullable=False)
    status = Column(String(50), default="PENDING", nullable=False)
    diagnosis_json = Column(JSON, nullable=True)
    hypothesis_json = Column(JSON, nullable=True)
    annotation_candidates_json = Column(JSON, nullable=True)
    confirmed_annotations_json = Column(JSON, nullable=True)
    prompt_patch_json = Column(JSON, nullable=True)
    base_prompt_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=True)
    candidate_prompt_version_id = Column(Integer, ForeignKey("prompt_versions.id"), nullable=True)
    eval_task_id = Column(Integer, ForeignKey("eval_tasks.id"), nullable=True)
    validation_eval_task_id = Column(Integer, ForeignKey("eval_tasks.id"), nullable=True)
    validation_attempts = Column(Integer, default=0, nullable=False)
    holdout_eval_task_id = Column(Integer, ForeignKey("eval_tasks.id"), nullable=True)
    holdout_attempts = Column(Integer, default=0, nullable=False)
    report_summary_snapshot = Column(JSON, nullable=True)
    gate_result_json = Column(JSON, nullable=True)
    reflection_json = Column(JSON, nullable=True)
    decision = Column(String(50), nullable=True)
    decision_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())

    campaign = relationship("OptimizationCampaign", back_populates="iterations")
    eval_task = relationship("EvalTask", foreign_keys=[eval_task_id])
    validation_eval_task = relationship("EvalTask", foreign_keys=[validation_eval_task_id])
    holdout_eval_task = relationship("EvalTask", foreign_keys=[holdout_eval_task_id])
    candidate_prompt_version = relationship("PromptVersion", foreign_keys=[candidate_prompt_version_id])


class AnnotationVersion(Base):
    """一批已确认标注形成的版本快照。"""

    __tablename__ = "annotation_versions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    campaign_id = Column(Integer, ForeignKey("optimization_campaigns.id"), nullable=False)
    iteration_id = Column(Integer, ForeignKey("optimization_iterations.id"), nullable=True)
    version = Column(String(100), nullable=False)
    annotation_ids = Column(JSON, nullable=True)
    annotation_count = Column(Integer, default=0, nullable=False)
    note = Column(Text, nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=func.now())


class DatasetRowAnnotation(Base):
    """数据行标注层：不覆盖原始 DatasetRow.data。"""

    __tablename__ = "dataset_row_annotations"
    __table_args__ = (
        UniqueConstraint(
            "campaign_id", "iteration_id", "dataset_row_id",
            name="uq_annotation_campaign_iteration_row",
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    campaign_id = Column(Integer, ForeignKey("optimization_campaigns.id"), nullable=False)
    iteration_id = Column(Integer, ForeignKey("optimization_iterations.id"), nullable=True)
    dataset_id = Column(Integer, ForeignKey("datasets.id"), nullable=False)
    dataset_row_id = Column(Integer, ForeignKey("dataset_rows.id"), nullable=False)
    annotation_version_id = Column(Integer, ForeignKey("annotation_versions.id"), nullable=True)
    expected_answer = Column(Text, nullable=True)
    rationale = Column(Text, nullable=True)
    # 分段校正：模型输出包含多个事项时，标注可只针对其中某些部分
    # [{target: 针对输出的哪个部分, expected_answer: 该部分正确答案, rationale: 校正理由}]
    segments = Column(JSON, nullable=True)
    status = Column(String(50), default="candidate", nullable=False)
    source = Column(String(50), default="human", nullable=False)
    confidence = Column(Float, nullable=True)
    # 口径指纹：标注保存时的评测口径（指标配置+响应映射+关注字段）哈希；
    # 消费侧比对不一致时降级为"待重新确认"，不进优化上下文
    calibre_fingerprint = Column(String(64), nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class AuditLog(Base):
    """平台关键动作审计日志。"""

    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_type = Column(String(50), default="user", nullable=False)
    actor_id = Column(String(100), nullable=True)
    action = Column(String(100), nullable=False)
    resource_type = Column(String(100), nullable=False)
    resource_id = Column(String(100), nullable=True)
    input_digest = Column(Text, nullable=True)
    result_ref = Column(Text, nullable=True)
    idempotency_key = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=func.now())
