"""评测只跑指定行：id 可离散、乱序、重复。"""

import asyncio

from sqlalchemy.orm import sessionmaker

from app.core.evaluation_engine import run_evaluation
from app.models.evaluation import EvalRowResult, EvalTask


def _setup(client):
    metric = client.post(
        "/api/metrics",
        json={
            "name": "row_ids_exact_match",
            "display_name": "等值核对",
            "metric_type": "exact_match",
            "config": {
                "field": "demandType",
                "expected_field": "expected_demand_type",
                "mode": "exact",
            },
            "category": "custom",
        },
    ).json()
    scenario = client.post(
        "/api/scenarios",
        json={
            "name": "指定行场景",
            "scene_type": "rag",
            "sample_type": "single_turn",
            "metrics": [{"metric_definition_id": metric["id"], "weight": 1.0, "pass_threshold": 1.0}],
        },
    ).json()
    dataset = client.post(
        "/api/datasets",
        json={
            "name": "指定行数据集",
            "sample_type": "single_turn",
            "field_schema": [
                {"name": "user_input", "type": "text", "required": True, "description": ""},
                {"name": "demandType", "type": "text", "required": False, "description": ""},
                {"name": "expected_demand_type", "type": "text", "required": False, "description": ""},
            ],
        },
    ).json()
    rows = []
    for index in range(3):
        rows.append(
            client.post(
                f"/api/datasets/{dataset['id']}/rows",
                json={
                    "data": {
                        "user_input": f"问题{index}",
                        "demandType": "室外装修",
                        "expected_demand_type": "室外装修",
                    }
                },
            ).json()
        )
    return dataset, scenario, rows


def _create_task(client, dataset, scenario, **extra):
    payload = {
        "name": "指定行评测",
        "dataset_id": dataset["id"],
        "scenario_id": scenario["id"],
        "evaluation_mode": "offline",
        **extra,
    }
    return client.post("/api/evaluations", json=payload)


def test_create_task_with_discrete_row_ids(client, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, rows = _setup(client)

    # 乱序 + 重复
    resp = _create_task(
        client,
        dataset,
        scenario,
        row_ids=[rows[2]["id"], rows[0]["id"], rows[2]["id"]],
    )
    assert resp.status_code == 201
    task = resp.json()
    assert task["row_ids"] == [rows[2]["id"], rows[0]["id"]]
    assert task["total_rows"] == 2


def test_create_task_accepts_large_id_list(client, monkeypatch):
    """大量 id 不应触发 SQLite IN 子句的变量数上限。"""

    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, rows = _setup(client)

    ids = list(range(100000, 140000)) + [rows[0]["id"]]
    resp = _create_task(client, dataset, scenario, row_ids=ids)
    assert resp.status_code == 201
    assert len(resp.json()["row_ids"]) == 40001
    assert resp.json()["total_rows"] == 3


def test_create_task_rejects_unknown_row_ids(client, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, _rows = _setup(client)

    resp = _create_task(client, dataset, scenario, row_ids=[999999])
    assert resp.status_code == 400
    assert "当前数据集" in resp.json()["detail"]


def test_create_task_without_row_ids_runs_all(client, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, _rows = _setup(client)

    task = _create_task(client, dataset, scenario).json()
    assert task["row_ids"] is None
    assert task["total_rows"] == 3


def test_run_evaluation_only_processes_requested_rows(client, db, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, rows = _setup(client)

    task = _create_task(
        client,
        dataset,
        scenario,
        row_ids=[rows[2]["id"], rows[0]["id"]],
    ).json()

    SessionFactory = sessionmaker(bind=db.get_bind())
    asyncio.run(run_evaluation(task["id"], SessionFactory))

    results = db.query(EvalRowResult).filter(EvalRowResult.eval_task_id == task["id"]).all()
    assert {result.dataset_row_id for result in results} == {rows[0]["id"], rows[2]["id"]}
    assert [result.row_index for result in results] == [0, 2]

    db_task = db.query(EvalTask).filter(EvalTask.id == task["id"]).first()
    assert db_task.status == "completed"
    assert "指定 2 个行 id，命中 2 行" in db_task.logs
