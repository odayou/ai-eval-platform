"""eval_focus：从 baseline 评测配置解析定向标注目标字段。"""

from types import SimpleNamespace

from app.core.eval_focus import resolve_eval_focus


def _baseline(scenario_snapshot, response_mapping=None):
    return SimpleNamespace(scenario_snapshot=scenario_snapshot, response_mapping=response_mapping or {})


def test_exact_match_field_identified():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "demandType_match",
                        "display_name": "需求类型匹配",
                        "metric_type": "exact_match",
                        "config": {"field": "demandType", "expected_field": "expectedType"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert focus["resolved"] is True
    assert focus["target_fields"] == ["demandType"]
    assert "确定性指标" in focus["field_sources"]["demandType"][0]


def test_llm_prompt_variable_identified():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "demandType_judge",
                        "display_name": "需求类型判定",
                        "metric_type": "aspect_critic",
                        "config": {"definition": "根据 {demandType} 与参考答案判断分类是否正确"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert focus["resolved"] is True
    assert "demandType" in focus["target_fields"]
    assert any("提示词变量" in source for source in focus["field_sources"]["demandType"])


def test_endpoint_prefix_variable_identified():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "m",
                        "display_name": "M",
                        "metric_type": "numeric",
                        "config": {"prompt": "评估 {endpoint.demandType} 是否正确"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert "demandType" in focus["target_fields"]


def test_dataset_prefix_variable_excluded():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "m",
                        "display_name": "M",
                        "metric_type": "aspect_critic",
                        "config": {"definition": "根据 {dataset.demandType} 判断 {response} 质量"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert focus["resolved"] is False
    assert focus["target_fields"] == []


def test_no_variable_falls_back_to_unresolved():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "m",
                        "display_name": "M",
                        "metric_type": "aspect_critic",
                        "config": {"definition": "判断输出整体是否专业"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert focus["resolved"] is False
    assert focus["target_fields"] == []


def test_system_response_key_excluded():
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "m",
                        "display_name": "M",
                        "metric_type": "exact_match",
                        "config": {"field": "response"},
                    }
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert focus["resolved"] is False


def test_prompt_override_takes_priority():
    task = _baseline(
        {
            "metrics": [
                {
                    "prompt_override": "重点检查 {Projectreason}",
                    "metric_definition": {
                        "name": "m",
                        "display_name": "M",
                        "metric_type": "aspect_critic",
                        "config": {"prompt": "旧的 {demandType}"},
                    },
                }
            ]
        }
    )
    focus = resolve_eval_focus(task)
    assert "Projectreason" in focus["target_fields"]
    assert "demandType" not in focus["target_fields"]


def test_candidate_fields_from_response_mapping():
    task = _baseline(
        {"metrics": []},
        response_mapping={"response_path": "data.answer", "retrieved_contexts_path": "docs"},
    )
    focus = resolve_eval_focus(task)
    assert focus["candidate_fields"] == ["response", "retrieved_contexts"]


def test_multi_field_output_example():
    """示例场景：输出含 userType/judgmentBasic/demandType/demandTypeBasic/Projectreason，评测只关注 demandType。"""
    task = _baseline(
        {
            "metrics": [
                {
                    "metric_definition": {
                        "name": "dt",
                        "display_name": "需求类型",
                        "metric_type": "exact_match",
                        "config": {"field": "demandType", "expected_field": "expectedDemandType"},
                    }
                },
                {
                    "metric_definition": {
                        "name": "reason",
                        "display_name": "判断依据",
                        "metric_type": "aspect_critic",
                        "config": {"definition": "结合 {demandType} 判断 {Projectreason} 是否支撑分类结论"},
                    }
                },
            ]
        }
    )
    focus = resolve_eval_focus(task)
    # userType / judgmentBasic / demandTypeBasic 不在评测口径内
    assert focus["target_fields"] == ["Projectreason", "demandType"]
