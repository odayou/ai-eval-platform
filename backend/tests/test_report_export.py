import csv
import io

from app.models.dataset import Dataset, DatasetRow
from app.models.evaluation import EvalRowResult, EvalTask
from app.models.scenario import EvalScenario


def _create_report(db):
    scenario = EvalScenario(name="导出场景", scene_type="custom")
    dataset = Dataset(
        name="导出数据集",
        sample_type="single_turn",
        field_schema=[
            {"name": "user_input", "type": "text", "required": True, "description": ""},
            {"name": "demandType", "type": "text", "required": False, "description": ""},
        ],
        row_count=2,
    )
    db.add(scenario)
    db.add(dataset)
    db.flush()

    row1 = DatasetRow(
        dataset_id=dataset.id,
        row_index=0,
        # write_back 后当前行已被模型结果覆盖
        data={"user_input": "问题一", "demandType": "装修需求"},
    )
    row2 = DatasetRow(
        dataset_id=dataset.id,
        row_index=1,
        data={"user_input": "问题二", "demandType": "设计需求"},
    )
    db.add_all([row1, row2])
    db.flush()

    task = EvalTask(
        name="导出任务",
        dataset_id=dataset.id,
        scenario_id=scenario.id,
        status="completed",
        summary_scores={
            "exact_match": {"score": 0.5},
            "faithfulness": {"score": 0.8},
        },
    )
    db.add(task)
    db.flush()

    db.add_all([
        EvalRowResult(
            eval_task_id=task.id,
            dataset_row_id=row1.id,
            row_index=0,
            input_snapshot={"user_input": "问题一", "demandType": "设计需求"},
            endpoint_trace={
                "status": "success",
                "status_code": 200,
                "raw_response": '{"demandType":"装修需求"}',
                "extracted_fields": {"demandType": "装修需求"},
            },
            metric_scores={
                "exact_match": {"score": 0, "reason": "设计需求 != 装修需求"},
                "faithfulness": {"score": 0.8, "reason": "基本相关"},
            },
            is_pass=False,
            error=None,
            execution_time_ms=120,
        ),
        EvalRowResult(
            eval_task_id=task.id,
            dataset_row_id=row2.id,
            row_index=1,
            # 老任务没有快照，应回退到当前数据集行
            input_snapshot=None,
            endpoint_trace=None,
            metric_scores={
                "exact_match": {"score": 1, "reason": "一致"},
                "faithfulness": {"score": 0.9, "reason": "相关"},
            },
            is_pass=True,
            error=None,
            execution_time_ms=90,
        ),
    ])
    db.commit()
    return task


def test_export_report_detail_csv(client, db):
    task = _create_report(db)

    resp = client.get(f"/api/reports/{task.id}/export", params={"format": "csv"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers["content-disposition"]

    reader = csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig")))
    fields = reader.fieldnames or []
    assert "data__user_input" in fields
    assert "data__demandType" in fields
    assert "model__extracted__demandType" in fields
    assert "score__exact_match" in fields
    assert "reason__exact_match" in fields

    records = list(reader)
    assert len(records) == 2
    assert records[0]["input_source"] == "execution_snapshot"
    assert records[0]["data__demandType"] == "设计需求"
    assert records[0]["model__extracted__demandType"] == "装修需求"
    assert records[0]["score__exact_match"] == "0"
    assert records[0]["status"] == "不通过"

    assert records[1]["input_source"] == "current_dataset_row"
    assert records[1]["data__demandType"] == "设计需求"


def test_export_report_detail_json_respects_status_filter(client, db):
    task = _create_report(db)

    resp = client.get(
        f"/api/reports/{task.id}/export",
        params={"format": "json", "status": "fail"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")

    records = resp.json()
    assert len(records) == 1
    assert records[0]["row_index"] == 0
    assert records[0]["data__demandType"] == "设计需求"
    assert records[0]["model__extracted__demandType"] == "装修需求"
    assert records[0]["score__faithfulness"] == 0.8


def test_export_report_detail_not_found(client):
    resp = client.get("/api/reports/999999/export", params={"format": "csv"})
    assert resp.status_code == 404


def test_export_report_detail_rejects_unknown_format(client, db):
    task = _create_report(db)
    resp = client.get(f"/api/reports/{task.id}/export", params={"format": "xlsx"})
    assert resp.status_code == 422
