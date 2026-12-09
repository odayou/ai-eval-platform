import asyncio
import json
from types import SimpleNamespace

from sqlalchemy.orm import sessionmaker

from app.core.endpoint_eval import build_request_body
from app.core.evaluation_engine import run_evaluation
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

    # row_ids 为新字段名，annotation_ids 仍保留兼容
    confirmed = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations/confirm",
        json={
            "iteration_id": iteration["id"],
            "row_ids": [env["rows"][0]["id"]],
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
