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
from app.core.eval_focus import attribute_row_failure, calibre_fingerprint, resolve_eval_focus

logger = logging.getLogger(__name__)


class ThinkerBudgetExceeded(RuntimeError):
    """预算耗尽：必须立即停机，不能重试或开下一轮。"""


THINKER_SYSTEM_PROMPT = """你是提示词优化助手。只输出严格 JSON 对象，不要输出 Markdown 或解释。
字段必须为 diagnosis / hypothesis / annotation_candidates / prompt_patch / confidence / rationale。
diagnosis.evidence_row_ids 与 annotation_candidates[].row_id 必须来自输入中的 dev 样本。
prompt_patch.type 只能是 replace_text 或 full_rewrite；replace_text 的 old_text 必须在当前提示词正文中唯一出现。
context.failure_overview 是全量失败分布（总数、分片通过率、指标均值、错误类型）；failed_rows 是按轮次轮转的明细子集，回归行排在最前。
补丁必须兼顾全量失败结构，不能只修复明细子集；优先消除 regression_row_ids 标记的回归。
confirmed_annotations[].segments 表示人工只校正该输出中对应部分（target 指明是哪个事项/片段）：
此时 expected_answer 可能不完整，补丁应聚焦导致这些部分出错的指令，而不是重写全部输出。
evaluation_focus.target_fields 是评测配置声明的关注字段：诊断、标注建议与 prompt_patch
只针对这些字段的指令；非关注字段（即使输出有瑕疵）不得成为补丁动机。
confirmed_annotations[].failure_attribution 为 judge 时，该行是 Judge 主观判败：
其 expected_answer/rationale 是人工期望表现说明，不是唯一正确答案；
补丁应引导输出符合该表现，不要按精确匹配目标处理。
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


def collect_regression_row_ids(
    db: Session,
    baseline_task_id: int,
    candidate_task_id: Optional[int],
    limit: int = 20,
) -> List[int]:
    """候选评测失败、baseline 通过的数据行 = 本轮提示词引入的回归。

    供 Thinker 上下文与失败轮次反思共用：让下一轮优先看到
    “上一版提示词修好又搞坏”的样本，而不是继续盯着同一批失败行。
    """

    from app.models.evaluation import EvalRowResult

    if candidate_task_id is None:
        return []
    baseline_pass_ids = {
        dataset_row_id
        for dataset_row_id, is_pass in db.query(
            EvalRowResult.dataset_row_id, EvalRowResult.is_pass
        )
        .filter(EvalRowResult.eval_task_id == baseline_task_id)
        .all()
        if is_pass and dataset_row_id is not None
    }
    if not baseline_pass_ids:
        return []
    candidate_failed = (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == candidate_task_id)
        .filter(
            (EvalRowResult.is_pass.is_(False)) | (EvalRowResult.error.isnot(None))
        )
        .order_by(EvalRowResult.row_index)
        .all()
    )
    regression: List[int] = []
    seen: set[int] = set()
    for row in candidate_failed:
        row_id = row.dataset_row_id
        if row_id is None or row_id not in baseline_pass_ids or row_id in seen:
            continue
        seen.add(row_id)
        regression.append(int(row_id))
        if len(regression) >= max(1, limit):
            break
    return regression


def _numeric(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _failure_overview(
    baseline_rows: List[Any],
    failed_rows: List[Any],
    slice_field: Optional[str],
) -> Dict[str, Any]:
    """基于全量失败行聚合的分布摘要：Thinker 只见明细子集，但知道整体结构。

    聚合结果只占几百 token，不受 max_thinker_rows 截断影响。
    """

    failed_ids = {row.dataset_row_id for row in failed_rows}
    field = str(slice_field or "").strip()

    by_slice: Dict[str, Dict[str, Any]] = {}
    if field:
        buckets: Dict[str, Dict[str, int]] = {}
        for row in baseline_rows:
            snapshot = row.input_snapshot if isinstance(row.input_snapshot, dict) else {}
            raw_value = snapshot.get(field)
            key = str(raw_value) if raw_value not in (None, "") else "__missing__"
            info = buckets.setdefault(key, {"total": 0, "failed": 0})
            info["total"] += 1
            if row.dataset_row_id in failed_ids:
                info["failed"] += 1
        by_slice = {
            key: {
                "total": info["total"],
                "failed": info["failed"],
                "pass_rate": round(
                    (info["total"] - info["failed"]) / info["total"], 4
                ),
            }
            for key, info in sorted(buckets.items())
        }

    metric_values: Dict[str, List[float]] = {}
    for row in failed_rows:
        scores = row.metric_scores if isinstance(row.metric_scores, dict) else {}
        for name, value in scores.items():
            number = _numeric(value)
            if number is not None:
                metric_values.setdefault(str(name), []).append(number)
    failed_metric_means = {
        name: round(sum(values) / len(values), 4)
        for name, values in metric_values.items()
    }

    error_counts: Dict[str, int] = {}
    for row in failed_rows:
        if row.error:
            key = str(row.error)[:80]
            error_counts[key] = error_counts.get(key, 0) + 1
    error_top = [
        {"error": key, "count": count}
        for key, count in sorted(error_counts.items(), key=lambda item: -item[1])[:5]
    ]

    return {
        "total_rows": len(baseline_rows),
        "total_failed": len(failed_rows),
        "by_slice": by_slice,
        "failed_metric_means": failed_metric_means,
        "error_top": error_top,
    }


def build_thinker_payload(
    db: Session,
    baseline_task: Any,
    current_prompt: str,
    previous_iterations: List[Any],
    max_rows: int,
    max_context_chars: int,
    slice_field: Optional[str] = None,
) -> Dict[str, Any]:
    """汇总 dev baseline 失败样本与 dev 已确认标注；holdout 不进入上下文。

    失败样本三个来源策略（防止每轮盯着同一批 30 条）：
    1. 上一轮候选评测引入的回归行（baseline 通过、候选失败）优先；
    2. baseline 失败行按轮次 offset 轮转，多轮逐步覆盖全部失败样本；
    3. 全量失败分布摘要（分片通过率、指标均值、错误类型）始终提供，
       明细受 max_thinker_rows 截断时 Thinker 仍知道整体失败结构。
    """

    from app.models.evaluation import EvalRowResult

    row_budget = max(1, int(max_rows))
    all_failed_rows = (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == baseline_task.id)
        .filter(
            (EvalRowResult.is_pass.is_(False)) | (EvalRowResult.error.isnot(None))
        )
        .order_by(EvalRowResult.row_index)
        .all()
    )
    total_failed = len(all_failed_rows)
    # 失败归因：随确认标注下发，Thinker 按"期望表现"语义消费 judge 行标注
    failure_attribution = {
        int(row.dataset_row_id): attribute_row_failure(baseline_task, row)["category"]
        for row in all_failed_rows
    }

    last_candidate_task_id = None
    if previous_iterations:
        last_candidate_task_id = getattr(previous_iterations[-1], "eval_task_id", None)
    # 回归行最多占明细预算的一半，保证 baseline 失败样本仍有机会进入上下文
    regression_limit = max(1, row_budget // 2)
    regression_row_ids = collect_regression_row_ids(
        db, baseline_task.id, last_candidate_task_id, limit=regression_limit
    )
    regression_rows: List[Any] = []
    if regression_row_ids and last_candidate_task_id:
        regression_rows = (
            db.query(EvalRowResult)
            .filter(EvalRowResult.eval_task_id == last_candidate_task_id)
            .filter(EvalRowResult.dataset_row_id.in_(regression_row_ids))
            .order_by(EvalRowResult.row_index)
            .all()
        )

    iteration_no = len(previous_iterations) + 1
    rotation_offset = 0
    if total_failed > row_budget:
        # 每轮窗口前移一个 row_budget，轮空后从头再来；多轮覆盖全部失败样本
        rotation_offset = ((iteration_no - 1) * row_budget) % total_failed
        rotated = all_failed_rows[rotation_offset:] + all_failed_rows[:rotation_offset]
    else:
        rotated = list(all_failed_rows)

    regression_keys = {row.dataset_row_id for row in regression_rows}
    selected = list(regression_rows) + [
        row for row in rotated if row.dataset_row_id not in regression_keys
    ]
    failed_rows = selected[:row_budget]

    baseline_rows = (
        db.query(EvalRowResult)
        .filter(EvalRowResult.eval_task_id == baseline_task.id)
        .all()
    )
    overview = _failure_overview(baseline_rows, all_failed_rows, slice_field)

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
                    "segments": annotation.get("segments") or [],
                    "source": annotation.get("source") or "human",
                    "confidence": annotation.get("confidence"),
                    "failure_attribution": failure_attribution.get(row_id),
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
        # F4：口径指纹不一致的旧标注不进优化上下文（降级为待重新确认）
        current_fingerprint = calibre_fingerprint(baseline_task)
        annotation_map = {item["row_id"]: item for item in confirmed_annotations}
        for record in persisted:
            row_id = int(record.dataset_row_id)
            if row_id not in dev_row_ids:
                continue
            record_fingerprint = getattr(record, "calibre_fingerprint", None)
            if record_fingerprint and record_fingerprint != current_fingerprint:
                continue
            annotation_map[row_id] = {
                "iteration_no": getattr(record, "iteration_id", None),
                "row_id": row_id,
                "expected_answer": record.expected_answer or "",
                "rationale": record.rationale or "",
                # 分段校正：模型输出含多个事项时，人工只针对其中部分给出正确答案
                "segments": record.segments or [],
                "source": record.source or "human",
                "confidence": record.confidence,
                "failure_attribution": failure_attribution.get(row_id),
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
                # 评测配置驱动的定向优化：只关注这些输出字段，其余字段瑕疵不驱动补丁
                "evaluation_focus": resolve_eval_focus(baseline_task),
                "failure_overview": {
                    **overview,
                    # shown_row_ids 在 _pack 内动态生成：明细被字符预算
                    # 裁剪后，Thinker 看到的 ID 列表与实际明细保持一致
                    "shown_row_ids": [row["dataset_row_id"] for row in rows],
                    "shown_count": len(rows),
                    "regression_row_ids": regression_row_ids,
                    "rotation": {
                        "iteration_no": iteration_no,
                        "window_offset_rows": rotation_offset,
                        "total_failed": total_failed,
                    },
                },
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
