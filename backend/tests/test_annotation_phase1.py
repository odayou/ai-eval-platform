"""标注体系阶段一（失败归因 / 模型建议复核档位 / 口径指纹）点测，
以及阶段二单人适配：Judge 主观判败行强制期望表现说明。

对应蓝图 F1/F2/F4 + 阶段二：
- F1 失败归因：执行错误 / 确定性失败 / Judge 主观判败 三分；
- F2 模型建议复核档位：source=model 不允许直通 confirmed；
- F4 口径指纹：标注绑定口径，指纹不一致不进优化上下文；
- 阶段二：judge 归因行 rationale 必填，Thinker 按"期望表现"语义消费。
"""

import copy
import json
from types import SimpleNamespace

from app.core.eval_focus import attribute_row_failure, calibre_fingerprint
from app.core.thinker import build_thinker_payload
from app.models.evaluation import EvalTask
from tests.test_optimization_loop import (
    _fake_invoke,
    _make_baseline,
    _run_task,
    _setup_env,
)


# ======================== F1 归因分类（纯函数） ========================

def _unit_baseline(threshold=1.0):
    return SimpleNamespace(
        scenario_snapshot={
            "metrics": [
                {
                    "metric_definition_id": 1,
                    "weight": 1.0,
                    "pass_threshold": threshold,
                    "prompt_override": None,
                    "metric_definition": {
                        "id": 1,
                        "name": "em_test",
                        "display_name": "精确匹配",
                        "metric_type": "exact_match",
                        "config": {"field": "response", "expected_field": "reference"},
                    },
                },
                {
                    "metric_definition_id": 2,
                    "weight": 1.0,
                    "pass_threshold": 0.8,
                    "prompt_override": None,
                    "metric_definition": {
                        "id": 2,
                        "name": "jc_test",
                        "display_name": "主观评价",
                        "metric_type": "aspect_critic",
                        "config": {},
                    },
                },
            ]
        },
        response_mapping={"response_path": "data.answer"},
    )


def test_attribute_execution_error():
    baseline = _unit_baseline()
    row = SimpleNamespace(error="接口超时", metric_scores={})
    result = attribute_row_failure(baseline, row)
    assert result["category"] == "execution_error"
    assert "执行错误" in result["detail"]


def test_attribute_deterministic_beats_judge():
    baseline = _unit_baseline()
    row = SimpleNamespace(
        error=None,
        metric_scores={"em_test": {"score": 0}, "jc_test": {"score": 0.4}},
    )
    result = attribute_row_failure(baseline, row)
    assert result["category"] == "deterministic"
    assert "em_test" in result["failed_metrics"]


def test_attribute_judge_only_failure():
    baseline = _unit_baseline()
    row = SimpleNamespace(
        error=None,
        metric_scores={"em_test": {"score": 1}, "jc_test": {"score": 0.4}},
    )
    result = attribute_row_failure(baseline, row)
    assert result["category"] == "judge"
    assert "jc_test" in result["failed_metrics"]
    assert "勿补写唯一正确答案" in result["detail"]


def test_attribute_unknown_when_no_metric_fails():
    baseline = _unit_baseline()
    row = SimpleNamespace(
        error=None,
        metric_scores={"em_test": {"score": 1}, "jc_test": {"score": 0.9}},
    )
    result = attribute_row_failure(baseline, row)
    assert result["category"] == "unknown"


# ======================== F4 口径指纹（纯函数） ========================

def test_calibre_fingerprint_stable_and_sensitive():
    baseline = _unit_baseline()
    assert calibre_fingerprint(baseline) == calibre_fingerprint(baseline)

    changed_threshold = _unit_baseline(threshold=0.5)
    assert calibre_fingerprint(baseline) != calibre_fingerprint(changed_threshold)

    changed_mapping = SimpleNamespace(
        scenario_snapshot=baseline.scenario_snapshot,
        response_mapping={"response_path": "data.other"},
    )
    assert calibre_fingerprint(baseline) != calibre_fingerprint(changed_mapping)


# ======================== F2 模型建议复核档位（API） ========================

def test_model_suggestion_requires_review(client, db, test_llm_payload, monkeypatch):
    from app.core import evaluation_engine
    import app.api.optimization as optimization_api

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(client, env, "f2 dev baseline", [env["rows"][0]["id"]])
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "F2 防护校验",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()

    row_id = env["rows"][0]["id"]
    base_url = f"/api/optimization/campaigns/{campaign['id']}/annotations"

    # 直通确认被拒绝
    rejected = client.post(
        base_url,
        json={
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "模型建议答案",
                    "rationale": "模型依据",
                    "status": "confirmed",
                    "source": "model",
                }
            ]
        },
    )
    assert rejected.status_code == 422
    assert "复核" in rejected.json()["detail"]

    # 先落候选（待复核）放行
    accepted = client.post(
        base_url,
        json={
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "模型建议答案",
                    "rationale": "模型依据",
                    "status": "candidate",
                    "source": "model",
                }
            ]
        },
    )
    assert accepted.status_code == 200
    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    persisted = detail["annotations"][0]
    assert persisted["status"] == "candidate"
    assert persisted["source"] == "model"

    # 显式声明逐条复核后允许确认
    reviewed = client.post(
        base_url,
        json={
            "review": True,
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "模型建议答案",
                    "rationale": "模型依据",
                    "status": "confirmed",
                    "source": "model",
                }
            ],
        },
    )
    assert reviewed.status_code == 200
    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    assert detail["annotations"][0]["status"] == "confirmed"

    # 人工来源确认不受影响（回归保护）
    human = client.post(
        base_url,
        json={
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "人工答案",
                    "rationale": "人工依据",
                    "status": "confirmed",
                    "source": "human",
                }
            ],
        },
    )
    assert human.status_code == 200


# ======================== F4 指纹读写 + Thinker 消费降级（API） ========================

def test_annotation_fingerprint_and_thinker_exclusion(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(
        client, env, "f4 dev baseline", [env["rows"][0]["id"], env["rows"][1]["id"]]
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "F4 指纹校验",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()

    # 失败归因随就绪状态下发：确定性指标失败 → deterministic
    readiness = client.get(
        f"/api/optimization/campaigns/{campaign['id']}/annotation-readiness"
    ).json()
    assert readiness["ready"]
    attribution_rows = readiness["failure_attribution"]["rows"]
    assert len(attribution_rows) == 2
    assert all(
        item["category"] == "deterministic" for item in attribution_rows.values()
    )
    fingerprint = readiness["calibre_fingerprint"]
    assert fingerprint

    # 先行标注落库并打上口径指纹
    saved = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations",
        json={
            "items": [
                {
                    "row_id": env["rows"][0]["id"],
                    "expected_answer": "人工先行答案",
                    "rationale": "人工依据",
                    "status": "confirmed",
                    "source": "human",
                }
            ]
        },
    )
    assert saved.status_code == 200
    detail = client.get(f"/api/optimization/campaigns/{campaign['id']}").json()
    persisted = [a for a in detail["annotations"] if a["iteration_id"] is None]
    assert persisted[0]["calibre_fingerprint"] == fingerprint

    # 口径一致 → 进入 Thinker 优化上下文
    baseline_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()
    previous = [
        SimpleNamespace(
            campaign_id=campaign["id"],
            iteration_no=1,
            diagnosis_json={},
            hypothesis_json={},
            decision=None,
            confirmed_annotations_json=[],
        )
    ]
    payload = build_thinker_payload(db, baseline_task, "当前提示词", previous, 30, 60000)
    confirmed = payload["context"]["confirmed_annotations"]
    assert any(item["row_id"] == env["rows"][0]["id"] for item in confirmed)

    # 口径变更（阈值改动）→ 旧标注降级，不进优化上下文
    snapshot = copy.deepcopy(baseline_task.scenario_snapshot)
    snapshot["metrics"][0]["pass_threshold"] = 0.5
    baseline_task.scenario_snapshot = snapshot
    db.commit()

    payload2 = build_thinker_payload(db, baseline_task, "当前提示词", previous, 30, 60000)
    confirmed2 = payload2["context"]["confirmed_annotations"]
    assert not any(item["row_id"] == env["rows"][0]["id"] for item in confirmed2)
    assert json.dumps(payload2, ensure_ascii=False).find("人工先行答案") == -1


# ======================== 阶段二：judge 行期望表现说明（API） ========================

class _BrokenJudge:
    """永远失败的 Judge：让 aspect_critic 指标按"主观判败"路径失败。"""

    async def judge_json(self, payload):
        raise RuntimeError("judge unavailable")


def _fake_invoke_ok():
    async def fake(row_data, target_config):
        question = str(row_data.get("user_input") or "")
        answer = f"right{question[1:]}"
        return {
            "status_code": 200,
            "latency_ms": 10,
            "raw_response": json.dumps({"data": {"answer": answer}}),
            "parsed_response": {"data": {"answer": answer}},
        }

    return fake


def test_judge_row_requires_expectation_rationale(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    em = next(
        item for item in client.get("/api/metrics").json() if item["name"] == "optimization_em"
    )
    jc = client.post(
        "/api/metrics",
        json={
            "name": "jc_guard",
            "display_name": "主观评价",
            "metric_type": "aspect_critic",
            "config": {"prompt": "评价回复是否完整"},
            "category": "custom",
        },
    ).json()
    scenario = client.post(
        "/api/scenarios",
        json={
            "name": "归因双指标场景",
            "description": "test",
            "scene_type": "rag",
            "sample_type": "single_turn",
            "metrics": [
                {"metric_definition_id": em["id"], "weight": 1.0, "pass_threshold": 1.0},
                {"metric_definition_id": jc["id"], "weight": 1.0, "pass_threshold": 0.8},
            ],
        },
    ).json()
    judge_env = {**env, "scenario": scenario}

    dev = _make_baseline(client, judge_env, "judge dev baseline", [env["rows"][0]["id"]])
    # 接口侧输出正确（确定性指标通过），Judge 永远失败 → 行归因为 judge
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke_ok())
    monkeypatch.setattr(evaluation_engine, "OpenAIJudgeClient", lambda cfg: _BrokenJudge())
    _run_task(db, dev["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "judge 行标注校验",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()

    readiness = client.get(
        f"/api/optimization/campaigns/{campaign['id']}/annotation-readiness"
    ).json()
    assert readiness["failure_attribution"]["counts"].get("judge") == 1

    row_id = env["rows"][0]["id"]
    base_url = f"/api/optimization/campaigns/{campaign['id']}/annotations"

    # judge 行缺期望表现说明 → 拒绝
    rejected = client.post(
        base_url,
        json={
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "唯一正确答案",
                    "rationale": "",
                    "status": "candidate",
                    "source": "human",
                }
            ]
        },
    )
    assert rejected.status_code == 422
    assert "期望表现说明" in rejected.json()["detail"]

    # 附期望表现说明 → 放行
    accepted = client.post(
        base_url,
        json={
            "items": [
                {
                    "row_id": row_id,
                    "expected_answer": "期望输出应完整覆盖用户诉求且语气克制",
                    "rationale": "Judge 判败源于完整性不足；期望表现：覆盖全部要点、语气克制",
                    "status": "confirmed",
                    "source": "human",
                }
            ]
        },
    )
    assert accepted.status_code == 200

    # Thinker 上下文携带归因标记，按期望表现语义消费
    baseline_task = db.query(EvalTask).filter(EvalTask.id == dev["id"]).one()
    previous = [
        SimpleNamespace(
            campaign_id=campaign["id"],
            iteration_no=1,
            diagnosis_json={},
            hypothesis_json={},
            decision=None,
            confirmed_annotations_json=[],
        )
    ]
    payload = build_thinker_payload(db, baseline_task, "当前提示词", previous, 30, 60000)
    confirmed = payload["context"]["confirmed_annotations"]
    item = next(a for a in confirmed if a["row_id"] == row_id)
    assert item["failure_attribution"] == "judge"


# ======================== 工作台数据源：服务端筛选分页 ========================

def test_annotation_workbench_rows_server_pagination(
    client, db, test_llm_payload, monkeypatch
):
    from app.core import evaluation_engine

    env = _setup_env(client, test_llm_payload)
    dev = _make_baseline(
        client, env, "workbench baseline", [env["rows"][0]["id"], env["rows"][1]["id"]]
    )
    monkeypatch.setattr(evaluation_engine, "invoke_endpoint", _fake_invoke())
    _run_task(db, dev["id"])

    campaign = client.post(
        "/api/optimization/campaigns",
        json={
            "name": "工作台分页校验",
            "subject_endpoint_id": env["target"]["id"],
            "thinker_llm_config_id": env["llm"]["id"],
            "dev_baseline_eval_id": dev["id"],
            "gate_policy_id": env["gate"]["id"],
            "initial_prompt_name": "v0",
            "initial_prompt_content": "旧提示词",
        },
    ).json()
    url = f"/api/optimization/campaigns/{campaign['id']}/annotation-rows"

    # 全量：2 条失败行，归因均为 deterministic
    all_rows = client.get(url, params={"page_size": 10}).json()
    assert all_rows["total"] == 2
    assert all(
        item["attribution"]["category"] == "deterministic" for item in all_rows["items"]
    )

    # 页大小 1 翻页：total 稳定为 2，两页数据不重复
    page1 = client.get(url, params={"page_size": 1, "page": 1}).json()
    page2 = client.get(url, params={"page_size": 1, "page": 2}).json()
    assert page1["total"] == 2 and len(page1["items"]) == 1
    assert page2["total"] == 2 and len(page2["items"]) == 1
    assert page1["items"][0]["dataset_row_id"] != page2["items"][0]["dataset_row_id"]

    # 服务端结果筛选：通过用例为 0 条
    passed = client.get(url, params={"result": "passed"}).json()
    assert passed["total"] == 0

    # 服务端归因筛选：judge 类为 0 条
    judge_rows = client.get(url, params={"attribution": "judge"}).json()
    assert judge_rows["total"] == 0

    # 服务端标注状态筛选：确认一条后只出该条
    saved = client.post(
        f"/api/optimization/campaigns/{campaign['id']}/annotations",
        json={
            "items": [
                {
                    "row_id": env["rows"][0]["id"],
                    "expected_answer": "right1",
                    "rationale": "人工依据",
                    "status": "confirmed",
                    "source": "human",
                }
            ]
        },
    )
    assert saved.status_code == 200
    confirmed_only = client.get(url, params={"annotation_status": "confirmed"}).json()
    assert confirmed_only["total"] == 1
    assert confirmed_only["items"][0]["dataset_row_id"] == env["rows"][0]["id"]
