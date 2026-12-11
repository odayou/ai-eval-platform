import asyncio
import json
from types import SimpleNamespace

import pytest

from sqlalchemy.orm import sessionmaker

from app.core.endpoint_eval import build_request_body
from app.core.evaluation_engine import run_evaluation
from app.models.optimization import OptimizationCampaign
from app.core.thinker import (
    THINKER_SYSTEM_PROMPT,
    apply_prompt_patch,
    build_thinker_payload,
    call_thinker,
    parse_thinker_output,
    validate_thinker_output,
)
from app.models.evaluation import EvalRowResult, EvalTask


TEMPLATE_WITH_PROMPT = json.dumps(
    {
        "system": "{{__prompt__}}",
        "question": "{{user_input}}",
    }
)


def _setup_env(client, test_llm_payload, template=TEMPLATE_WITH_PROMPT):
    llm = client.post("/api/llm-configs", json=test_llm_payload).json()
    metric = client.post(
        "/api/metrics",
        json={
            "name": "optimization_em",
            "display_name": "精确匹配",
            "metric_type": "exact_match",
            "config": {"field": "response", "expected_field": "reference"},
            "category": "custom",
        },
    ).json()
    scenario = client.post(
        "/api/scenarios",
        json={
            "name": "优化闭环场景",
            "description": "test",
            "scene_type": "rag",
            "sample_type": "single_turn",
            "metrics": [
                {
                    "metric_definition_id": metric["id"],
                    "weight": 1.0,
                    "pass_threshold": 1.0,
                }
            ],
        },
    ).json()
    dataset = client.post(
        "/api/datasets",
        json={
            "name": "优化闭环数据集",
            "sample_type": "single_turn",
            "field_schema": [
                {"name": "user_input", "type": "text", "required": True, "description": ""},
                {"name": "reference", "type": "text", "required": True, "description": ""},
            ],
        },
    ).json()
    for index in range(1, 5):
        client.post(
            f"/api/datasets/{dataset['id']}/rows",
            json={"data": {"user_input": f"q{index}", "reference": f"right{index}"}},
        )
    rows = client.get(f"/api/datasets/{dataset['id']}/rows", params={"page_size": 50}).json()["items"]
    target = client.post(
        "/api/endpoint-targets",
        json={
            "name": "可注入被测接口",
            "endpoint_url": "https://example.com/chat",
            "transport_mode": "json",
            "authorization": "Bearer test",
            "request_body_template": template,
            "response_mapping": {"response_path": "data.answer"},
        },
    ).json()
    gate = client.post(
        "/api/optimization/gate-policies",
        json={
            "name": "test-gate",
            "min_sample_size": 1,
            "min_pass_rate": 1.0,
            "min_pass_rate_delta": 0.5,
            "max_error_rate": 1.0,
            "core_metric_names": [],
            "slice_field": "",
            "require_holdout_pass": False,
            "auto_publish": False,
            "max_iterations": 5,
            "max_thinker_calls_per_iteration": 3,
            "max_thinker_rows": 30,
            "max_context_chars": 60000,
        },
    ).json()
    return {
        "llm": llm,
        "scenario": scenario,
        "dataset": dataset,
        "rows": rows,
        "target": target,
        "gate": gate,
    }


def _make_baseline(client, env, name, row_ids):
    response = client.post(
        "/api/evaluations",
        json={
            "name": name,
            "dataset_id": env["dataset"]["id"],
            "row_ids": row_ids,
            "scenario_id": env["scenario"]["id"],
            "llm_config_id": env["llm"]["id"],
            "evaluation_mode": "endpoint",
            "endpoint_target_id": env["target"]["id"],
            "response_mapping": {"response_path": "data.answer"},
            "result_save_mode": "task_only",
            "auto_run": False,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _fake_invoke(capture=None):
    async def fake(row_data, target_config):
        if capture is not None:
            capture.append(dict(row_data))
        prompt = str(row_data.get("__prompt__") or "")
        question = str(row_data.get("user_input") or "")
        answer = f"right{question[1:]}" if "新提示词" in prompt else "wrong"
        return {
            "status_code": 200,
            "latency_ms": 10,
            "raw_response": json.dumps({"data": {"answer": answer}}),
            "parsed_response": {"data": {"answer": answer}},
        }

    return fake


def _run_task(db, task_id):
    TestingSession = sessionmaker(bind=db.get_bind())
    asyncio.run(run_evaluation(task_id, TestingSession))


def _get_endpoint(client, endpoint_id):
    items = client.get("/api/endpoint-targets").json()
    return next(item for item in items if item["id"] == endpoint_id)


def test_request_body_renders_prompt_placeholder():
    body = build_request_body(
        {"user_input": "问题", "__prompt__": "提示词正文"},
        TEMPLATE_WITH_PROMPT,
    )
    assert body["system"] == "提示词正文"
    assert body["question"] == "问题"


def test_prompt_injection_is_resolved_at_runtime_and_kept_out_of_snapshot(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    prompt = client.post(
        "/api/optimization/prompt-versions",
        json={"name": "p0", "content": "运行时提示词"},
    ).json()
    captured = []

    async def always_correct(row_data, target_config):
        captured.append(dict(row_data))
        question = str(row_data.get("user_input") or "")
        answer = f"right{question[1:]}"
        return {
            "status_code": 200,
            "latency_ms": 10,
            "raw_response": json.dumps({"data": {"answer": answer}}),
            "parsed_response": {"data": {"answer": answer}},
        }

    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", always_correct)

    task = client.post(
        "/api/evaluations",
        json={
            "name": "注入评测",
            "dataset_id": env["dataset"]["id"],
            "row_ids": [env["rows"][0]["id"]],
            "scenario_id": env["scenario"]["id"],
            "llm_config_id": env["llm"]["id"],
            "evaluation_mode": "endpoint",
            "endpoint_target_id": env["target"]["id"],
            "result_save_mode": "task_only",
            "prompt_injection": {
                "field": "__prompt__",
                "prompt_version_id": prompt["id"],
            },
            "auto_run": False,
        },
    ).json()
    _run_task(db, task["id"])

    assert captured and captured[0]["__prompt__"] == "运行时提示词"
    result = db.query(EvalRowResult).filter(EvalRowResult.eval_task_id == task["id"]).one()
    assert result.is_pass is True
    assert "__prompt__" not in (result.input_snapshot or {})


def test_prompt_injection_requires_template_placeholder(client, test_llm_payload):
    env = _setup_env(
        client,
        test_llm_payload,
        template=json.dumps({"question": "{{user_input}}"}),
    )
    prompt = client.post(
        "/api/optimization/prompt-versions",
        json={"name": "p0", "content": "正文"},
    ).json()
    response = client.post(
        "/api/evaluations",
        json={
            "name": "缺少注入点",
            "dataset_id": env["dataset"]["id"],
            "scenario_id": env["scenario"]["id"],
            "evaluation_mode": "endpoint",
            "endpoint_target_id": env["target"]["id"],
            "prompt_injection": {
                "field": "__prompt__",
                "prompt_version_id": prompt["id"],
            },
            "auto_run": False,
        },
    )
    assert response.status_code == 400
    assert "{{__prompt__}}" in response.json()["detail"]


def test_thinker_payload_never_reads_holdout_rows(client, db, test_llm_payload, monkeypatch):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "dev", [env["rows"][0]["id"]])
    holdout = _make_baseline(client, env, "holdout", [env["rows"][1]["id"]])

    async def dev_fake(row_data, target_config):
        return {
            "status_code": 200,
            "latency_ms": 5,
            "raw_response": "DEV_ONLY_MARKER",
            "parsed_response": None,
        }

    async def holdout_fake(row_data, target_config):
        return {
            "status_code": 200,
            "latency_ms": 5,
            "raw_response": "HOLDOUT_SECRET_MARKER",
            "parsed_response": None,
        }

    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", dev_fake)
    _run_task(db, dev["id"])
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", holdout_fake)
    _run_task(db, holdout["id"])

    dev_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()
    payload = build_thinker_payload(db, dev_task, "当前提示词", [], 30, 60000)
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "DEV_ONLY_MARKER" in serialized
    assert "HOLDOUT_SECRET_MARKER" not in serialized
    assert payload["instruction"] == THINKER_SYSTEM_PROMPT


def test_thinker_payload_includes_confirmed_dev_annotations_only(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine
    from app.models.optimization import DatasetRowAnnotation

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(
        client,
        env,
        "dev for annotations",
        [env["rows"][0]["id"], env["rows"][1]["id"]],
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    dev_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "标注上下文测试",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    db.add(
        DatasetRowAnnotation(
            campaign_id=campaign["id"],
            iteration_id=1,
            dataset_id=env["dataset"]["id"],
            dataset_row_id=env["rows"][1]["id"],
            expected_answer="独立表答案",
            rationale="独立表依据",
            status="confirmed",
            source="human",
            confidence=0.95,
        )
    )
    db.commit()

    previous = [
        SimpleNamespace(
            campaign_id=campaign["id"],
            iteration_no=1,
            diagnosis_json={},
            hypothesis_json={},
            decision=None,
            confirmed_annotations_json=[
                {
                    "row_id": env["rows"][0]["id"],
                    "expected_answer": "人工确认答案",
                    "rationale": "人工确认依据",
                    "source": "human",
                    "confidence": 0.9,
                },
                {
                    "row_id": env["rows"][2]["id"],
                    "expected_answer": "HOLDOUT_ANSWER",
                    "rationale": "HOLDOUT_RATIONALE",
                    "source": "human",
                    "confidence": 0.9,
                },
            ],
        )
    ]

    payload = build_thinker_payload(db, dev_task, "当前提示词", previous, 30, 60000)
    annotations = payload["context"]["confirmed_annotations"]
    annotations_by_row = {item["row_id"]: item for item in annotations}
    assert set(annotations_by_row) == {env["rows"][0]["id"], env["rows"][1]["id"]}
    assert annotations_by_row[env["rows"][0]["id"]]["expected_answer"] == "人工确认答案"
    assert annotations_by_row[env["rows"][1]["id"]]["expected_answer"] == "独立表答案"
    assert "HOLDOUT_ANSWER" not in json.dumps(payload, ensure_ascii=False)
    assert "HOLDOUT_RATIONALE" not in json.dumps(payload, ensure_ascii=False)


def _extend_rows(client, env, count):
    for index in range(5, count + 1):
        client.post(
            f"/api/datasets/{env['dataset']['id']}/rows",
            json={"data": {"user_input": f"q{index}", "reference": f"right{index}"}},
        )
    return client.get(
        f"/api/datasets/{env['dataset']['id']}/rows", params={"page_size": 100}
    ).json()["items"]


def _partial_fake(pass_inputs):
    async def fake(row_data, target_config):
        question = str(row_data.get("user_input") or "")
        answer = f"right{question[1:]}" if question in pass_inputs else "wrong"
        return {
            "status_code": 200,
            "latency_ms": 10,
            "raw_response": json.dumps({"data": {"answer": answer}}),
            "parsed_response": {"data": {"answer": answer}},
        }

    return fake


def test_thinker_payload_rotation_and_failure_overview(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    rows = _extend_rows(client, env, 8)
    dev = _make_baseline(client, env, "dev rotation", [row["id"] for row in rows])
    monkeypatch.setattr(
        evaluation_engine, "invoke_endpoint", _partial_fake({"q1", "q2"})
    )
    _run_task(db, dev["id"])
    dev_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()

    payload = build_thinker_payload(
        db, dev_task, "当前提示词", [], 3, 60000, slice_field="user_input"
    )
    overview = payload["context"]["failure_overview"]
    assert overview["total_rows"] == 8
    assert overview["total_failed"] == 6
    assert overview["shown_count"] == 3
    assert overview["rotation"]["iteration_no"] == 1
    assert overview["rotation"]["window_offset_rows"] == 0
    shown_inputs = [
        item["input"]["user_input"] for item in payload["context"]["failed_rows"]
    ]
    assert shown_inputs == ["q3", "q4", "q5"]
    assert overview["by_slice"]["q3"] == {"total": 1, "failed": 1, "pass_rate": 0.0}
    assert overview["by_slice"]["q1"]["pass_rate"] == 1.0

    previous = [
        SimpleNamespace(
            campaign_id=None,
            iteration_no=1,
            eval_task_id=None,
            diagnosis_json={},
            hypothesis_json={},
            decision="reject",
            confirmed_annotations_json=[],
            reflection_json={"failed_checks": ["min_pass_rate_delta"]},
        )
    ]
    payload2 = build_thinker_payload(db, dev_task, "当前提示词", previous, 3, 60000)
    shown_inputs2 = [
        item["input"]["user_input"] for item in payload2["context"]["failed_rows"]
    ]
    assert shown_inputs2 == ["q6", "q7", "q8"]
    overview2 = payload2["context"]["failure_overview"]
    assert overview2["rotation"]["iteration_no"] == 2
    assert overview2["rotation"]["window_offset_rows"] == 3
    assert overview2["regression_row_ids"] == []


def test_thinker_payload_prioritizes_regression_rows(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    rows = _extend_rows(client, env, 8)
    dev = _make_baseline(client, env, "dev regression", [row["id"] for row in rows])
    monkeypatch.setattr(
        evaluation_engine, "invoke_endpoint", _partial_fake({"q1", "q2"})
    )
    _run_task(db, dev["id"])
    dev_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()

    candidate = _make_baseline(
        client, env, "上一轮候选", [row["id"] for row in rows]
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _partial_fake(set()))
    _run_task(db, candidate["id"])

    previous = [
        SimpleNamespace(
            campaign_id=None,
            iteration_no=1,
            eval_task_id=candidate["id"],
            diagnosis_json={},
            hypothesis_json={},
            decision="reject",
            confirmed_annotations_json=[],
            reflection_json=None,
        )
    ]
    payload = build_thinker_payload(db, dev_task, "当前提示词", previous, 4, 60000)
    overview = payload["context"]["failure_overview"]
    q1_id = rows[0]["id"]
    q2_id = rows[1]["id"]
    assert overview["regression_row_ids"] == [q1_id, q2_id]
    shown = payload["context"]["failed_rows"]
    assert [item["dataset_row_id"] for item in shown[:2]] == [q1_id, q2_id]
    assert shown[0]["input"]["user_input"] == "q1"
    # 回归行之后的窗口按轮转 offset=4 继续，而不是从 row_index 头部重复
    assert [item["input"]["user_input"] for item in shown[2:]] == ["q7", "q8"]


def test_reflection_json_contains_regression_row_ids(
    client, db, test_llm_payload, monkeypatch
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine
    from app.models.optimization import OptimizationIteration

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(
        client, env, "dev reflection", [row["id"] for row in env["rows"]]
    )
    monkeypatch.setattr(
        evaluation_engine, "invoke_endpoint", _partial_fake({"q1", "q2", "q3", "q4"})
    )
    _run_task(db, dev["id"])
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "反思回归测试",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    monkeypatch.setattr(
        evaluation_engine, "invoke_endpoint", _partial_fake({"q2", "q3", "q4"})
    )
    _run_task(db, iteration["eval_task_id"])
    client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    )
    decided = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/decide",
        json={"action": "reject"},
    ).json()
    assert decided["decision"] == "reject"
    record = (
        db.query(OptimizationIteration)
        .filter(OptimizationIteration.id == iteration["id"])
        .one()
    )
    assert record.reflection_json["regression_row_ids"] == [env["rows"][0]["id"]]


def test_thinker_output_validation_rejects_bad_evidence_and_patch():
    base_prompt = "请回答：旧提示词。旧提示词"
    good = parse_thinker_output(
        json.dumps(
            {
                "diagnosis": {"evidence_row_ids": [1, 2]},
                "hypothesis": {"statement": "改为新提示词"},
                "annotation_candidates": [{"row_id": 2, "expected_answer": "答案"}],
                "prompt_patch": {
                    "type": "replace_text",
                    "old_text": "旧提示词。旧提示词",
                    "new_text": "新提示词",
                },
                "confidence": 0.8,
            }
        )
    )
    validate_thinker_output(good, base_prompt, {1, 2})
    assert apply_prompt_patch(base_prompt, good.prompt_patch) == "请回答：新提示词"

    bad_row = parse_thinker_output(
        json.dumps(
            {
                "diagnosis": {"evidence_row_ids": [99]},
                "prompt_patch": {"type": "full_rewrite", "new_text": "全新"},
            }
        )
    )
    try:
        validate_thinker_output(bad_row, base_prompt, {1, 2})
    except ValueError as exc:
        assert "非 dev" in str(exc)
    else:
        raise AssertionError("非 dev 行证据应被拒绝")

    bad_patch = parse_thinker_output(
        json.dumps(
            {
                "prompt_patch": {
                    "type": "replace_text",
                    "old_text": "旧提示词",
                    "new_text": "新",
                }
            }
        )
    )
    try:
        validate_thinker_output(bad_patch, base_prompt, {1, 2})
    except ValueError as exc:
        assert "唯一" in str(exc)
    else:
        raise AssertionError("非唯一 old_text 应被拒绝")


def test_manual_iteration_gate_publish_rollback_and_auto_publish_default(
    client, db, test_llm_payload, monkeypatch
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "dev baseline", [env["rows"][0]["id"], env["rows"][1]["id"]])
    holdout = _make_baseline(
        client,
        env,
        "holdout baseline",
        [env["rows"][2]["id"], env["rows"][3]["id"]],
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    _run_task(db, holdout["id"])

    # v1: 被测接口模板含占位符，初始提示词作为可回滚的已发布版本
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "端到端闭环",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "holdout_baseline_eval_id": holdout["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    assert campaign["status"] == "CREATED"
    assert campaign["current_prompt_version_id"] == campaign["initial_prompt_version_id"]
    assert campaign["last_gate_result"] is None

    endpoint_after_create = _get_endpoint(client, env["target"]["id"])
    assert endpoint_after_create["current_prompt_version_id"] == campaign["initial_prompt_version_id"]

    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    iteration_response = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换成新提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    )
    assert iteration_response.status_code == 200, iteration_response.text
    iteration = iteration_response.json()
    assert iteration["status"] == "EVAL_RUNNING"
    assert "新提示词" in iteration["candidate_prompt_content"]

    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    assert detail["gate_policy"]["auto_publish"] is False
    assert len(detail["iterations"]) == 1
    # P1 修复回归：候选评测未通过门禁前不得抢占 current 指针
    assert detail["campaign"]["current_prompt_version_id"] == campaign["initial_prompt_version_id"]

    _run_task(db, iteration["eval_task_id"])
    refreshed = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert refreshed["status"] == "EVAL_RUNNING"  # dev 门禁通过，已创建 holdout 候选评测
    assert refreshed["holdout_eval_task_id"]

    # P1 修复回归：holdout 失败时允许在预算内重建评测，不允许卡死
    holdout_task = db.query(EvalTask).filter(EvalTask.id == refreshed["holdout_eval_task_id"]).one()
    holdout_task.status = "failed"
    db.commit()
    retry_refresh = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert retry_refresh["status"] == "EVAL_RUNNING"
    assert retry_refresh["holdout_eval_task_id"] != refreshed["holdout_eval_task_id"]

    _run_task(db, retry_refresh["holdout_eval_task_id"])
    final_refresh = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert final_refresh["status"] == "GATE_PASSED"
    assert final_refresh["gate_result_json"]["passed"] is True
    assert final_refresh["gate_result_json"]["holdout"]["passed"] is True
    assert final_refresh["gate_result_json"]["auto_publish_allowed"] is False

    campaign_after_gate = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()["campaign"]
    assert campaign_after_gate["status"] == "GATE_CHECKING"  # auto_publish 默认关闭
    assert campaign_after_gate["published_prompt_version_id"] is None

    decided = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/decide",
        json={"action": "gate"},
    ).json()
    assert decided["decision"] == "accept"
    repeated = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/decide",
        json={"action": "gate"},
    ).json()
    assert repeated["decision"] == "accept"
    assert len(client.get(f"/api/optimization/campaigns/{campaign['id']}").json()["iterations"]) == 1
    # accept 后才允许推进 current 指针
    campaign_after_decide = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()["campaign"]
    assert campaign_after_decide["current_prompt_version_id"] == iteration["candidate_prompt_version_id"]

    published = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/publish",
        json={"iteration_id": iteration["id"]},
    ).json()
    assert published["decision"] == "publish"
    endpoint_published = _get_endpoint(client, env["target"]["id"])
    assert endpoint_published["current_prompt_version_id"] == iteration["candidate_prompt_version_id"]

    rolled_back = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/rollback",
        json={"reason": "验证回滚"},
    ).json()
    assert rolled_back["status"] == "ROLLED_BACK"
    endpoint_rolled_back = _get_endpoint(client, env["target"]["id"])
    assert endpoint_rolled_back["current_prompt_version_id"] == campaign["initial_prompt_version_id"]


def test_thinker_uses_llm_config_by_default_and_endpoint_when_configured(
    client, db, test_llm_payload, monkeypatch
):
    import openai

    env = _setup_env(client, test_llm_payload)
    captured = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            captured["llm_kwargs"] = kwargs
            content = json.dumps({"source": "llm_config"})
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
            )

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "AsyncOpenAI", FakeOpenAI)
    campaign = SimpleNamespace(
        thinker_llm_config_id=env["llm"]["id"], thinker_endpoint_id=None
    )
    raw = asyncio.run(call_thinker(db, campaign, {"task": "analyze"}))
    assert json.loads(raw)["source"] == "llm_config"
    assert captured["client_kwargs"]["base_url"] == test_llm_payload["api_base_url"]
    assert captured["llm_kwargs"]["model"] == test_llm_payload["model_name"]

    endpoint_capture = {}

    async def fake_invoke(row_data, target_config):
        endpoint_capture["config"] = target_config
        return {
            "status_code": 200,
            "raw_response": "",
            "parsed_response": {"data": {"answer": json.dumps({"source": "endpoint"})}},
        }

    monkeypatch.setattr("app.core.thinker.invoke_endpoint", fake_invoke)
    endpoint_campaign = SimpleNamespace(
        thinker_llm_config_id=env["llm"]["id"],
        thinker_endpoint_id=env["target"]["id"],
    )
    endpoint_raw = asyncio.run(call_thinker(db, endpoint_campaign, {"task": "analyze"}))
    assert json.loads(endpoint_raw)["source"] == "endpoint"
    assert endpoint_capture["config"]["endpoint_url"] == env["target"]["endpoint_url"]


def test_annotation_workbench_save_endpoint_validates_dev_rows(
    client, db, test_llm_payload, monkeypatch
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(
        client,
        env,
        "annotation dev baseline",
        [env["rows"][0]["id"], env["rows"][1]["id"]],
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "标注工作台校验",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()

    invalid = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations",
        json={
            "iteration_id": iteration["id"],
            "items": [
                {
                    "row_id": env["rows"][2]["id"],
                    "expected_answer": "Holdout 答案",
                    "rationale": "不应进入",
                    "status": "confirmed",
                }
            ],
        },
    )
    assert invalid.status_code == 422
    assert "非 dev" in invalid.json()["detail"]

    valid = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations",
        json={
            "iteration_id": iteration["id"],
            "items": [
                {
                    "row_id": env["rows"][0]["id"],
                    "expected_answer": "人工正确答案",
                    "rationale": "人工判断依据",
                    "status": "confirmed",
                    "source": "human",
                    "confidence": 0.95,
                }
            ],
        },
    )
    assert valid.status_code == 200
    assert valid.json()["confirmed_count"] == 1

    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    saved = detail["iterations"][0]["confirmed_annotations_json"]
    assert len(saved) == 1
    assert saved[0]["expected_answer"] == "人工正确答案"
    assert saved[0]["rationale"] == "人工判断依据"

    persisted = detail["annotations"]
    assert len(persisted) == 1
    assert persisted[0]["dataset_row_id"] == env["rows"][0]["id"]
    assert persisted[0]["status"] == "confirmed"
    assert persisted[0]["expected_answer"] == "人工正确答案"

    versions = detail["annotation_versions"]
    assert len(versions) == 1
    assert versions[0]["annotation_count"] == 1
    assert versions[0]["annotation_ids"] == [persisted[0]["id"]]
    assert any(log["action"] == "annotation.save" for log in detail["audit_logs"])

    # row_ids 为新字段名，annotation_ids 仍保留兼容；
    # F2 防护：批量确认模型建议必须显式声明已逐条复核
    no_review = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations/confirm",
        json={
            "iteration_id": iteration["id"],
            "row_ids": [env["rows"][0]["id"]],
        },
    )
    assert no_review.status_code == 422
    assert "复核" in no_review.json()["detail"]

    confirmed = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations/confirm",
        json={
            "iteration_id": iteration["id"],
            "row_ids": [env["rows"][0]["id"]],
            "review": True,
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["confirmed_count"] == 1


def test_campaign_auto_split_creates_baselines(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api

    env = _setup_env(client, test_llm_payload)
    for index in range(5, 51):
        client.post(
            f"/api/datasets/{env['dataset']['id']}/rows",
            json={"data": {"user_input": f"q{index}", "reference": f"right{index}"}},
        )
    rows = client.get(
        f"/api/datasets/{env['dataset']['id']}/rows", params={"page_size": 100}
    ).json()["items"]
    assert len(rows) == 50

    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    payload = {
        "name": "自动切分闭环",
        "subject_endpoint_id": env["target"]["id"],
        "thinker_llm_config_id": env["llm"]["id"],
        "dataset_id": env["dataset"]["id"],
        "scenario_id": env["scenario"]["id"],
        "baseline_llm_config_id": env["llm"]["id"],
        "split_seed": "fixed-split",
        "auto_run_baselines": False,
        "gate_policy_id": env["gate"]["id"],
        "initial_prompt_name": "v0",
        "initial_prompt_content": "旧提示词",
    }
    campaign = client.post("/api/optimization/campaigns", json=payload).json()
    split = campaign["split_snapshot"]
    assert split["method"] == "hash_auto_split"
    assert split["split_key"] == "fixed-split"
    assert split["sample_count"] == 50
    assert len(split["dev"]["row_ids"]) == 30
    assert len(split["validation"]["row_ids"]) == 10
    assert len(split["holdout"]["row_ids"]) == 10
    assert split["dev"]["eval_task_id"]
    assert split["validation"]["eval_task_id"]
    assert split["holdout"]["eval_task_id"]

    # 同一 split_seed 的切分结果可重现
    payload["name"] = "自动切分闭环-复现"
    repeated = client.post("/api/optimization/campaigns", json=payload).json()
    assert repeated["split_snapshot"]["dev"]["row_ids"] == split["dev"]["row_ids"]
    assert repeated["split_snapshot"]["holdout"]["row_ids"] == split["holdout"]["row_ids"]


def test_iteration_requires_completed_dev_baseline(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api

    env = _setup_env(client, test_llm_payload)
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    # 自动切分模式：baseline 仍是 pending，此时不能开迭代
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "baseline 未就绪",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dataset_id": env["dataset"]["id"],
            "scenario_id": env["scenario"]["id"],
            "baseline_llm_config_id": env["llm"]["id"],
            "auto_run_baselines": False,
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    response = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    )
    assert response.status_code == 422
    assert "baseline 评测必须已完成" in response.json()["detail"]


def test_refresh_while_holdout_running_keeps_iteration_running(
    client, db, test_llm_payload, monkeypatch
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "dev", [env["rows"][0]["id"], env["rows"][1]["id"]])
    holdout = _make_baseline(
        client, env, "holdout", [env["rows"][2]["id"], env["rows"][3]["id"]]
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    _run_task(db, holdout["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "holdout 运行中刷新",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "holdout_baseline_eval_id": holdout["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    _run_task(db, iteration["eval_task_id"])
    first = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert first["status"] == "EVAL_RUNNING"
    assert first["holdout_eval_task_id"]

    # holdout 任务仍是 pending，重复刷新不能把迭代判死
    again = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert again["status"] == "EVAL_RUNNING"
    assert again["gate_result_json"]["passed"] is False
    assert again["gate_result_json"]["holdout"]["status"] == "pending"
    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()["campaign"]
    assert detail["status"] == "EVALUATING"

    _run_task(db, again["holdout_eval_task_id"])
    final = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert final["status"] == "GATE_PASSED"


def test_small_sample_never_auto_publishes_and_pending_publish_blocks_next_iteration(
    client, db, test_llm_payload, monkeypatch
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    policy = client.post(
        "/api/optimization/gate-policies",
        json={
            "name": "small-auto-publish",
            "min_sample_size": 1,
            "min_pass_rate": 1.0,
            "min_pass_rate_delta": 0.0,
            "max_error_rate": 1.0,
            "core_metric_names": [],
            "slice_field": "",
            "auto_publish": True,
            "require_holdout_pass": False,
        },
    ).json()
    dev = _make_baseline(client, env, "small dev", [env["rows"][0]["id"]])
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "小样本禁止自动发布",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": policy["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    patch = {
        "type": "replace_text",
        "old_text": "旧提示词",
        "new_text": "新提示词",
    }
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={"use_thinker": False, "prompt_patch_json": patch},
    ).json()
    _run_task(db, iteration["eval_task_id"])
    gate = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert gate["status"] == "GATE_PASSED"
    assert gate["gate_result_json"]["auto_publish_allowed"] is False

    decided = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/decide",
        json={"action": "gate"},
    ).json()
    assert decided["decision"] == "accept"
    assert (
        _get_endpoint(client, env["target"]["id"])["current_prompt_version_id"]
        == campaign["initial_prompt_version_id"]
    )

    blocked = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={"use_thinker": False, "prompt_patch_json": patch},
    )
    assert blocked.status_code == 409
    assert "未发布" in blocked.json()["detail"]

    published = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/publish",
        json={"iteration_id": iteration["id"]},
    ).json()
    assert published["decision"] == "publish"
    resumed = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "prompt_patch_json": {"type": "full_rewrite", "new_text": "新提示词"},
        },
    )
    assert resumed.status_code == 200, resumed.text


def test_thinker_budget_blocks_next_call(db):
    from app.core.thinker import ThinkerBudgetExceeded, call_thinker

    campaign = SimpleNamespace(
        thinker_llm_config_id=1,
        thinker_endpoint_id=None,
        thinker_call_count=0,
        thinker_token_count=95,
        thinker_token_budget=100,
        max_iterations=5,
        gate_policy=None,
    )
    with pytest.raises(ThinkerBudgetExceeded, match="预算耗尽"):
        asyncio.run(call_thinker(db, campaign, {"payload": "x" * 200}))


def _mock_thinker(monkeypatch, patch):
    import app.api.optimization as optimization_api
    from app.core.thinker import parse_thinker_output

    output = parse_thinker_output(
        json.dumps(
            {
                "diagnosis": {"evidence_row_ids": []},
                "hypothesis": {"statement": "自动改写"},
                "annotation_candidates": [],
                "prompt_patch": patch,
                "confidence": 0.9,
            }
        )
    )

    async def fake_think(db, campaign, payload, current_prompt, allowed_dev_row_ids, max_calls):
        return output, json.dumps(output.model_dump(), ensure_ascii=False)

    monkeypatch.setattr(optimization_api, "think_with_retry", fake_think)


def _mock_eval_wait(client, db, monkeypatch):
    from app.core import evaluation_engine, optimization_orchestrator
    from app.core.evaluation_engine import run_evaluation
    from app.models.evaluation import EvalTask

    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())

    async def fake_wait(session, task_id):
        task = session.query(EvalTask).filter(EvalTask.id == task_id).first()
        if task is not None and task.status == "pending":
            await run_evaluation(task.id, sessionmaker(bind=session.get_bind()))
        return True

    monkeypatch.setattr(optimization_orchestrator, "_wait_for_eval", fake_wait)


def _prepare_auto_loop_campaign(
    client, db, test_llm_payload, monkeypatch, max_iterations=1, budget=200000
):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "auto dev", [env["rows"][0]["id"], env["rows"][1]["id"]])
    holdout = _make_baseline(
        client, env, "auto holdout", [env["rows"][2]["id"], env["rows"][3]["id"]]
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    _run_task(db, holdout["id"])
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "自动多轮",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "holdout_baseline_eval_id": holdout["id"],
            "gate_policy_id": env["gate"]["id"],
            "max_iterations": max_iterations,
            "thinker_token_budget": budget,
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    record = db.query(OptimizationCampaign).filter(OptimizationCampaign.id == campaign["id"]).one()
    record.auto_loop_enabled = True
    db.commit()
    return env, campaign


def test_auto_loop_stops_on_gate_pass_and_waits_for_human_publish(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import optimization_orchestrator
    from app.models.optimization import OptimizationCampaign

    _mock_thinker(
        monkeypatch,
        {"type": "replace_text", "old_text": "旧提示词", "new_text": "新提示词"},
    )
    env, campaign = _prepare_auto_loop_campaign(
        client, db, test_llm_payload, monkeypatch
    )
    _mock_eval_wait(client, db, monkeypatch)
    TestingSession = sessionmaker(bind=db.get_bind())
    asyncio.run(optimization_orchestrator._run_auto_loop(campaign["id"], TestingSession))

    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    assert len(detail["iterations"]) == 1
    assert detail["iterations"][0]["decision"] == "accept"
    assert detail["campaign"]["status"] == "ACCEPTED"
    assert detail["campaign"]["auto_loop_enabled"] is False
    assert (
        _get_endpoint(client, env["target"]["id"])["current_prompt_version_id"]
        == campaign["initial_prompt_version_id"]
    )


def test_auto_loop_continues_after_gate_failure_until_max_iterations(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import optimization_orchestrator
    from app.models.optimization import OptimizationCampaign

    _mock_thinker(
        monkeypatch,
        {"type": "full_rewrite", "new_text": "错误提示词"},
    )
    _env, campaign = _prepare_auto_loop_campaign(
        client, db, test_llm_payload, monkeypatch, max_iterations=2
    )
    _mock_eval_wait(client, db, monkeypatch)
    TestingSession = sessionmaker(bind=db.get_bind())
    asyncio.run(optimization_orchestrator._run_auto_loop(campaign["id"], TestingSession))

    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    assert len(detail["iterations"]) == 2
    assert all(item["decision"] == "reject" for item in detail["iterations"])
    assert all(
        item["reflection_json"] and item["reflection_json"]["failed_checks"]
        for item in detail["iterations"]
    )
    assert detail["campaign"]["status"] == "REJECTED"
    assert detail["campaign"]["auto_loop_enabled"] is False
    assert any(
        log["action"] == "auto_loop.max_iterations" for log in detail["audit_logs"]
    )


def test_auto_loop_stops_immediately_when_budget_exhausted(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import optimization_orchestrator
    from app.models.optimization import OptimizationCampaign

    _env, campaign = _prepare_auto_loop_campaign(
        client, db, test_llm_payload, monkeypatch, budget=1000
    )
    record = db.query(OptimizationCampaign).filter(OptimizationCampaign.id == campaign["id"]).one()
    record.thinker_token_count = 1000
    db.commit()
    _mock_eval_wait(client, db, monkeypatch)
    TestingSession = sessionmaker(bind=db.get_bind())
    asyncio.run(optimization_orchestrator._run_auto_loop(campaign["id"], TestingSession))

    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    assert detail["iterations"] == []
    assert detail["campaign"]["status"] == "BUDGET_EXHAUSTED"
    assert detail["campaign"]["auto_loop_enabled"] is False
    assert any(
        log["action"] == "auto_loop.budget_exhausted" for log in detail["audit_logs"]
    )


def _setup_validation_campaign(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    for index in range(5, 51):
        client.post(
            f"/api/datasets/{env['dataset']['id']}/rows",
            json={"data": {"user_input": f"q{index}", "reference": f"right{index}"}},
        )
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "validation 复核闭环",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dataset_id": env["dataset"]["id"],
            "scenario_id": env["scenario"]["id"],
            "baseline_llm_config_id": env["llm"]["id"],
            "split_seed": "validation-split",
            "auto_run_baselines": False,
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    split = campaign["split_snapshot"]
    for name in ("dev", "validation", "holdout"):
        _run_task(db, split[name]["eval_task_id"])
    db.expire_all()
    return env, campaign, split


def test_validation_stage_runs_between_dev_and_holdout(client, db, test_llm_payload, monkeypatch):
    _env, campaign, _split = _setup_validation_campaign(
        client, db, test_llm_payload, monkeypatch
    )
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换成新提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    assert iteration["status"] == "EVAL_RUNNING"
    _run_task(db, iteration["eval_task_id"])

    first = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert first["status"] == "EVAL_RUNNING"
    assert first["validation_eval_task_id"]
    assert first["validation_attempts"] == 1
    assert first["holdout_eval_task_id"] is None
    assert first["validation_task_status"] == "pending"

    _run_task(db, first["validation_eval_task_id"])
    second = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert second["status"] == "EVAL_RUNNING"
    assert second["holdout_eval_task_id"]
    assert second["gate_result_json"]["validation"]["applied"] is True
    assert second["gate_result_json"]["validation"]["passed"] is True

    _run_task(db, second["holdout_eval_task_id"])
    final = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert final["status"] == "GATE_PASSED"
    assert final["gate_result_json"]["validation"]["passed"] is True
    assert final["gate_result_json"]["holdout"]["passed"] is True
    assert "validation" in final["report_summary_snapshot"]


def test_validation_failure_stops_before_holdout(client, db, test_llm_payload, monkeypatch):
    _env, campaign, split = _setup_validation_campaign(
        client, db, test_llm_payload, monkeypatch
    )
    # baseline 全通过，候选全失败 → 明显回退
    validation_baseline = db.query(EvalTask).filter(
        EvalTask.id == split["validation"]["eval_task_id"]
    ).one()
    for row in validation_baseline.row_results:
        row.is_pass = True
    db.commit()
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换成新提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    _run_task(db, iteration["eval_task_id"])
    first = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    _run_task(db, first["validation_eval_task_id"])

    # 让 validation 候选相对 baseline 明显回退，验证早停不跑 holdout
    validation_task = db.query(EvalTask).filter(
        EvalTask.id == first["validation_eval_task_id"]
    ).one()
    for row in validation_task.row_results:
        row.is_pass = False
    db.commit()

    failed = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert failed["status"] == "GATE_FAILED"
    assert failed["holdout_eval_task_id"] is None
    assert failed["gate_result_json"]["validation"]["applied"] is True
    assert failed["gate_result_json"]["validation"]["passed"] is False
    assert any(
        check["name"] == "validation_no_regression" and not check["passed"]
        for check in failed["gate_result_json"]["checks"]
    )


def test_validation_running_does_not_fail_iteration(client, db, test_llm_payload, monkeypatch):
    _env, campaign, _split = _setup_validation_campaign(
        client, db, test_llm_payload, monkeypatch
    )
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换成新提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    _run_task(db, iteration["eval_task_id"])
    first = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    validation_task = db.query(EvalTask).filter(
        EvalTask.id == first["validation_eval_task_id"]
    ).one()
    validation_task.status = "running"
    db.commit()

    still_running = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert still_running["status"] == "EVAL_RUNNING"
    assert still_running["gate_result_json"]["passed"] is False
    assert still_running["validation_task_status"] == "running"


def test_validation_attempts_are_capped(client, db, test_llm_payload, monkeypatch):
    _env, campaign, _split = _setup_validation_campaign(
        client, db, test_llm_payload, monkeypatch
    )
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换成新提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    _run_task(db, iteration["eval_task_id"])

    current = iteration
    for _ in range(3):
        current = client.post(
            f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
        ).json()
        task = db.query(EvalTask).filter(
            EvalTask.id == current["validation_eval_task_id"]
        ).one()
        task.status = "failed"
        db.commit()
        db.expire_all()

    final = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterations/{iteration['id']}/refresh"
    ).json()
    assert final["validation_attempts"] == 3
    assert final["status"] == "GATE_FAILED"
    assert final["holdout_eval_task_id"] is None


LEGACY_TEMPLATE = json.dumps(
    {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "你是资深客服，回答要简洁分点。"},
            {"role": "user", "content": "{{user_input}}"},
        ],
    }
)


def _legacy_env(client, test_llm_payload):
    return _setup_env(client, test_llm_payload, template=LEGACY_TEMPLATE)


def test_legacy_endpoint_prompt_is_extracted_automatically(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api

    env = _legacy_env(client, test_llm_payload)
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    response = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "旧接口自动抽取",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dataset_id": env["dataset"]["id"],
            "scenario_id": env["scenario"]["id"],
            "baseline_llm_config_id": env["llm"]["id"],
            "auto_run_baselines": False,
            "gate_policy_id": env["gate"]["id"],
        },
    )
    assert response.status_code == 201, response.text
    campaign = response.json()
    versions = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()["prompt_versions"]
    initial = next(item for item in versions if item["id"] == campaign["initial_prompt_version_id"])
    assert initial["content"] == "你是资深客服，回答要简洁分点。"

    from app.models.optimization import AuditLog

    create_log = (
        db.query(AuditLog).filter(AuditLog.action == "campaign.create").order_by(AuditLog.id.desc()).first()
    )
    assert create_log is not None
    assert "extracted:messages.0.content" in create_log.result_ref

    from app.models.optimization import OptimizationCampaign

    stored = db.query(OptimizationCampaign).filter(OptimizationCampaign.id == campaign["id"]).one()
    rendered = build_request_body(
        {"user_input": "问题", "__prompt__": initial["content"]},
        stored.subject_config_snapshot["request_body_template"],
    )
    assert rendered["messages"][0]["content"] == initial["content"]
    # 接口存档本身不被改写
    stored = json.loads(_get_endpoint(client, env["target"]["id"])["request_body_template"])
    assert stored["messages"][0]["content"] == "你是资深客服，回答要简洁分点。"


def test_prompt_preview_returns_extracted_text_without_writing(client, test_llm_payload):
    env = _legacy_env(client, test_llm_payload)
    response = client.post(
        "/api/optimization/prompt-preview",
        json={"subject_endpoint_id": env["target"]["id"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["prompt_text"] == "你是资深客服，回答要简洁分点。"
    assert data["field_path"] == "messages.0.content"
    assert "{{__prompt__}}" in data["injected_request_body_template"]
    injected = json.loads(data["injected_request_body_template"])
    assert injected["messages"][0]["content"] == "{{__prompt__}}"
    assert data["already_injected"] is False
    stored = json.loads(_get_endpoint(client, env["target"]["id"])["request_body_template"])
    assert stored["messages"][0]["content"] == "你是资深客服，回答要简洁分点。"


def test_prompt_preview_on_already_injected_endpoint(client, test_llm_payload):
    env = _setup_env(client, test_llm_payload)
    response = client.post(
        "/api/optimization/prompt-preview",
        json={"subject_endpoint_id": env["target"]["id"]},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["already_injected"] is True
    assert data["prompt_text"] is None
    assert data["field_path"] == "system"


def test_legacy_baseline_prompt_mismatch_is_rejected(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _legacy_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "legacy-dev", [env["rows"][0]["id"]])
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    response = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "口径错配拦截",
            "subject_endpoint_id": env["target"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_content": "完全不同的提示词",
        },
    )
    assert response.status_code == 422
    assert "口径错配" in response.json()["detail"]


def test_legacy_baseline_auto_extracts_matching_prompt(client, db, test_llm_payload, monkeypatch):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _legacy_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "legacy-dev-ok", [env["rows"][0]["id"]])
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)
    response = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "旧 baseline 自动对齐",
            "subject_endpoint_id": env["target"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "gate_policy_id": env["gate"]["id"],
        },
    )
    assert response.status_code == 201, response.text
    campaign = response.json()
    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    initial = next(
        item for item in detail["prompt_versions"]
        if item["id"] == campaign["initial_prompt_version_id"]
    )
    assert initial["content"] == "你是资深客服，回答要简洁分点。"


def test_extract_usage_handles_openai_and_anthropic_shapes():
    from app.core.endpoint_eval import extract_usage

    assert extract_usage({
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    }) == {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    assert extract_usage({
        "usage": {"input_tokens": "80", "output_tokens": 30}
    }) == {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110}
    assert extract_usage({"data": {"answer": "x"}}) is None
    assert extract_usage({"usage": "not-a-dict"}) is None


def _cost_setup(client, db, test_llm_payload, monkeypatch, *, with_usage=False):
    import app.api.optimization as optimization_api
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    for index in range(5, 51):
        client.post(
            f"/api/datasets/{env['dataset']['id']}/rows",
            json={"data": {"user_input": f"q{index}", "reference": f"right{index}"}},
        )
    monkeypatch.setattr(optimization_api, "_launch_evaluation", lambda task_id: None)

    async def fake_with_usage(row_data, target_config):
        prompt = str(row_data.get("__prompt__") or "")
        question = str(row_data.get("user_input") or "")
        answer = f"right{question[1:]}" if "新提示词" in prompt else "wrong"
        return {
            "status_code": 200,
            "latency_ms": 2500,
            "raw_response": json.dumps({"data": {"answer": answer}}),
            "parsed_response": {"data": {"answer": answer}},
            "usage": {"prompt_tokens": 1800, "completion_tokens": 140, "total_tokens": 1940},
        }

    monkeypatch.setattr(
        evaluation_engine, "invoke_endpoint",
        fake_with_usage if with_usage else _fake_invoke(),
    )
    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "成本预估任务",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dataset_id": env["dataset"]["id"],
            "scenario_id": env["scenario"]["id"],
            "baseline_llm_config_id": env["llm"]["id"],
            "split_seed": "cost-estimate-split",
            "auto_run_baselines": False,
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    split = campaign["split_snapshot"]
    for name in ("dev", "validation", "holdout"):
        if split.get(name, {}).get("eval_task_id"):
            _run_task(db, split[name]["eval_task_id"])
    db.expire_all()
    return env, campaign, split


def test_cost_estimate_reports_full_dev_scope_not_failed_subset(client, db, test_llm_payload, monkeypatch):
    _env, campaign, split = _cost_setup(client, db, test_llm_payload, monkeypatch)
    resp = client.get(f"/api/optimization/campaigns/{campaign['id']}/cost-estimate")
    assert resp.status_code == 200, resp.text
    data = resp.json()

    n_dev = len(split["dev"]["row_ids"])
    assert data["scope"]["dev_rows"] == n_dev
    assert data["per_iteration"]["dev_calls"] == n_dev
    # 候选评测跑全量 dev，不是失败子集
    assert data["worst_case"]["endpoint_calls"] >= n_dev * data["limits"]["iterations_remaining"]
    # Thinker 只读失败样本，且不超过 max_rows
    assert data["scope"]["thinker_rows_actually_read"] <= data["scope"]["thinker_max_rows"]
    assert data["scope"]["baseline_already_completed"] is True
    assert data["measurement"]["token_source"] in {"estimated_from_chars", "reported_usage"}
    assert any("全量 dev" in item for item in data["caveats"])
    assert data["actual"]["iterations"] == 0


def test_cost_estimate_prefers_reported_usage(client, db, test_llm_payload, monkeypatch):
    _env, campaign, _split = _cost_setup(
        client, db, test_llm_payload, monkeypatch, with_usage=True
    )
    resp = client.get(f"/api/optimization/campaigns/{campaign['id']}/cost-estimate")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["measurement"]["token_source"] == "reported_usage"
    assert data["measurement"]["avg_total_tokens"] == 1940
    assert data["measurement"]["avg_latency_ms"] == 2500
    assert data["worst_case"]["endpoint_calls"] > 0
    assert data["worst_case"]["endpoint_tokens"] == data["worst_case"]["endpoint_calls"] * 1940


def test_cost_estimate_tracks_actual_consumption(client, db, test_llm_payload, monkeypatch):
    _env, campaign, _split = _cost_setup(client, db, test_llm_payload, monkeypatch)
    iteration = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/iterate",
        json={
            "use_thinker": False,
            "hypothesis_json": {"statement": "换提示词"},
            "prompt_patch_json": {
                "type": "replace_text",
                "old_text": "旧提示词",
                "new_text": "新提示词",
            },
        },
    ).json()
    _run_task(db, iteration["eval_task_id"])
    db.expire_all()

    data = client.get(
        f"/api/optimization/campaigns/{campaign['id']}/cost-estimate"
    ).json()
    assert data["limits"]["iterations_used"] == 1
    assert data["limits"]["iterations_remaining"] == data["limits"]["max_iterations"] - 1
    assert data["actual"]["iterations"] == 1
    assert data["actual"]["endpoint_calls"] >= len(_split["dev"]["row_ids"])


def test_cost_estimate_404_for_missing_campaign(client):
    assert client.get("/api/optimization/campaigns/999999/cost-estimate").status_code == 404
