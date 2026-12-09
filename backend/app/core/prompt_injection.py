"""提示词注入协议：请求模板通过 {{__prompt__}} 引用 PromptVersion 正文。"""

from __future__ import annotations

import typing as t

from sqlalchemy.orm import Session

PROMPT_INJECTION_FIELD = "__prompt__"
PROMPT_PLACEHOLDER = "{{__prompt__}}"


def template_has_placeholder(target_config: dict[str, t.Any] | None) -> bool:
    template = str((target_config or {}).get("request_body_template") or "")
    return PROMPT_PLACEHOLDER in template


def normalize_prompt_injection(value: t.Any) -> dict[str, t.Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("prompt_injection 必须是对象")
    field = str(value.get("field") or "")
    if field != PROMPT_INJECTION_FIELD:
        raise ValueError("prompt_injection.field 只支持 __prompt__")
    try:
        version_id = int(value.get("prompt_version_id"))
    except (TypeError, ValueError):
        raise ValueError("prompt_injection.prompt_version_id 不合法") from None
    if version_id <= 0:
        raise ValueError("prompt_injection.prompt_version_id 不合法")
    return {"field": PROMPT_INJECTION_FIELD, "prompt_version_id": version_id}


def validate_prompt_injection(
    db: Session,
    value: t.Any,
    target_config: dict[str, t.Any] | None,
    endpoint_target: t.Any | None = None,
) -> dict[str, t.Any] | None:
    """校验注入配置；未显式指定时可按被测接口当前已发布指针自动补齐。"""

    from app.models.optimization import PromptVersion

    injection = normalize_prompt_injection(value)
    if injection is None and endpoint_target is not None:
        current_id = getattr(endpoint_target, "current_prompt_version_id", None)
        if current_id and template_has_placeholder(target_config):
            injection = {
                "field": PROMPT_INJECTION_FIELD,
                "prompt_version_id": int(current_id),
            }
    if injection is None:
        return None
    if not template_has_placeholder(target_config):
        raise ValueError(f"被测接口请求模板必须包含 {PROMPT_PLACEHOLDER} 才能注入提示词")
    if not db.query(PromptVersion).filter(PromptVersion.id == injection["prompt_version_id"]).first():
        raise ValueError("提示词版本不存在")
    return injection


def resolve_prompt_content(db: Session, injection: dict[str, t.Any] | None) -> str | None:
    """取提示词正文；版本内容不可变，因此历史任务不受发布/回滚影响。"""

    if not injection:
        return None
    from app.models.optimization import PromptVersion

    normalized = normalize_prompt_injection(injection)
    if normalized is None:
        return None
    version = db.query(PromptVersion).filter(PromptVersion.id == normalized["prompt_version_id"]).first()
    if version is None:
        raise ValueError(f"提示词版本 {normalized['prompt_version_id']} 不存在")
    return version.content or ""
