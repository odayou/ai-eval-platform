"""从被测接口请求模板自动抽取提示词正文，并生成注入版配置。

目的：让旧的"提示词写死在请求模板里"的接口无需人工改造即可接入提示词优化。
本模块只做纯数据变换，不写库、不改接口存档。
"""

from __future__ import annotations

import copy
import json
import typing as t

from app.core.prompt_injection import PROMPT_PLACEHOLDER

# 按优先级尝试的顶层字段名
TOP_LEVEL_FIELDS: tuple[str, ...] = ("system_prompt", "system", "prompt", "instruction")
MESSAGES_FIELD = "messages"
SYSTEM_ROLE = "system"

# 除 __prompt__ 外的占位符视为业务变量；正文里带这类变量说明无法安全抽取
_VARIABLE_RE = None


def _variable_re():
    global _VARIABLE_RE
    if _VARIABLE_RE is None:
        import re

        _VARIABLE_RE = re.compile(r"\{\{[^{}]+\}\}")
    return _VARIABLE_RE


class PromptExtractionError(ValueError):
    """提示词无法自动识别。"""


def _locate_field(parsed: dict[str, t.Any]) -> tuple[str, t.Any]:
    """返回 (字段路径, 当前值)。路径形如 system 或 messages.0.content。"""
    messages = parsed.get(MESSAGES_FIELD)
    if isinstance(messages, list):
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "").strip().lower()
            content = message.get("content")
            if role == SYSTEM_ROLE and isinstance(content, str) and content.strip():
                return f"{MESSAGES_FIELD}.{index}.content", content

    for field in TOP_LEVEL_FIELDS:
        value = parsed.get(field)
        if isinstance(value, str) and value.strip():
            return field, value

    raise PromptExtractionError(
        "未能自动识别提示词字段。请在请求模板的 system 消息或 system_prompt/system/prompt/instruction "
        "字段中写入提示词，或显式使用 {{__prompt__}} 占位符"
    )


def _get_by_path(root: dict[str, t.Any], path: str) -> t.Any:
    current: t.Any = root
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise PromptExtractionError(f"字段路径不存在: {path}")
    return current


def _set_by_path(root: dict[str, t.Any], path: str, value: t.Any) -> None:
    parts = path.split(".")
    current: t.Any = root
    for part in parts[:-1]:
        if isinstance(current, dict):
            if part not in current or not isinstance(current[part], (dict, list)):
                current[part] = {}
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            raise PromptExtractionError(f"字段路径不存在: {path}")
    leaf = parts[-1]
    if isinstance(current, dict):
        current[leaf] = value
    elif isinstance(current, list) and leaf.isdigit() and int(leaf) < len(current):
        current[int(leaf)] = value
    else:
        raise PromptExtractionError(f"字段路径不存在: {path}")


def extract_prompt_from_config(
    config: dict[str, t.Any] | None,
    field_path: str | None = None,
) -> dict[str, t.Any]:
    """抽取提示词并生成注入版配置。

    返回 dict:
      - prompt_text: 抽取到的提示词正文；模板已含占位符时为 None
      - injected_config: 把提示词字段替换为 {{__prompt__}} 后的配置副本
      - field_path: 命中的字段路径
      - field_value: 命中字段的原值
      - source: "explicit" | "system_message" | "top_level" | "placeholder"
    """
    source_config = copy.deepcopy(config or {})
    template = str(source_config.get("request_body_template") or "")
    try:
        parsed = json.loads(template)
    except (TypeError, ValueError) as exc:
        raise PromptExtractionError("请求体模板不是合法 JSON，无法自动识别提示词") from exc
    if not isinstance(parsed, dict):
        raise PromptExtractionError("请求体模板必须是 JSON 对象")

    if PROMPT_PLACEHOLDER in template:
        # 模板已经预留注入点：不抽正文，只确认字段路径供审计/预览
        if field_path:
            value = _get_by_path(parsed, field_path)
            path, source = field_path, "explicit"
        else:
            path, value = _locate_field(parsed)
            source = "system_message" if path.startswith(MESSAGES_FIELD) else "top_level"
        return {
            "prompt_text": None,
            "injected_config": source_config,
            "field_path": path,
            "field_value": str(value) if isinstance(value, str) else None,
            "source": source,
        }

    if field_path:
        path = field_path
        value = _get_by_path(parsed, path)
        if not isinstance(value, str) or not value.strip():
            raise PromptExtractionError(f"字段 {path} 不是非空文本，无法作为提示词正文")
        source = "explicit"
    else:
        path, value = _locate_field(parsed)
        source = "system_message" if path.startswith(MESSAGES_FIELD) else "top_level"

    other_vars = [
        match
        for match in _variable_re().findall(value)
        if match != PROMPT_PLACEHOLDER
    ]
    if other_vars:
        raise PromptExtractionError(
            f"提示词字段 {path} 含业务变量 {', '.join(sorted(set(other_vars)))}，"
            "无法安全抽取为版本正文；请在模板中直接使用 {{__prompt__}} 占位符"
        )

    _set_by_path(parsed, path, PROMPT_PLACEHOLDER)
    source_config["request_body_template"] = json.dumps(parsed, ensure_ascii=False)
    return {
        "prompt_text": value,
        "injected_config": source_config,
        "field_path": path,
        "field_value": value,
        "source": source,
    }
