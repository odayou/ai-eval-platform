"""未开始任务的编辑与手动启动（方案 A：先保存草稿，编辑好再执行）。"""

from app.models.evaluation import EvalTask
from tests.test_evaluation_row_ids import _setup as _setup_deterministic


def _payload(name, dataset, scenario, **extra):
    return {
        "name": name,
        "dataset_id": dataset["id"],
        "scenario_id": scenario["id"],
        "evaluation_mode": "offline",
        **extra,
    }


def test_create_draft_does_not_launch(client, monkeypatch):
    launched = []
    monkeypatch.setattr(
        "app.api.evaluation._launch_evaluation", lambda task_id: launched.append(task_id)
    )
    dataset, scenario, _rows = _setup_deterministic(client)

    resp = client.post("/api/evaluations", json=_payload("草稿任务", dataset, scenario, auto_run=False))
    assert resp.status_code == 201
    assert resp.json()["status"] == "pending"
    assert launched == []


def test_create_explicit_auto_run_true_still_launches(client, monkeypatch):
    launched = []
    monkeypatch.setattr(
        "app.api.evaluation._launch_evaluation", lambda task_id: launched.append(task_id)
    )
    dataset, scenario, _rows = _setup_deterministic(client)

    resp = client.post("/api/evaluations", json=_payload("立即执行", dataset, scenario, auto_run=True))
    assert resp.status_code == 201
    assert launched == [resp.json()["id"]]


def test_update_pending_task(client, db, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, rows = _setup_deterministic(client)
    task = client.post(
        "/api/evaluations", json=_payload("待编辑", dataset, scenario, auto_run=False)
    ).json()

    resp = client.put(
        f"/api/evaluations/{task['id']}",
        json=_payload(
            "改名后的草稿",
            dataset,
            scenario,
            row_ids=[rows[1]["id"]],
            auto_run=False,
        ),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "改名后的草稿"
    assert body["row_ids"] == [rows[1]["id"]]
    assert body["total_rows"] == 1

    db.expire_all()
    stored = db.query(EvalTask).filter(EvalTask.id == task["id"]).first()
    assert stored.name == "改名后的草稿"
    assert stored.row_ids == [rows[1]["id"]]
    assert stored.scenario_snapshot  # 快照随配置重建


def test_update_rejects_non_pending_task(client, db, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, _rows = _setup_deterministic(client)
    task = client.post(
        "/api/evaluations", json=_payload("已开始", dataset, scenario, auto_run=False)
    ).json()

    # start 接口本身不改状态（异步线程负责），直接把状态改成 running 模拟已启动
    from sqlalchemy.orm import sessionmaker

    SessionFactory = sessionmaker(bind=db.get_bind())
    with SessionFactory() as session:
        db_task = session.query(EvalTask).filter(EvalTask.id == task["id"]).first()
        db_task.status = "running"
        session.commit()

    resp = client.put(
        f"/api/evaluations/{task['id']}",
        json=_payload("不该保存", dataset, scenario),
    )
    assert resp.status_code == 400
    assert "未开始" in resp.json()["detail"]


def test_start_pending_task(client, monkeypatch):
    launched = []
    monkeypatch.setattr(
        "app.api.evaluation._launch_evaluation", lambda task_id: launched.append(task_id)
    )
    dataset, scenario, _rows = _setup_deterministic(client)
    task = client.post(
        "/api/evaluations", json=_payload("待执行", dataset, scenario, auto_run=False)
    ).json()

    resp = client.post(f"/api/evaluations/{task['id']}/start")
    assert resp.status_code == 200
    assert launched == [task["id"]]


def test_start_non_pending_task_rejected(client, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, _rows = _setup_deterministic(client)
    task = client.post(
        "/api/evaluations", json=_payload("将被取消", dataset, scenario, auto_run=False)
    ).json()
    client.post(f"/api/evaluations/{task['id']}/cancel")

    resp = client.post(f"/api/evaluations/{task['id']}/start")
    assert resp.status_code == 400


def test_update_task_not_found(client, monkeypatch):
    monkeypatch.setattr("app.api.evaluation._launch_evaluation", lambda task_id: None)
    dataset, scenario, _rows = _setup_deterministic(client)

    resp = client.put("/api/evaluations/999999", json=_payload("x", dataset, scenario))
    assert resp.status_code == 404
