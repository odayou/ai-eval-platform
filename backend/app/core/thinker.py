"""平台内置 Thinker：通过外部 LLMConfig / EndpointTarget 生成结构化工件。

Thinker 只读取 dev baseline 的失败样本；holdout 明细不进入上下文，也不允许
Thinker 自行发布或改写平台配置。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app.core.endpoint_eval import extract_eval_fields, invoke_endpoint, parse_json_loose

logger = logging.getLogger(__name__)


class ThinkerBudgetExceeded(RuntimeError):
    """预算耗尽：必须立即停机，不能重试或开下一轮。"""


THINKER_SYSTEM_PROMPT = """你是提示词优化助手。只输出严格 JSON 对象，不要输出 Markdown 或解释。
字段必须为 diagnosis / hypothesis / annotation_candidates / prompt_patch / confidence / rationale。
diagnosis.evidence_row_ids 与 annotation_candidates[].row_id 必须来自输入中的 dev 样本。
prompt_patch.type 只能是 replace_text 或 full_rewrite；replace_text 的 old_text 必须在当前提示词正文中唯一出现。
不要输出 holdout 相关内容，也不要尝试发布提示词。"""


class DiagnosisArtifact(BaseModel):
    failure_pattern: str = ""
    root_cause: str = ""
    evidence_row_ids: List[int] = Field(default_factory=list)
    summary: str = ""


class HypothesisArtifact(BaseModel):
    statement: str = ""
    expected_effect: str = ""
    risk: str = ""


class AnnotationCandidateArtifact(BaseModel):
    row_id: int
    expected_answer: str = ""
    rationale: str = ""


class PromptPatchArtifact(BaseModel):
    type: Literal["replace_text", "full_rewrite"]
    old_text: Optional[str] = None
    new_text: str = ""

    @field_validator("new_text")
    @classmethod
    def new_text_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("new_text 不能为空")
        return value


class ThinkerOutput(BaseModel):
    diagnosis: DiagnosisArtifact = Field(default_factory=DiagnosisArtifact)
    hypothesis: HypothesisArtifact = Field(default_factory=HypothesisArtifact)
    annotation_candidates: List[AnnotationCandidateArtifact] = Field(default_factory=list)
    prompt_patch: PromptPatchArtifact
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    rationale: str = ""

    model_config = ConfigDict(extra="ignore")


def _estimate_tokens(text: Any) -> int:
    return max(1, (len(str(text or "")) + 3) // 4)


def _budget_state(campaign: Any) -> tuple[int, int, int, int]:
    policy = getattr(campaign, "gate_policy", None)
    per_iteration = (
        int(getattr(policy, "max_thinker_calls_per_iteration", 3) or 3)
        if policy is not None
        else 3
    )
    max_iterations = int(getattr(campaign, "max_iterations", 5) or 5)
    max_calls = max(1, min(50, max_iterations * per_iteration))
    return (
        int(getattr(campaign, "thinker_call_count", 0) or 0),
        int(getattr(campaign, "thinker_token_count", 0) or 0),
        int(getattr(campaign, "thinker_token_budget", 200000) or 200000),
        max_calls,
    )


def _reserve_thinker_budget(campaign: Any, estimated_tokens: int) -> None:
    calls, tokens, budget, max_calls = _budget_state(campaign)
    if calls >= max_calls:
        raise ThinkerBudgetExceeded(
            f"Thinker 调用次数已达上限 {max_calls}，停止自动迭代"
        )
    if tokens + estimated_tokens > budget:
        raise ThinkerBudgetExceeded(
            f"Thinker token 预算耗尽：已用 {tokens}，本次预计 {estimated_tokens}，上限 {budget}"
        )


def _record_thinker_usage(campaign: Any, usage: Any, fallback_text: str) -> None:
    calls, tokens, budget, _max_calls = _budget_state(campaign)
    used = getattr(usage, "total_tokens", None) if usage is not None else None
    if used is None:
        used = _estimate_tokens(fallback_text)
    campaign.thinker_call_count = calls + 1
    campaign.thinker_token_count = tokens + int(used)


def parse_thinker_output(raw: str | None) -> ThinkerOutput:
    payload = parse_json_loose(raw)
    if not isinstance(payload, dict):
        raise ValueError("Thinker 输出不是 JSON 对象")
    return ThinkerOutput.model_validate(payload)


def validate_thinker_output(
    output: ThinkerOutput,
    current_prompt: str,
    allowed_dev_row_ids: set[int],
) -> None:
    """平台侧校验：证据行、补丁定位与补丁类型。"""

    if output.prompt_patch.type == "replace_text":
        old_text = output.prompt_patch.old_text or ""
        if not old_text:
            raise ValueError("replace_text 补丁缺少 old_text")
        if current_prompt.count(old_text) != 1:
            raise ValueError("replace_text 的 old_text 必须在当前提示词中唯一存在")
    elif output.prompt_patch.type == "full_rewrite":
        output.prompt_patch.old_text = None

    evidence = set(output.diagnosis.evidence_row_ids)
    invalid_evidence = evidence - allowed_dev_row_ids
    if invalid_evidence:
        raise ValueError(f"诊断证据包含非 dev 数据集行: {sorted(invalid_evidence)}")

    invalid_annotations = {
        item.row_id for item in output.annotation_candidates
    } - allowed_dev_row_ids
    if invalid_annotations:
        raise ValueError(f"标注建议包含非 dev 数据集行: {sorted(invalid_annotations)}")


def apply_prompt_patch(current_prompt: str, patch: PromptPatchArtifact) -> str:
    if patch.type == "replace_text":
        old_text = patch.old_text or ""
        if current_prompt.count(old_text) != 1:
            raise ValueError("replace_text 的 old_text 必须在当前提示词中唯一存在")
        return current_prompt.replace(old_text, patch.new_text, 1)
    return patch.new_text


def build_thinker_payload(
    db: Session,
    baseline_task: Any,
    current_prompt: str,
    previous_iterations: List[Any],
    max_rows: int,
    max_context_chars: int,
) -> Dict[str, Any]:
    """汇总 dev baseline 失败样本与 dev 已确认标注；holdout 不进入上下文。"""

    from app.models.evaluation import EvalRowResult

    row_budget = max(1, int(max_rows))
    failed_rows = (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == baseline_task.id)
        .filter(
            (EvalRowResult.is_pass.is_(False)) | (EvalRowResult.error.isnot(None))
        )
        .order_by(EvalRowResult.row_index)
        .limit(row_budget)
        .all()
    )

    dev_row_ids = {
        int(value)
        for value in (baseline_task.row_ids or [])
        if value is not None
    }
    if not dev_row_ids:
        dev_row_ids = {
            int(row[0])
            for row in db.query(EvalRowResult.dataset_row_id)
            .filter(EvalRowResult.eval_task_id == baseline_task.id)
            .all()
        }

    confirmed_annotations: List[Dict[str, Any]] = []
    for item in previous_iterations:
        for annotation in getattr(item, "confirmed_annotations_json", None) or []:
            if not isinstance(annotation, dict):
                continue
            try:
                row_id = int(annotation.get("row_id"))
            except (TypeError, ValueError):
                continue
            if row_id not in dev_row_ids:
                continue
            confirmed_annotations.append(
                {
                    "iteration_no": getattr(item, "iteration_no", None),
                    "row_id": row_id,
                    "expected_answer": annotation.get("expected_answer") or "",
                    "rationale": annotation.get("rationale") or "",
                    "source": annotation.get("source") or "human",
                    "confidence": annotation.get("confidence"),
                }
            )
    # 独立标注表是确认标注的权威来源，历史 JSON 仅作兼容回退
    from app.models.optimization import DatasetRowAnnotation

    campaign_id = getattr(previous_iterations[0], "campaign_id", None) if previous_iterations else None
    if campaign_id is not None:
        persisted = (
            db.query(DatasetRowAnnotation)
            .filter(
                DatasetRowAnnotation.campaign_id == campaign_id,
                DatasetRowAnnotation.status == "confirmed",
            )
            .all()
        )
        annotation_map = {item["row_id"]: item for item in confirmed_annotations}
        for record in persisted:
            row_id = int(record.dataset_row_id)
            if row_id not in dev_row_ids:
                continue
            annotation_map[row_id] = {
                "iteration_no": getattr(record, "iteration_id", None),
                "row_id": row_id,
                "expected_answer": record.expected_answer or "",
                "rationale": record.rationale or "",
                "source": record.source or "human",
                "confidence": record.confidence,
            }
        confirmed_annotations = list(annotation_map.values())

    confirmed_annotations = confirmed_annotations[:row_budget]

    def _snapshot(row: Any) -> Dict[str, Any]:
        trace = row.endpoint_trace if isinstance(row.endpoint_trace, dict) else {}
        extracted = trace.get("extracted_fields") if isinstance(trace.get("extracted_fields"), dict) else {}
        return {
            "dataset_row_id": row.dataset_row_id,
            "row_index": row.row_index,
            "input": row.input_snapshot if isinstance(row.input_snapshot, dict) else {},
            "response": extracted.get("response"),
            "extracted_fields": extracted,
            "error": row.error,
            "metric_scores": row.metric_scores or {},
        }

    def _pack(
        rows: List[Dict[str, Any]],
        annotations: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return {
            # EndpointTarget 没有 system message，指令随 payload 一起下发
            "instruction": THINKER_SYSTEM_PROMPT,
            "task": "propose_prompt_patch",
            "campaign_context": {
                "dev_baseline_eval_id": baseline_task.id,
                "dev_row_ids": sorted(dev_row_ids),
            },
            "context": {
                "dev_baseline_report_summary": baseline_task.summary_scores or {},
                "failed_rows": rows,
                "confirmed_annotations": annotations,
                "current_prompt": current_prompt,
                "metric_definitions": [
                    item.get("metric_definition") or {}
                    for item in (baseline_task.scenario_snapshot or {}).get("metrics") or []
                ],
                "historical_attempts": [
                    {
                        "iteration_no": getattr(item, "iteration_no", None),
                        "diagnosis": item.diagnosis_json,
                        "hypothesis": item.hypothesis_json,
                        "decision": item.decision,
                        "reflection": getattr(item, "reflection_json", None),
                    }
                    for item in previous_iterations
                ],
                "budget": {
                    "max_rows": max_rows,
                    "max_context_chars": max_context_chars,
                },
            },
        }

    rows = [_snapshot(row) for row in failed_rows]
    payload = _pack(rows, confirmed_annotations)
    while (
        len(json.dumps(payload, ensure_ascii=False)) > max_context_chars
        and (rows or confirmed_annotations)
    ):
        # 先裁剪失败样本，再裁剪标注；两者都保留有限预算
        if len(rows) > 1:
            rows = rows[:-1]
        elif confirmed_annotations:
            confirmed_annotations = confirmed_annotations[:-1]
        elif rows:
            rows = rows[:-1]
        payload = _pack(rows, confirmed_annotations)
    return payload


def _endpoint_config(target: Any) -> Dict[str, Any]:
    return {
        "endpoint_url": target.endpoint_url,
        "transport_mode": target.transport_mode or "json",
        "authorization": target.authorization or "",
        "extra_headers": target.extra_headers or "{}",
        "request_body_template": target.request_body_template or "",
        "verify_ssl": target.verify_ssl is not False,
    }


async def call_thinker(db: Session, campaign: Any, payload: Dict[str, Any]) -> str:
    """只调用平台配置的外部模型服务；默认 LLMConfig，显式配置时走 EndpointTarget。"""

    payload_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 预留输出 token，先拦住再调用；预算不足时绝不发起新的付费请求。
    _reserve_thinker_budget(campaign, _estimate_tokens(payload_text) + 4096)

    if campaign.thinker_endpoint_id:
        from app.models.endpoint_target import EndpointTarget

        target = (
            db.query(EndpointTarget)
            .filter(EndpointTarget.id == campaign.thinker_endpoint_id)
            .first()
        )
        if target is None:
            raise ValueError("Thinker endpoint 不存在")
        response_payload = await invoke_endpoint(
            {"user_input": payload_text, **payload},
            _endpoint_config(target),
        )
        extracted, _mapping_errors = extract_eval_fields(
            response_payload,
            target.response_mapping or {},
        )
        raw = extracted.get("response") or response_payload.get("answer") or response_payload.get("raw_response")
        if not raw:
            raise ValueError("Thinker endpoint 未返回可解析内容")
        _record_thinker_usage(campaign, None, payload_text + str(raw))
        return str(raw)

    if not campaign.thinker_llm_config_id:
        raise ValueError("请先配置 Thinker LLM 或 Thinker Endpoint")

    from app.models.llm_config import LLMConfig
    from openai import AsyncOpenAI

    llm_config = (
        db.query(LLMConfig)
        .filter(LLMConfig.id == campaign.thinker_llm_config_id)
        .first()
    )
    if llm_config is None:
        raise ValueError("Thinker LLM 配置不存在")

    client = AsyncOpenAI(
        base_url=llm_config.api_base_url,
        api_key=llm_config.api_key,
        timeout=180,
        max_retries=1,
    )
    messages = [
        {"role": "system", "content": THINKER_SYSTEM_PROMPT},
        {"role": "user", "content": payload_text},
    ]
    try:
        response = await client.chat.completions.create(
            model=llm_config.model_name,
            messages=messages,
            temperature=llm_config.temperature if llm_config.temperature is not None else 0.01,
            max_tokens=min(int(llm_config.max_tokens or 2048), 4096),
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        logger.warning("Thinker JSON mode failed, retrying without response_format: %s", exc)
        response = await client.chat.completions.create(
            model=llm_config.model_name,
            messages=messages,
            temperature=llm_config.temperature if llm_config.temperature is not None else 0.01,
            max_tokens=min(int(llm_config.max_tokens or 2048), 4096),
        )
    raw = response.choices[0].message.content or ""
    _record_thinker_usage(campaign, getattr(response, "usage", None), payload_text + raw)
    return raw


async def think_with_retry(
    db: Session,
    campaign: Any,
    payload: Dict[str, Any],
    current_prompt: str,
    allowed_dev_row_ids: set[int],
    max_calls: int,
) -> tuple[ThinkerOutput, str]:
    """解析失败最多重试 2 次（总调用次数受门禁策略限制）。"""

    last_error: Exception | None = None
    attempts = max(1, min(int(max_calls), 3))
    for _ in range(attempts):
        try:
            raw = await call_thinker(db, campaign, payload)
            output = parse_thinker_output(raw)
            validate_thinker_output(output, current_prompt, allowed_dev_row_ids)
            return output, raw
        except ThinkerBudgetExceeded:
            # 预算是硬闸，重试只会继续烧钱，直接上抛停机。
            raise
        except Exception as exc:
            last_error = exc
            logger.warning("Thinker 输出校验失败: %s", exc)
    raise ValueError(f"Thinker 结构化输出校验失败（已尝试 {attempts} 次）: {last_error}")
