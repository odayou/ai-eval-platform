"""行 id 校验接口：只传用户输入的少量 id，不拉取数据集全部 id。"""

from tests.test_dataset import _create_dataset


def _check(client, dataset_id, ids):
    return client.post(
        f"/api/datasets/{dataset_id}/check-row-ids", json={"ids": ids}
    )


def test_check_row_ids(client):
    dataset = _create_dataset(client).json()
    ids = []
    for text in ("第一条", "第二条", "第三条"):
        resp = client.post(
            f"/api/datasets/{dataset['id']}/rows", json={"data": {"user_input": text}}
        )
        assert resp.status_code == 201
        ids.append(resp.json()["id"])

    resp = _check(client, dataset["id"], [ids[2], 999999, ids[0], ids[2]])
    assert resp.status_code == 200
    # 去重保序，只回有效/无效两组，不回传数据集全部 id
    assert resp.json() == {
        "valid": [ids[2], ids[0]],
        "invalid": [999999],
    }


def test_check_row_ids_empty(client):
    dataset = _create_dataset(client).json()

    assert _check(client, dataset["id"], []).json() == {"valid": [], "invalid": []}


def test_check_row_ids_large_input(client):
    """大量输入 id 应分批查询，不触发 SQLite 变量上限。"""

    dataset = _create_dataset(client).json()
    row = client.post(
        f"/api/datasets/{dataset['id']}/rows", json={"data": {"user_input": "一条"}}
    ).json()

    ids = list(range(100000, 105000)) + [row["id"]]
    resp = _check(client, dataset["id"], ids)
    assert resp.status_code == 200
    assert resp.json()["valid"] == [row["id"]]
    assert len(resp.json()["invalid"]) == 5000


def test_check_row_ids_not_found(client):
    assert _check(client, 999999, [1]).status_code == 404
