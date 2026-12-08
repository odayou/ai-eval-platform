"""确定性匹配：实际值取接口解析结果，期望值取数据集原始行（允许同名）。"""

import asyncio

from app.core.evaluation_engine import ExactMatchMetric, _missing_fields_for_metrics


def _score(metric, row_data):
    return asyncio.run(metric.ascore(row_data, None))


def _endpoint_row(extracted, dataset_value="设计需求", field="demandType"):
    base = {field: dataset_value, "user_input": "问题"}
    extracted = extracted or {}
    return {
        **base,
        **extracted,
        "_dataset_data": base,
        "_endpoint_trace": {"extracted_fields": extracted},
    }


def test_same_field_name_compares_dataset_vs_extracted():
    """用户配置：field=expected_field=demandType，比较数据集期望值与模型解析值。"""

    metric = ExactMatchMetric(
        {"field": "demandType", "expected_field": "demandType", "mode": "exact"}
    )
    row = _endpoint_row({"demandType": "装修需求"})

    result = _score(metric, row)
    assert result.value == 0.0
    assert "实际值='装修需求'" in result.reason
    assert "期望值='设计需求'" in result.reason


def test_same_field_name_matching_values_pass():
    metric = ExactMatchMetric(
        {"field": "demandType", "expected_field": "demandType", "mode": "exact"}
    )
    row = _endpoint_row({"demandType": "设计需求"})

    assert _score(metric, row).value == 1.0


def test_endpoint_missing_extracted_field_never_falls_back_to_dataset():
    """解析失败时不能拿数据集同名列当实际值自比，应报缺字段。"""

    metric = ExactMatchMetric(
        {"field": "demandType", "expected_field": "demandType", "mode": "exact"}
    )
    row = _endpoint_row({})  # 模型没解析出 demandType

    result = _score(metric, row)
    assert result.value is None
    assert "缺少待比对字段 demandType" in result.reason


def test_offline_mode_still_uses_row_data():
    """离线评测没有 _endpoint_trace，行为不变。"""

    metric = ExactMatchMetric(
        {"field": "response", "expected_field": "reference", "mode": "exact"}
    )
    row = {
        "response": "室外装修",
        "reference": "室外装修",
        "_dataset_data": {"response": "室外装修", "reference": "室外装修"},
    }

    assert _score(metric, row).value == 1.0


def test_fixed_expected_value_still_works():
    metric = ExactMatchMetric(
        {"field": "demandType", "expected_value": "设计需求", "mode": "exact"}
    )
    row = _endpoint_row({"demandType": "设计需求"})

    assert _score(metric, row).value == 1.0


def test_missing_field_check_uses_extracted_fields_in_endpoint_mode():
    metric = ExactMatchMetric(
        {"field": "demandType", "expected_field": "demandType", "mode": "exact"}
    )
    metrics = [("expected_value", metric, None)]

    # 解析成功：不报缺失
    assert _missing_fields_for_metrics(_endpoint_row({"demandType": "装修需求"}), metrics) == []
    # 解析失败：即使数据集里有同名列，也要报待比对字段缺失
    assert _missing_fields_for_metrics(_endpoint_row({}), metrics) == ["demandType"]


def test_metric_config_allows_same_field_name(client):
    """同名字段是合法配置：数据集列=期望值，模型解析字段=实际值。"""

    resp = client.post(
        "/api/metrics",
        json={
            "name": "同名需求类型比对",
            "display_name": "同名需求类型比对",
            "metric_type": "exact_match",
            "config": {"field": "demandType", "expected_field": "demandType", "mode": "exact"},
            "category": "custom",
        },
    )
    assert resp.status_code == 201
